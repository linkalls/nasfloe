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
import uuid
from pathlib import Path

from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import verify_disk_boot


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ram", type=int, choices=(256, 512), default=256)
    parser.add_argument("--loader", choices=("sata", "usb", "usb-duplicate"))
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
        handoff = f" nasfloe_test_bli={args.loader}" if args.loader else ""
        config.write_text(original.replace(
            "nasfloe_boot=uefi-disk", "nasfloe_boot=uefi-disk rdinit=/nasfloe-test/firmware" + handoff,
        ))
        subprocess.run([host / "grub-script-check", config], check=True, timeout=10)
        # This disposable fixture uses the versioned genimage layout, whose
        # single ESP starts at 1 MiB. Do not write to the source artifact.
        for src, dest in ((initrd, "::/rootfs.cpio.gz"), (config, "::/EFI/BOOT/grub.cfg")):
            subprocess.run([host / "mcopy", "-o", "-i", f"{disk}@@1048576", src, dest],
                           check=True, timeout=15)
        if args.loader:
            grub = IMAGE_DIR.parent / "build/grub2-2.12/build-x86_64-efi/grub-core"
            efi = tmp / "BOOTX64.EFI"
            subprocess.run([host / "grub-mkimage", "-d", grub, "-O", "x86_64-efi",
                            "-o", efi, "-p", "/EFI/BOOT", "boot", "linux", "fat",
                            "part_gpt", "bli", "normal", "serial"], check=True, timeout=15)
            subprocess.run([host / "mcopy", "-o", "-i", f"{disk}@@1048576",
                            efi, "::/EFI/BOOT/BOOTX64.EFI"], check=True, timeout=15)
        label = "firmware-boot" + (f"-{args.loader}" if args.loader else "")
        stages = ("UNMOUNTED", "MOUNTED")
        prefixes = tuple(f"NASFLOE_FIRMWARE_{stage} " for stage in stages)
        extra = ("NASFLOE_LOADER_ESP_INITIAL ",) + (("NASFLOE_LOADER_ESP_SETTLED ",
                 "NASFLOE_LOADER_ESP_INCOMPLETE ") if args.loader else ())
        verify_disk_boot(qemu, args.ram, disk, args.ovmf_code, args.ovmf_vars,
                         label=label, expected=tuple(map(str.encode, prefixes + extra)),
                         init_marker=b"Run /nasfloe-test/firmware as init process",
                         usb=args.loader in ("usb", "usb-duplicate"),
                         companion=disk if args.loader == "usb-duplicate" else None)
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
        trace = output.read_text(errors="replace")

        def esp_report(stage):
            prefix = f"NASFLOE_LOADER_ESP_{stage} "
            found = re.findall(re.escape(prefix) + r"([^\r\n]+)", trace)
            assert len(found) == 1, (stage, found)
            report = json.loads(found[0])
            assert report["schema"] == 1 and report["read_only_api"] is True
            assert report["mutations_authorized"] is False
            assert report["boot_media_verified"] is False
            return report

        if not args.loader:
            initial = esp_report("INITIAL")
            assert initial["status"] == "loader_hint_unavailable" and initial["protected_candidate"] is None
        if args.loader:
            # GRUB emits a string using boot-service+runtime flags and no NV bit.
            values = re.findall(r"NASFLOE_BLI_VAR ([a-f0-9]+)", trace)
            assert len(values) == 1, f"no unique loader variable in {output}"
            raw = bytes.fromhex(values[0])
            esp = uuid.UUID("39175c7f-ba95-448f-af96-45ab79699f11")
            assert raw[:4] == b"\x06\0\0\0"
            assert len(raw) == 78 and raw[-2:] == b"\0\0"
            assert uuid.UUID(raw[4:-2].decode("utf-16-le")) == esp
            matches = [(name, bus) for name, bus, value in re.findall(
                r"NASFLOE_BLI_GPT (\w+) (\w+) ([a-f0-9]+)", trace) if value == esp.bytes_le.hex()]
            expected_buses = {"sata": ["sata"], "usb": ["usb"],
                              "usb-duplicate": ["usb", "virtio"]}[args.loader]
            assert sorted(bus for _, bus in matches) == expected_buses
            assert len({name for name, _ in matches}) == len(matches)
            unique_parent = matches[0][0] if len(matches) == 1 else None
            print(f"LOADER FIXTURE PASS {args.loader} matches={matches} unique_parent={unique_parent}")
            result = esp_report("SETTLED")
            incomplete = esp_report("INCOMPLETE")
            assert incomplete["status"] == "scan_incomplete" and incomplete["protected_candidate"] is None
            if unique_parent:
                assert result["status"] == "unique_visible_esp", result
                ids = re.findall(rf"NASFLOE_BLI_ID {re.escape(unique_parent)} (\d+):(\d+) (\d+)", trace)
                assert len(ids) == 1
                major, minor, diskseq = map(int, ids[0])
                assert result["protected_candidate"] == dict(major=major, minor=minor, diskseq=diskseq, partition=1)
            else:
                assert result["status"] == "ambiguous_partition_uuid", result
                assert result["protected_candidate"] is None
            print(f"READ-ONLY LOADER ESP PASS {args.loader} {result}")
        print(f"FIRMWARE OBSERVATION PASS ram={args.ram}MiB {json.dumps(mounted)}")


if __name__ == "__main__":
    main()
