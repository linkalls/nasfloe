"""Verify 512-byte-sector QEMU fixtures; expand the single-ESP image only."""
import hashlib
import shutil
import stat
import struct
import subprocess
import uuid
import zlib
from pathlib import Path

SECTOR = 512
GPT_ENTRIES = 128
ENTRY_BYTES = 128
TABLE_BYTES = GPT_ENTRIES * ENTRY_BYTES
ESP = uuid.UUID("c12a7328-f81f-11d2-ba4b-00a0c93ec93b").bytes_le
LINUX_DATA = uuid.UUID("0fc63daf-8483-4772-8e79-3d69d8477de4").bytes_le
GPTH = struct.Struct("<8sIIIIQQQQ16sQIII")


def require(test, reason):
    if not test:
        raise ValueError("invalid fixture GPT: " + reason)


def _inspect_partitions(path: Path, types):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size >= 4 * 1024 * 1024
            and info.st_size % SECTOR == 0, "expected a sector-aligned regular file")
    last = info.st_size // SECTOR - 1
    with path.open("rb") as stream:
        mbr = stream.read(SECTOR)
        require(mbr[510:] == b"\x55\xaa" and mbr[450] == 0xee
                and struct.unpack_from("<II", mbr, 454) == (1, last)
                and mbr[462:510] == bytes(48), "protective MBR")

        def table(lba, expected_other):
            stream.seek(lba * SECTOR)
            raw = stream.read(SECTOR)
            (sig, rev, size, crc, reserved, current, other, first, usable, disk_id,
             offset, nentries, entry_size, table_crc) = GPTH.unpack_from(raw)
            require(sig == b"EFI PART" and rev == 0x10000 and size == GPTH.size
                    and not reserved and raw[size:] == bytes(SECTOR - size), "header")
            zero_crc = raw[:16] + bytes(4) + raw[20:size]
            require(zlib.crc32(zero_crc) == crc and (current, other) == (lba, expected_other),
                    "header CRC or alternate location")
            table_lbas = TABLE_BYTES // SECTOR
            require(nentries == GPT_ENTRIES and entry_size == ENTRY_BYTES
                    and disk_id != bytes(16)
                    and 2 + table_lbas <= first <= usable < last - table_lbas,
                    "entry geometry")
            require(offset == (2 if current == 1 else last - table_lbas), "entry array location")
            stream.seek(offset * SECTOR)
            entries = stream.read(TABLE_BYTES)
            require(len(entries) == TABLE_BYTES and zlib.crc32(entries) == table_crc,
                    "entry array CRC")
            return first, usable, disk_id, entries

        first, usable, disk_id, entries = table(1, last)
        require((first, usable, disk_id, entries) == table(last, 1), "GPT copies differ")
        require(entries[len(types) * ENTRY_BYTES:] == bytes(TABLE_BYTES - len(types) * ENTRY_BYTES),
                "unexpected additional partition")
        parts = []
        prior_end = first - 1
        ids = {bytes(16), disk_id}
        for index, kind in enumerate(types):
            entry = entries[index * ENTRY_BYTES:(index + 1) * ENTRY_BYTES]
            part_id = entry[16:32]
            require(entry[:16] == kind and part_id not in ids, "partition type or UUID")
            ids.add(part_id)
            start, end = struct.unpack_from("<QQ", entry, 32)
            require(prior_end < start <= end <= usable, "partition bounds or overlap")
            prior_end = end
            stream.seek(start * SECTOR)
            digest = hashlib.sha256()
            remaining = length = (end - start + 1) * SECTOR
            while remaining:
                block = stream.read(min(remaining, 1024 * 1024))
                require(bool(block), "truncated partition")
                digest.update(block)
                remaining -= len(block)
            parts.append((start * SECTOR, length, uuid.UUID(bytes_le=part_id), digest.digest()))
        return uuid.UUID(bytes_le=disk_id), tuple(parts)


def inspect(path: Path) -> tuple[int, int, uuid.UUID, uuid.UUID, bytes]:
    disk_id, ((offset, length, part_id, digest),) = _inspect_partitions(path, (ESP,))
    return offset, length, disk_id, part_id, digest


def inspect_native(path: Path):
    """Identify and hash both the ESP and Linux system partition."""
    return _inspect_partitions(path, (ESP, LINUX_DATA))


def inspect_native_state(path: Path):
    """Identify the ESP, system and opt-in state partition."""
    return _inspect_partitions(path, (ESP, LINUX_DATA, LINUX_DATA))


def inspect_native_ab(path: Path):
    """Identify and hash the ESP, two system slots, and reserved state."""
    return _inspect_partitions(path, (ESP, LINUX_DATA, LINUX_DATA, LINUX_DATA))


def expand_fixture(source: Path, scratch: Path, genimage: Path) -> Path:
    expected = inspect(source)
    offset, length, disk_id, part_id, _ = expected
    capacity = 128 * 1024 * 1024
    require(source.stat().st_size < capacity, "fixture must grow")
    scratch.mkdir()
    for name in ("root", "input", "output"):
        (scratch / name).mkdir()
    with source.open("rb") as src, (scratch / "input/esp.vfat").open("xb") as dst:
        src.seek(offset)
        for i in range(0, length, 1024 * 1024):
            block = src.read(min(length - i, 1024 * 1024))
            require(len(block) == min(length - i, 1024 * 1024), "truncated source ESP")
            dst.write(block)
    (scratch / "image.cfg").write_text(f"""
image expanded.img {{
    size = {capacity}
    hdimage {{
        partition-table-type = "gpt"
        disk-uuid = "{disk_id}"
    }}
    partition esp {{
        image = "esp.vfat"
        partition-type-uuid = U
        partition-uuid = "{part_id}"
        offset = {offset}
    }}
}}
""")
    subprocess.run([genimage, "--config", scratch / "image.cfg", "--inputpath", scratch / "input",
                    "--outputpath", scratch / "output", "--tmppath", scratch / "stage",
                    "--rootpath", scratch / "root"], check=True, timeout=30)
    image = scratch / "output/expanded.img"
    require(image.stat().st_size == capacity and inspect(image) == expected,
            "expanded media changed the partition")
    return image


def reject_naive_copy(source: Path, scratch: Path, capacity: int) -> None:
    stale = scratch / "misplaced-backup.img"
    shutil.copyfile(source, stale)
    with stale.open("r+b") as stream:
        stream.truncate(capacity)
    try:
        inspect(stale)
    except ValueError as exc:
        require(str(exc) == "invalid fixture GPT: protective MBR", "wrong naive-copy failure")
    else:
        raise RuntimeError("the GPT verifier accepted a stale protective MBR")
    # Correcting only the MBR does not fix the stale alternate GPT location.
    with stale.open("r+b") as stream:
        stream.seek(458)
        stream.write(struct.pack("<I", capacity // SECTOR - 1))
    try:
        inspect(stale)
    except ValueError as exc:
        require(str(exc) == "invalid fixture GPT: header CRC or alternate location",
                "wrong stale-backup failure")
    else:
        raise RuntimeError("the GPT verifier accepted an image with stale backup metadata")
