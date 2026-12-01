#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Run the read-only slot observation in both boots of the disposable A/B fixture."""
import argparse
import gzip
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from qemu_ab_fixture import A, B, SECTOR, slot_offsets
from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import checksum, verify_disk_boot


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ram", type=int, choices=(256, 512), default=256)
    cli.add_argument("--ovmf-code", type=Path, required=True)
    cli.add_argument("--ovmf-vars", type=Path, required=True)
    args = cli.parse_args()
    source = IMAGE_DIR / "nasfloe-x86_64-ab-fixture.img"
    rootfs = IMAGE_DIR / "rootfs.cpio.gz"
    mcopy = IMAGE_DIR.parent / "host/bin/mcopy"
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    if not qemu or not all(p.is_file() for p in (source, rootfs, mcopy, args.ovmf_code, args.ovmf_vars)):
        cli.error("need the built A/B fixture, host mcopy, QEMU and matching OVMF")

    hook = b"""#!/bin/sh
[ "${1:-}" = start ] || exit 0
exec >/dev/console 2>&1
report=$(sh /guest_slot_preflight.sh)
printf 'NASFLOE_SLOT_PREFLIGHT %s %s\n' "$?" "$report"
"""
    utility = (ROOT / "tools/guest_slot_preflight.sh").read_bytes()
    archive = newc_entry("guest_slot_preflight.sh", utility, 0o100644, 1)
    archive += newc_entry("etc/init.d/S99nasfloe-slot-preflight", hook, 0o100755, 2)
    archive += newc_entry("TRAILER!!!", b"", 0, 3)

    original = checksum(source)
    with tempfile.TemporaryDirectory(prefix="nasfloe-slot-preflight-", dir=IMAGE_DIR.parent) as tmp:
        fixture = Path(tmp) / "fixture.img"
        shutil.copyfile(source, fixture)
        offsets = slot_offsets(fixture)
        initrd = Path(tmp) / "rootfs.cpio.gz"
        with initrd.open("xb") as dest, rootfs.open("rb") as base:
            shutil.copyfileobj(base, dest)
            dest.write(gzip.compress(archive, mtime=0))
        for slot in (A, B):
            subprocess.run([mcopy, "-o", "-i", f"{fixture}@@{offsets[slot]}",
                            initrd, "::rootfs.cpio.gz"], check=True, timeout=15)
        for active, inactive, active_number, inactive_number in (("A", "B", 2, 3), ("B", "A", 3, 2)):
            if active == "B":
                with fixture.open("r+b") as disk:
                    disk.seek(offsets[A])
                    disk.write(b"\0" * SECTOR)
            verify_disk_boot(
                qemu, args.ram, fixture, args.ovmf_code, args.ovmf_vars,
                label=f"ab-slot-preflight-{active}",
                expected=(
                    f"nasfloe_slot={active}".encode(),
                    b'NASFLOE_SLOT_PREFLIGHT 0 {"schema":1,"source":"guest","status":"observed"',
                    f'"active":{{"slot":"{active}","partition":{active_number},'.encode(),
                    f'"inactive":{{"slot":"{inactive}","partition":{inactive_number},'.encode(),
                    b'"mutations_authorized":false}',
                ),
                forbidden=(f"nasfloe_slot={inactive}".encode(),),
            )
    if checksum(source) != original:
        raise SystemExit("original A/B fixture changed")


if __name__ == "__main__":
    main()
