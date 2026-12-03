#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Verify RAUC kernel prerequisites in a diskless QEMU guest, not installation."""
import argparse
import gzip
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from qemu_raid1 import newc_entry

GUEST_INIT = b"""#!/bin/sh
set -eu
export PATH=/bin:/sbin:/usr/bin:/sbin
trap 'poweroff -f' EXIT
mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
[ -c /dev/loop-control ] || { echo NASFLOE_RAUC_KERNEL_PROBE_NO_LOOP; exit 1; }
grep -Eq '[[:space:]]squashfs$' /proc/filesystems
grep -Eq '^name[[:space:]]*:[[:space:]]*sha256$' /proc/crypto
/probe
awk '/^MemTotal:|^MemAvailable:/ { print }' /proc/meminfo
echo NASFLOE_RAUC_KERNEL_PROBE_PASS
"""


def run(qemu, bios, kernel, initrd):
    cmd = [
        qemu, "-machine", "q35,accel=tcg", "-m", "256", "-smp", "2",
        "-nodefaults", "-display", "none", "-monitor", "none", "-serial", "stdio",
        "-nic", "none", "-no-reboot", "-kernel", str(kernel), "-initrd", str(initrd),
        "-append", "console=ttyS0 rdinit=/rd-probe",
    ]
    if bios:
        cmd.extend(["-bios", str(bios)])
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", timeout=60)
    if result.returncode:
        raise RuntimeError(result.stdout)
    return result.stdout


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--stock-kernel", required=True, type=Path)
    cli.add_argument("--lab-kernel", required=True, type=Path)
    cli.add_argument("--rootfs", required=True, type=Path, help="Existing Nasfloe rootfs.cpio.gz")
    cli.add_argument("--cc", required=True, help="Existing Nasfloe target GCC")
    cli.add_argument("--qemu", default="qemu-system-x86_64")
    cli.add_argument("--bios", type=Path, help="Optional SeaBIOS firmware path")
    args = cli.parse_args()
    for p in (args.stock_kernel, args.lab_kernel, args.rootfs, args.bios):
        if p is not None and not p.is_file():
            cli.error(f"not a regular file: {p}")
    if args.stock_kernel.samefile(args.lab_kernel):
        cli.error("stock and lab kernel must be different")
    with tempfile.TemporaryDirectory(prefix="nasfloe-rauc-kernel-") as tmp:
        probe = Path(tmp, "probe")
        subprocess.run([args.cc, "-O2", "-static", "-Wall", "-Wextra", "-Werror",
                        str(Path(__file__).with_suffix(".c")), "-o", probe],
                       check=True, timeout=60)
        initrd = Path(tmp, "rootfs.cpio.gz")
        shutil.copyfile(args.rootfs, initrd)
        entries = [
            ("probe", probe.read_bytes(), 0o100755), ("rd-probe", GUEST_INIT, 0o100755),
            ("TRAILER!!!", b"", 0),
        ]
        with initrd.open("ab") as stream:
            stream.write(gzip.compress(b"".join(newc_entry(*row, i)
                                                for i, row in enumerate(entries, 1)), mtime=0))
        stock = run(args.qemu, args.bios, args.stock_kernel, initrd)
        if "NASFLOE_RAUC_KERNEL_PROBE_NO_LOOP" not in stock or "NASFLOE_RAUC_KERNEL_PROBE_PASS" in stock:
            raise RuntimeError("Stock negative control did not reject:\n" + stock)
        print("Stock negative control: no loop device")
        lab = run(args.qemu, args.bios, args.lab_kernel, initrd)
        markers = re.findall(r"^(?:DM_VERITY [0-9.]+|Mem(?:Total|Available): +[0-9]+ kB|"
                             r"NASFLOE_RAUC_KERNEL_PROBE_PASS)$", lab, re.MULTILINE)
        if len(markers) != 4 or not markers[0].startswith("DM_VERITY ") or markers[-1] != "NASFLOE_RAUC_KERNEL_PROBE_PASS":
            raise RuntimeError("Lab kernel checks failed:\n" + lab)
        print("\n".join(markers))


if __name__ == "__main__":
    main()
