#!/usr/bin/env python3
"""Run a disposable two-boot RAID1 check; never accepts host disk arguments."""
import argparse
import gzip
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE_DIR = ROOT / "out" / "images"
FIXTURE_BYTES = 64 * 1024 * 1024


def newc_entry(name: str, data: bytes, mode: int, inode: int) -> bytes:
    """Encode one SVR4 newc entry for a separately appended initramfs member."""
    filename = name.encode("ascii") + b"\0"
    fields = (inode, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(filename), 0)
    item = b"070701" + b"".join(f"{value:08x}".encode("ascii") for value in fields) + filename
    return item + b"\0" * (-len(item) % 4) + data + b"\0" * (-len(data) % 4)


def interrupt_rebuild(command: list[str]) -> tuple[str, str]:
    """Cut only the QEMU process started here after confirmed resync progress."""
    p = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    trace = bytearray()
    marker = re.compile(rb"(?:^|\n)NASFLOE_POWER_CUT ([0-9a-f]{64}) (\d+) (\d+)\r?\n")
    detected = None
    try:
        with selectors.DefaultSelector() as s:
            s.register(p.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + 140
            while time.monotonic() < deadline:
                if not s.select(timeout=min(1, max(0, deadline - time.monotonic()))):
                    continue
                chunk = os.read(p.stdout.fileno(), 65536)
                if not chunk:
                    break
                trace.extend(chunk)
                if len(trace) > 4 * 1024 * 1024:
                    break
                m = marker.search(trace)
                if m and 0 < int(m[2]) < int(m[3]) and p.poll() is None:
                    detected = m[1].decode()
                    p.kill()
                    break
    finally:
        if p.poll() is None:
            p.kill()
        code = p.wait(timeout=10)
        p.stdout.close()
    return trace.decode("utf-8", errors="replace"), detected if code == -signal.SIGKILL else ""


def raid_sample(log: str, phase: str, missing: int, action: str) -> None:
    prefix = f"NASFLOE_RAID {phase} "
    reports = [json.loads(line.removeprefix(prefix))
               for line in log.splitlines() if line.startswith(prefix)]
    if len(reports) != 1:
        raise RuntimeError(f"expected one RAID report: {phase}")
    status = reports[0]
    arrays = status["arrays"]
    if (status["schema"] != 1 or status["read_only_api"] is not True
            or len(arrays) != 1 or arrays[0]["name"] != "md127"
            or arrays[0]["level"] != "raid1" or arrays[0]["diskseq"] <= 0):
        raise RuntimeError(f"invalid MD observation: {phase}")
    r = arrays[0]["raid1"]
    if (r["expected_members"] != 2 or r["missing_members"] != missing
            or r["sync_action"] != action):
        raise RuntimeError(f"unexpected RAID1 status: {phase}: {r}")
    progress = r["sync_progress"]
    if action == "recover":
        if (progress["status"] != "measuring"
                or not 0 < progress["completed_sectors"] < progress["total_sectors"]):
            raise RuntimeError(f"unexpected progress: {progress}")
    elif progress is not None:
        raise RuntimeError(f"idle RAID1 reported a rebuild: {phase}")


def boot(qemu: str, ram: int, initrd: Path, disks: dict[str, Path], phase: str) -> str:
    command = [
        qemu, "-machine", "q35,accel=tcg", "-m", str(ram), "-smp", "2",
        "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
        "-nic", "none", "-no-reboot", "-kernel", str(IMAGE_DIR / "bzImage"),
        "-initrd", str(initrd), "-append",
        f"console=ttyS0 rdinit=/nasfloe-test/init nasfloe_fixture={phase}",
    ]
    solo = phase in ("solo-b", "solo-c")
    if solo and set(disks) != {phase[-1]}:
        raise RuntimeError("single-survivor boot requires exactly the selected member")
    disk_options = "readonly=on" if solo else "cache=directsync"
    for key, disk in disks.items():
        if not stat.S_ISREG(disk.lstat().st_mode):
            raise RuntimeError("fixture is not a regular file")
        command += [
            "-drive", f"file={disk},if=none,id=fixture-{key},format=raw,{disk_options}",
            "-device", f"virtio-blk-pci,drive=fixture-{key},serial=nasfloe-fixture-{key}",
        ]
    logs = IMAGE_DIR.parent / "test-logs"
    logs.mkdir(exist_ok=True)
    if phase == "cut":
        log, expected = interrupt_rebuild(command)
        (logs / f"raid1-{ram}MiB-{phase}.log").write_text(log)
        if not expected or "NASFLOE_TEST_FAILED" in log:
            raise RuntimeError(f"rebuild power cut not verified: see {logs}")
        raid_sample(log, "degraded", 1, "idle")
        raid_sample(log, "rebuilding", 1, "recover")
        return expected
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
    log = result.stdout.decode("utf-8", errors="replace")
    (logs / f"raid1-{ram}MiB-{phase}.log").write_text(log)
    match = re.findall(rf"^NASFLOE_TEST_OK {phase} ([0-9a-f]{{64}})\s*$", log, re.MULTILINE)
    if result.returncode or len(match) != 1 or "NASFLOE_TEST_FAILED" in log:
        raise RuntimeError(f"{phase} did not complete: see {logs}")
    if phase == "recover" and not all(line in log for line in (
        "recover of RAID array md127", "md127: recover done", "NASFLOE_FS_READONLY_CHECK_OK",
    )):
        raise RuntimeError(f"no resumed rebuild or clean filesystem check: see {logs}")
    if solo:
        if log.splitlines().count("NASFLOE_SOLE_MEMBER_FS_CHECK_OK") != 1:
            raise RuntimeError(f"missing single-member filesystem check: see {logs}")
        raid_sample(log, "sole-member", 1, "idle")
        return match[0]
    reports = [line.split(" ", 4) for line in log.splitlines()
               if line.startswith("NASFLOE_MOUNTED_MD ")]
    if len(reports) != 1:
        raise RuntimeError(f"expected one protection report for mounted RAID: {logs}")
    _, b, c, md, report = reports[0]
    status = json.loads(report)
    devices = {d["name"]: d for d in status["devices"]}
    if (status["mutations_authorized"] is not False or status["boot_media_verified"] is not False
            or not all(devices[n]["status"] == "protected"
                       and "mounted_backing" in devices[n]["reasons"] for n in (b, c, md))
            or not all("active_holder_backing" in devices[n]["reasons"] for n in (b, c))):
        raise RuntimeError(f"mounted RAID or its backing disks are not marked protected: {logs}")
    if phase == "create":
        raid_sample(log, "degraded", 1, "idle")
        check_watch(log)
    raid_sample(log, "restored", 0, "idle")
    for line in log.splitlines():
        if line.startswith("NASFLOE_MEM "):
            print(phase, line)
    return match[0]


def check_watch(log: str) -> None:
    def read(prefix):
        return [json.loads(line.removeprefix(prefix)) for line in log.splitlines()
                if line.startswith(prefix)]

    observed = read("NASFLOE_RAID_WATCH ")
    late = read("NASFLOE_RAID_LATE_WATCH ")
    for events in (observed, late):
        assert events and all(r["schema"] == 1 and r["read_only_api"] is True
                              and r["mutations_authorized"] is False
                              and r["name"] == "md127" and r["diskseq"] > 0 for r in events)
        assert len({r["diskseq"] for r in events}) == 1
    assert observed[0]["diskseq"] == late[0]["diskseq"]
    kinds = [r["event"] for r in observed]
    assert kinds[0] == "initial" and kinds[-1] == "observation_lost", observed
    assert kinds.count("member_loss") == kinds.count("membership_restored") == 1, observed
    assert kinds.index("member_loss") < kinds.index("rebuild_started") < kinds.index("membership_restored")
    assert observed[kinds.index("member_loss")]["trigger"] == "kernel", observed
    assert observed[kinds.index("member_loss")]["membership"]["missing_members"] == 1
    assert observed[kinds.index("membership_restored")]["membership"] == {
        "expected_members": 2, "missing_members": 0, "sync_action": "idle"}
    assert observed[-1]["membership"] is None
    assert [r["event"] for r in late] == ["initial_degraded", "watch_expired"], late
    assert late[0]["membership"]["missing_members"] == 1
    print("RAID1 WATCH PASS notified loss, rebuild, restoration, stop, initially-degraded expiry")


def main() -> None:
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--ram", type=int, choices=(64, 128, 256, 512, 1024, 2048), default=256)
    args.add_argument("--cut-rebuild", action="store_true", help="kill QEMU during RAID resync")
    ns = args.parse_args()
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    if not qemu:
        args.error("qemu-system-x86_64 not found")
    rootfs = IMAGE_DIR / "rootfs.cpio.gz"
    if not rootfs.is_file() or not (IMAGE_DIR / "bzImage").is_file():
        args.error("build the kernel and rootfs.cpio.gz first")
    overlay = b"".join((
        newc_entry("nasfloe-test", b"", 0o40755, 1),
        newc_entry("nasfloe-test/init", (ROOT / "tests/guest-raid1.sh").read_bytes(), 0o100755, 2),
        newc_entry("TRAILER!!!", b"", 0, 3),
    ))
    # Use a known-safe scratch parent; QEMU's key/value option parser treats comma
    # specially, so do not include any user-supplied path in -drive.
    with tempfile.TemporaryDirectory(prefix="nasfloe-qemu-", dir="/tmp") as directory:
        scratch = Path(directory)
        initrd = scratch / "test-initramfs.gz"
        with initrd.open("xb") as out, rootfs.open("rb") as source:
            shutil.copyfileobj(source, out)
            out.write(gzip.compress(overlay, mtime=0))
        disks = {key: scratch / f"fixture-{key}.img" for key in "abc"}
        for disk in disks.values():
            with disk.open("xb") as image:
                image.truncate(FIXTURE_BYTES)
        first, second = ("cut", "recover") if ns.cut_rebuild else ("create", "reboot")
        original = boot(qemu, ns.ram, initrd, disks, first)
        restored = boot(qemu, ns.ram, initrd, {k: disks[k] for k in "bc"}, second)
        if original != restored:
            raise RuntimeError("payload checksum changed across reboot")
        if ns.cut_rebuild:
            for key in "bc":
                with disks[key].open("rb") as f:
                    before = hashlib.file_digest(f, "sha256").digest()
                recovered = boot(qemu, ns.ram, initrd, {key: disks[key]}, f"solo-{key}")
                with disks[key].open("rb") as f:
                    after = hashlib.file_digest(f, "sha256").digest()
                if recovered != original or before != after:
                    raise RuntimeError(f"member {key}: wrong payload or read-only image changed")
                print(f"RAID1 SINGLE MEMBER PASS ram={ns.ram}MiB member={key} image_unchanged=true")
        print(f"RAID1 PASS ram={ns.ram}MiB mode={second} payload_sha256={restored}")


if __name__ == "__main__":
    main()
