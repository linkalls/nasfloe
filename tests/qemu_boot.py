#!/usr/bin/env python3
"""Smoke test stock init, locked root, and DHCP on a non-forwarding QEMU NIC."""
import argparse
import gzip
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
        result = subprocess.run(
            [qemu, "-machine", "q35,accel=tcg", "-m", str(ns.ram), "-smp", "2",
             "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
             "-nic", "user,model=virtio-net-pci,restrict=on", "-no-reboot",
             "-kernel", str(kernel), "-initrd", str(initrd), "-append", "console=ttyS0"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=45,
        )
    log = result.stdout.decode("utf-8", errors="replace")
    dest = IMAGE_DIR.parent / "test-logs" / f"boot-{ns.ram}MiB.log"
    dest.parent.mkdir(exist_ok=True)
    dest.write_text(log)
    if (result.returncode or log.splitlines().count("NASFLOE_BOOT_OK") != 1
            or "NASFLOE_BOOT_FAILED" in log):
        raise SystemExit(f"boot smoke failed: {dest}")
    for line in log.splitlines():
        if line.startswith("NASFLOE_BOOT_MEM"):
            print(line)
    print(f"BOOT PASS ram={ns.ram}MiB")


if __name__ == "__main__":
    main()
