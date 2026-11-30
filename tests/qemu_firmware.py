#!/usr/bin/env python3
"""Observe the real OVMF BootCurrent option, using a disposable UEFI image."""
import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import verify_disk_boot


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ram", type=int, choices=(256, 512), default=256)
    parser.add_argument("--ovmf-code", type=Path, required=True)
    parser.add_argument("--ovmf-vars", type=Path, required=True)
    args = parser.parse_args()
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    if not qemu:
        parser.error("QEMU not found")
    board = ROOT / "buildroot-external/board/qemu-x86_64"
    host = IMAGE_DIR.parent / "host/bin"
    overlay = b"".join((
        newc_entry("nasfloe-test", b"", 0o40755, 1),
        newc_entry("nasfloe-test/firmware", (ROOT / "tests/guest-firmware.sh").read_bytes(), 0o100755, 2),
        newc_entry("TRAILER!!!", b"", 0, 3),
    ))
    with tempfile.TemporaryDirectory(prefix="nasfloe-firmware-") as scratch:
        tmp = Path(scratch)
        disk = tmp / "fixture.img"
        shutil.copyfile(IMAGE_DIR / "nasfloe-x86_64-uefi.img", disk)
        initrd = tmp / "rootfs.cpio.gz"
        with initrd.open("xb") as dst, (IMAGE_DIR / initrd.name).open("rb") as src:
            shutil.copyfileobj(src, dst)
            dst.write(gzip.compress(overlay, mtime=0))
        config = tmp / "grub.cfg"
        original = (board / "grub-uefi.cfg").read_text()
        assert original.count("nasfloe_boot=uefi-disk") == 1
        config.write_text(original.replace(
            "nasfloe_boot=uefi-disk", "nasfloe_boot=uefi-disk rdinit=/nasfloe-test/firmware",
        ))
        subprocess.run([host / "grub-script-check", config], check=True, timeout=10)
        # This disposable fixture uses the versioned genimage layout, whose
        # single ESP starts at 1 MiB. Do not write to the source artifact.
        for src, dest in ((initrd, "::/rootfs.cpio.gz"), (config, "::/EFI/BOOT/grub.cfg")):
            subprocess.run([host / "mcopy", "-o", "-i", f"{disk}@@1048576", src, dest],
                           check=True, timeout=15)
        label = "firmware-boot"
        stages = ("UNMOUNTED", "MOUNTED")
        prefixes = tuple(f"NASFLOE_FIRMWARE_{stage} " for stage in stages)
        verify_disk_boot(qemu, args.ram, disk, args.ovmf_code, args.ovmf_vars,
                         label=label, expected=tuple(map(str.encode, prefixes)),
                         init_marker=b"Run /nasfloe-test/firmware as init process")
        output = IMAGE_DIR.parent / "test-logs" / f"{label}-{args.ram}MiB.log"
        unmounted, mounted = (json.loads(re.findall(re.escape(prefix) + r"([^\r\n]+)",
                                                   output.read_text(errors="replace"))[0])
                              for prefix in prefixes)
        for row in (unmounted, mounted):
            assert row["read_only_api"] is True
            assert row["mutations_authorized"] is False
            assert row["boot_media_verified"] is False
        assert unmounted["status"] == "boot_current_unavailable"
        assert unmounted["firmware_entry"] is None
        assert unmounted["gpt_partition_hint"] is None
        assert re.fullmatch("Boot[0-9A-F]{4}", mounted["firmware_entry"] or "")
        if mounted["status"] == "gpt_partition_hint":
            assert mounted["gpt_partition_hint"] == {
                "partition": 1, "start_lba": 2048, "length_lba": 131072,
                "partuuid": "39175c7f-ba95-448f-af96-45ab79699f11",
            }
        else:
            assert mounted["status"] == "no_unique_gpt_hint"
            assert mounted["gpt_partition_hint"] is None
        print(f"FIRMWARE OBSERVATION PASS ram={args.ram}MiB {json.dumps(mounted)}")


if __name__ == "__main__":
    main()
