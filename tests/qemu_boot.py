#!/usr/bin/env python3
"""Smoke test stock init, locked root, and DHCP on a non-forwarding QEMU NIC."""
import argparse
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry


def main() -> None:
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--ram", type=int, choices=(64, 128, 256, 512, 1024, 2048), default=128)
    ns = args.parse_args()
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    rootfs = IMAGE_DIR / "rootfs.cpio.gz"
    kernel = IMAGE_DIR / "bzImage"
    if not qemu or not rootfs.is_file() or not kernel.is_file():
        args.error("need QEMU and built bzImage/rootfs.cpio.gz")

    hook = (ROOT / "tests/guest-boot.sh").read_bytes()
    overlay = newc_entry("etc/init.d/S99nasfloe-test", hook, 0o100755, 1)
    overlay += newc_entry("TRAILER!!!", b"", 0, 2)
    with tempfile.TemporaryDirectory(prefix="nasfloe-boot-", dir="/tmp") as scratch:
        initrd = Path(scratch) / "initrd.gz"
        with initrd.open("xb") as out, rootfs.open("rb") as base:
            shutil.copyfileobj(base, out)
            out.write(gzip.compress(overlay, mtime=0))
        drives, fixtures = [], []
        expected = {"nasfloe-observe-a": 8 << 20, "nasfloe-observe-b": 16 << 20}
        for i, (serial, size) in enumerate(expected.items()):
            disk = Path(scratch) / f"fixture-{i}.img"
            with disk.open("xb") as f:
                f.truncate(size)
            with disk.open("rb") as f:
                fixtures.append((disk, hashlib.file_digest(f, "sha256").hexdigest()))
            drives.extend(["-drive", f"if=none,id=d{i},file={disk},format=raw,readonly=on",
                           "-device", f"virtio-blk-pci,drive=d{i},serial={serial}"])
        # This disk is a separate writable fixture. Production boot still uses
        # the same image; only the test-only hook ever initializes swap.
        swap = Path(scratch) / "swap.img"
        with swap.open("xb") as f:
            f.truncate(8 << 20)
        drives.extend(["-drive", f"if=none,id=swap,file={swap},format=raw",
                       "-device", "virtio-blk-pci,drive=swap,serial=nasfloe-swap-fixture"])
        result = subprocess.run(
            [qemu, "-machine", "q35,accel=tcg", "-m", str(ns.ram), "-smp", "2",
             "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
             "-nic", "user,model=virtio-net-pci,restrict=on", "-no-reboot",
             "-kernel", str(kernel), "-initrd", str(initrd), "-append", "console=ttyS0"] + drives,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=45,
        )
        for disk, digest in fixtures:
            with disk.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != digest:
                    raise SystemExit("read-only fixture contents changed")
    log = result.stdout.decode("utf-8", errors="replace")
    dest = IMAGE_DIR.parent / "test-logs" / f"boot-{ns.ram}MiB.log"
    dest.parent.mkdir(exist_ok=True)
    dest.write_text(log)
    if (result.returncode or log.splitlines().count("NASFLOE_BOOT_OK") != 1
            or log.splitlines().count("NASFLOE_LOCAL_OBSERVATION_OK") != 1
            or "NASFLOE_BOOT_FAILED" in log):
        raise SystemExit(f"boot smoke failed: {dest}")
    samples = [line.removeprefix("NASFLOE_DISKS ") for line in log.splitlines()
               if line.startswith("NASFLOE_DISKS ")]
    if len(samples) != 1:
        raise SystemExit(f"expected one disk inventory: {dest}")
    inventory = json.loads(samples[0])
    found = [d for d in inventory["devices"] if d["serial"] in expected]
    if (inventory["schema"] != 1 or not inventory["read_only_api"]
            or len(found) != len(expected)
            or len({d["diskseq"] for d in found}) != len(expected)
            or {d["serial"]: d["capacity_bytes"] for d in found} != expected
            or not all(d["kernel_read_only"] and not d["holders"] for d in found)):
        raise SystemExit(f"unexpected disk inventory: {dest}")
    reports = [json.loads(line.removeprefix("NASFLOE_PROTECTION "))
               for line in log.splitlines() if line.startswith("NASFLOE_PROTECTION ")]
    if len(reports) != 1:
        raise SystemExit(f"expected one protection report: {dest}")
    report = reports[0]
    observed = {d["name"]: d for d in report["devices"]}
    if (report["mutations_authorized"] is not False or report["boot_media_verified"] is not False
            or report["mounted_root_block_observed"] is not False
            or report["unresolved_active_swap"] is not False
            or not all(observed[d["name"]]["status"] == "protected"
                       and observed[d["name"]]["reasons"] == ["kernel_read_only"] for d in found)):
        raise SystemExit(f"unexpected disk protection: {dest}")
    swappers = [d for d in inventory["devices"] if d["serial"] == "nasfloe-swap-fixture"]
    states = [json.loads(line.removeprefix("NASFLOE_PROTECTION_SWAP "))
              for line in log.splitlines() if line.startswith("NASFLOE_PROTECTION_SWAP ")]
    if len(swappers) != 1 or len(states) != 2:
        raise SystemExit(f"missing swap fixture reports: {dest}")
    name = swappers[0]["name"]
    for index, state in enumerate(states):
        statuses = {d["name"]: d for d in state["devices"]}
        if (state["unresolved_active_swap"] is not False
                or state["mutations_authorized"] is not False
                or statuses[name]["reasons"] != (["active_swap_backing"] if index == 0 else [])
                or statuses[name]["status"] != ("protected" if index == 0 else "unassessed")
                or any(statuses[d["name"]]["reasons"] != ["kernel_read_only"] for d in found)):
            raise SystemExit(f"unexpected live swap protection: {dest}")
    raids = [json.loads(line.removeprefix("NASFLOE_RAID_EMPTY "))
             for line in log.splitlines() if line.startswith("NASFLOE_RAID_EMPTY ")]
    if raids != [{"schema": 1, "read_only_api": True, "arrays": []}]:
        raise SystemExit(f"unexpected RAID status on a non-RAID boot: {dest}")
    for line in log.splitlines():
        if line.startswith("NASFLOE_BOOT_MEM"):
            print(line)
    print(f"BOOT PASS ram={ns.ram}MiB")


if __name__ == "__main__":
    main()
