#!/usr/bin/env python3
"""Run a disposable two-boot RAID1 check; never accepts host disk arguments."""
import argparse
import gzip
import os
import re
import shutil
import stat
import subprocess
import tempfile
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


def boot(qemu: str, ram: int, initrd: Path, disks: dict[str, Path], phase: str) -> str:
    command = [
        qemu, "-machine", "q35,accel=tcg", "-m", str(ram), "-smp", "2",
        "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
        "-nic", "none", "-no-reboot", "-kernel", str(IMAGE_DIR / "bzImage"),
        "-initrd", str(initrd), "-append",
        f"console=ttyS0 rdinit=/nasfloe-test/init nasfloe_fixture={phase}",
    ]
    for key, disk in disks.items():
        if not stat.S_ISREG(disk.lstat().st_mode):
            raise RuntimeError("fixture is not a regular file")
        command += [
            "-drive", f"file={disk},if=none,id=fixture-{key},format=raw",
            "-device", f"virtio-blk-pci,drive=fixture-{key},serial=nasfloe-fixture-{key}",
        ]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
    log = result.stdout.decode("utf-8", errors="replace")
    logs = IMAGE_DIR.parent / "test-logs"
    logs.mkdir(exist_ok=True)
    (logs / f"raid1-{ram}MiB-{phase}.log").write_text(log)
    match = re.findall(rf"^NASFLOE_TEST_OK {phase} ([0-9a-f]{{64}})\s*$", log, re.MULTILINE)
    if result.returncode or len(match) != 1 or "NASFLOE_TEST_FAILED" in log:
        raise RuntimeError(f"{phase} did not complete: see {logs}")
    for line in log.splitlines():
        if line.startswith("NASFLOE_MEM "):
            print(phase, line)
    return match[0]


def main() -> None:
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--ram", type=int, choices=(64, 128, 256, 512, 1024, 2048), default=256)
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
        original = boot(qemu, ns.ram, initrd, disks, "create")
        restored = boot(qemu, ns.ram, initrd, {k: disks[k] for k in "bc"}, "reboot")
        if original != restored:
            raise RuntimeError("payload checksum changed across reboot")
        print(f"RAID1 PASS ram={ns.ram}MiB payload_sha256={restored}")


if __name__ == "__main__":
    main()
