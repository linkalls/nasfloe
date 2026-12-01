#!/usr/bin/env python3
"""Test signed staging and boot of a different B payload on a disposable image."""
import argparse
import gzip
import hashlib
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from qemu_ab_fixture import A, B, ESP, SECTOR, STATE, slot_offsets
from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import checksum, verify_disk_boot

sys.path.insert(0, str(ROOT))
from tools.update_preflight import verify_contents, verify_manifest

BOARD = "qemu-x86_64"
CURRENT = "9"
SLOT_BYTES = 16 * 1024**2
RELEASE_MARKER = b"NASFLOE_STAGE_TEST_RELEASE_10"


def stage(disk: Path, immutable: bytes, manifest: bytes, signature: bytes, key: bytes) -> None:
    """This fixture has no caller-selectable slot, device or output path."""
    size, expected = verify_manifest(manifest, signature, key, BOARD, CURRENT)
    if size != SLOT_BYTES:
        raise ValueError("wrong fixture slot size")
    verify_contents(io.BytesIO(immutable), size, expected)
    offset = slot_offsets(disk)[B]
    fd = os.open(disk, os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(fd, "r+b") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or offset + size > info.st_size:
            raise ValueError("not an isolated regular disk image")
        f.seek(offset)
        if f.write(immutable) != size:
            raise OSError("short fixture write")
        f.flush()
        os.fsync(f.fileno())
        f.seek(offset)
        verify_contents(io.BytesIO(f.read(size)), size, expected)


def signed_manifest(board: str, release: str, payload: bytes) -> bytes:
    return (f"nasfloe-update-v1\nboard={board}\nrelease={release}\n"
            f"size={len(payload)}\nsha256={hashlib.sha256(payload).hexdigest()}\n").encode("ascii")


def range_digest(disk: Path, offset: int, replacement: bytes) -> bytes:
    digest = hashlib.sha256()
    with disk.open("rb") as f:
        while f.tell() < offset:
            chunk = f.read(min(offset - f.tell(), 1024**2))
            if not chunk:
                raise ValueError("truncated fixture")
            digest.update(chunk)
        digest.update(replacement)
        f.seek(offset + len(replacement))
        for block in iter(lambda: f.read(1024**2), b""):
            digest.update(block)
    return digest.digest()


def preflight_then_stage(disk: Path, payload: bytes, signer: Ed25519PrivateKey,
                         guest_check: Callable[[bytes], None]) -> bytes:
    """The harness owns the private image, signer and immutable candidate bytes."""
    before = checksum(disk)
    guest_check(payload)
    if checksum(disk) != before:
        raise ValueError("fixture changed during preflight")
    offsets = slot_offsets(disk)
    # Guest slot identity uses partition names/numbers and fixed extents. Bind
    # the UUID-based host writer to those extents before it can open the image.
    if offsets != {ESP: 2048 * SECTOR, A: 83968 * SECTOR, B: 116736 * SECTOR,
                   STATE: 149504 * SECTOR}:
        raise ValueError("guest slot extents disagree with fixture UUIDs")
    expected = range_digest(disk, offsets[B], payload)
    metadata = signed_manifest(BOARD, "10", payload)
    key = signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    stage(disk, payload, metadata, signer.sign(metadata), key)
    if checksum(disk) != expected:
        raise RuntimeError("signed staging changed bytes outside slot B")
    return expected


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ram", type=int, choices=(256, 512), default=256)
    cli.add_argument("--ovmf-code", type=Path, required=True)
    cli.add_argument("--ovmf-vars", type=Path, required=True)
    args = cli.parse_args()
    image = IMAGE_DIR / "nasfloe-x86_64-ab-fixture.img"
    initramfs = IMAGE_DIR / "rootfs.cpio.gz"
    mcopy = IMAGE_DIR.parent / "host/bin/mcopy"
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    if not qemu or not all(p.is_file() for p in (image, initramfs, mcopy, args.ovmf_code, args.ovmf_vars)):
        cli.error("build the A/B fixture and supply QEMU and matching OVMF files")
    original = checksum(image)
    with tempfile.TemporaryDirectory(prefix="nasfloe-signed-stage-", dir="/tmp") as temp:
        tmp = Path(temp)
        disk = tmp / "isolated.img"
        shutil.copyfile(image, disk)
        offsets = slot_offsets(disk)
        slot = tmp / "new-slot.img"
        with disk.open("rb") as f:
            f.seek(offsets[B])
            slot.write_bytes(f.read(SLOT_BYTES))

        hook = b'#!/bin/sh\n[ "$1" = start ] || exit 0\necho ' + RELEASE_MARKER + b' >&2\n'
        archive = newc_entry("etc/init.d/S99nasfloe-release-fixture", hook, 0o100755, 1)
        archive += newc_entry("TRAILER!!!", b"", 0, 2)
        augmented = tmp / "rootfs.cpio.gz"
        with augmented.open("xb") as out, initramfs.open("rb") as src:
            shutil.copyfileobj(src, out)
            out.write(gzip.compress(archive, mtime=0))
        subprocess.run([mcopy, "-o", "-i", slot, augmented, "::rootfs.cpio.gz"],
                       check=True, timeout=15)
        payload = slot.read_bytes()
        signer = Ed25519PrivateKey.generate()
        key = signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        manifest = signed_manifest(BOARD, "10", payload)
        signature = signer.sign(manifest)
        unknown = Ed25519PrivateKey.generate().sign(manifest)
        wrong_board = signed_manifest("other-board", "10", payload)
        old = signed_manifest(BOARD, CURRENT, payload)
        forged = payload[:-1] + bytes([payload[-1] ^ 1])

        for data, metadata, sig, reason in (
            (payload, manifest, unknown, "invalid signature"),
            (payload, wrong_board, signer.sign(wrong_board), "board mismatch"),
            (payload, old, signer.sign(old), "release must increase"),
            (forged, manifest, signature, "digest mismatch"),
        ):
            try:
                stage(disk, data, metadata, sig, key)
            except ValueError as error:
                if str(error) != reason or checksum(disk) != original:
                    raise RuntimeError("incorrect rejection or disk altered") from error
            else:
                raise RuntimeError(f"invalid update accepted: {reason}")

        expected = range_digest(disk, offsets[B], payload)
        if original == expected:
            raise RuntimeError("new payload is not different from the old one")
        stage(disk, payload, manifest, signature, key)
        if checksum(disk) != expected:
            raise RuntimeError("staging modified data outside B or wrote different bytes")
        verify_disk_boot(qemu, args.ram, disk, args.ovmf_code, args.ovmf_vars,
                         label="signed-stage-known-good-a", expected=(b"nasfloe_slot=A",),
                         forbidden=(RELEASE_MARKER, b"nasfloe_slot=B"))
        with disk.open("r+b") as f:
            f.seek(offsets[A])
            f.write(b"\0" * SECTOR)
        verify_disk_boot(qemu, args.ram, disk, args.ovmf_code, args.ovmf_vars,
                         label="signed-stage-updated-b",
                         expected=(b"nasfloe_slot=B", RELEASE_MARKER),
                         forbidden=(b"nasfloe_slot=A",))
        if checksum(image) != original:
            raise RuntimeError("source fixture changed")
    print(f"SIGNED STAGE PASS ram={args.ram}MiB update=10")


if __name__ == "__main__":
    main()
