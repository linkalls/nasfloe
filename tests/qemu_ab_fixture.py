#!/usr/bin/env python3
"""Verify firmware can boot slot B if slot A cannot load, using only copies."""
import argparse
import os
import shutil
import struct
import tempfile
import uuid
import zlib
from pathlib import Path

from qemu_raid1 import IMAGE_DIR
from qemu_uefi import checksum, verify_disk_boot

ESP = uuid.UUID("39800c25-2d7d-492e-aa08-a6cab6665199")
A = uuid.UUID("5abd76c7-31a3-4391-ba23-571b1eb56c01")
B = uuid.UUID("aedff51d-4ffe-4d6d-b90b-dc363b975b21")
STATE = uuid.UUID("8b947228-cae0-452a-8824-fa3f252e51d5")
SECTOR = 512


def slot_offsets(file: Path) -> dict[uuid.UUID, int]:
    with file.open("rb") as stream:
        stream.seek(SECTOR)
        header = stream.read(SECTOR)
        if len(header) != SECTOR or header[:8] != b"EFI PART":
            raise ValueError("not a GPT test disk")
        header_len, stored_crc = struct.unpack_from("<II", header, 12)
        if not 92 <= header_len <= SECTOR:
            raise ValueError("invalid GPT header length")
        crc_header = header[:16] + b"\0" * 4 + header[20:header_len]
        if zlib.crc32(crc_header) != stored_crc:
            raise ValueError("test disk GPT header corrupt")
        first, last = struct.unpack_from("<QQ", header, 40)
        table_lba, count, size, table_crc = struct.unpack_from("<QIII", header, 72)
        if not (table_lba == 2 and 3 <= count <= 128 and size == 128
                and first >= table_lba + (count * size + SECTOR - 1) // SECTOR
                and first <= last < file.stat().st_size // SECTOR):
            raise ValueError("unexpected GPT fixture geometry")
        stream.seek(table_lba * SECTOR)
        table = stream.read(count * size)
        if len(table) != count * size or zlib.crc32(table) != table_crc:
            raise ValueError("test disk GPT table corrupt")
    slots = {}
    occupied = []
    for off in range(0, len(table), size):
        entry = table[off:off + size]
        if not any(entry[:16]):
            continue
        name = uuid.UUID(bytes_le=entry[16:32])
        start, end = struct.unpack_from("<QQ", entry, 32)
        if not first <= start <= end <= last or any(start <= b and a <= end for a, b in occupied):
            raise ValueError("invalid partition extent")
        occupied.append((start, end))
        if name in (ESP, A, B, STATE):
            extent_mib = 40 if name == ESP else 16
            if name in slots or end - start + 1 != extent_mib * 1024**2 // SECTOR:
                raise ValueError("unexpected test slot")
            slots[name] = start * SECTOR
    if set(slots) != {ESP, A, B, STATE}:
        raise ValueError("fixture requires separate ESP, A, B and state partitions")
    return slots


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ram", type=int, choices=(256, 512), default=256)
    cli.add_argument("--ovmf-code", required=True, type=Path)
    cli.add_argument("--ovmf-vars", required=True, type=Path)
    args = cli.parse_args()
    source = IMAGE_DIR / "nasfloe-x86_64-ab-fixture.img"
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    if not qemu or not all(p.is_file() for p in (source, args.ovmf_code, args.ovmf_vars)):
        cli.error("need QEMU, A/B fixture image, and matching OVMF code/vars files")
    original = checksum(source)
    offset = slot_offsets(source)[A]
    fail = b"error: unknown filesystem."
    verify_disk_boot(qemu, args.ram, source, args.ovmf_code, args.ovmf_vars,
                     label="ab-slot-a", expected=(b"nasfloe_slot=A",),
                     forbidden=(fail, b"nasfloe_slot=B"))
    with tempfile.TemporaryDirectory(prefix="nasfloe-ab-", dir="/tmp") as scratch:
        broken = Path(scratch) / "disposable.img"
        shutil.copyfile(source, broken)
        with broken.open("r+b") as disk:
            disk.seek(offset)
            disk.write(b"\0" * SECTOR)  # Remove the FAT16 boot sector only in slot A.
        verify_disk_boot(qemu, args.ram, broken, args.ovmf_code, args.ovmf_vars,
                         label="ab-slot-b-fallback", expected=(fail, b"nasfloe_slot=B"),
                         forbidden=(b"nasfloe_slot=A",))
    if checksum(source) != original:
        raise RuntimeError("original A/B fixture changed")
    print(f"A/B LOAD FALLBACK PASS ram={args.ram}MiB")


if __name__ == "__main__":
    main()
