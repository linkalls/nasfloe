# SPDX-License-Identifier: Apache-2.0
"""Run the fixture's preflight-to-stage gate with synthetic guest observations."""
import hashlib
import json
import struct
import subprocess
import uuid
import zlib

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from qemu_ab_fixture import A, B, ESP, SECTOR, STATE, slot_offsets
from qemu_ab_signed_stage import preflight_then_stage
from qemu_uefi import checksum
from test_guest_update_preflight import GuestUpdateFixture, SIZE, manifest


def make_image(path, *, swap_slot_ids=False):
    """Regular-file GPT with the development geometry and recognizable slot bytes."""
    partitions = [
        (ESP, "esp", 2048, 81920, "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"),
        (B if swap_slot_ids else A, "slot-a", 83968, 32768, "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"),
        (A if swap_slot_ids else B, "slot-b", 116736, 32768, "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"),
        (STATE, "state", 149504, 32768, "0fc63daf-8483-4772-8e79-3d69d8477de4"),
    ]
    last = 182272 + 32
    table = bytearray(128 * 128)
    for i, (identity, name, start, sectors, kind) in enumerate(partitions):
        struct.pack_into("<16s16sQQQ72s", table, i * 128, uuid.UUID(kind).bytes_le,
                         identity.bytes_le, start, start + sectors - 1, 0, name.encode("utf-16le"))

    def header(at, alternate, entries):
        disk_id = uuid.UUID("167f8426-1b54-4334-8540-3e4a98f4a56b").bytes_le
        data = bytearray(struct.pack("<8sIIIIQQQQ16sQIII", b"EFI PART", 65536, 92, 0, 0,
                                     at, alternate, 34, last - 33, disk_id, entries,
                                     128, 128, zlib.crc32(table)))
        struct.pack_into("<I", data, 16, zlib.crc32(data))
        return data.ljust(SECTOR, b"\x00")

    with path.open("xb") as disk:
        mbr = bytearray(SECTOR)
        mbr[450] = 0xee
        struct.pack_into("<II", mbr, 454, 1, last)
        mbr[510:] = b"\x55\xaa"
        disk.write(mbr)
        disk.write(header(1, last, 2))
        disk.write(table)
        for _, name, start, _, _ in partitions:
            disk.seek(start * SECTOR)
            disk.write(name.encode())
        disk.seek((last - 32) * SECTOR)
        disk.write(table)
        disk.write(header(last, 1, last - 32))


class GuestStageTest(GuestUpdateFixture):
    def test_reject_without_writes_then_apply_exact_inactive_slot(self):
        image = self.root / "disposable.img"
        make_image(image)
        before = checksum(image)
        candidate = b"release-10".ljust(SIZE, b"\x00")
        metadata = manifest(digest=hashlib.sha256(candidate).hexdigest())

        def check(payload):
            self.payload.write_bytes(payload)
            r = self.gateway()
            r.check_returncode()
            self.assertEqual(json.loads(r.stdout), {
                "source": "fixture_input", "status": "verified",
                "running": "A", "target": "B", "mutations_authorized": False,
            })

        for data, signed, signer, error in (
            (candidate, metadata, Ed25519PrivateKey.generate(), "invalid signature"),
            (candidate, manifest(target="A", digest=hashlib.sha256(candidate).hexdigest()),
             self.signer, "wrong target"),
            (candidate[:-1], metadata, self.signer, "incomplete slot"),
            (bytes(SIZE), metadata, self.signer, "digest or canonical manifest mismatch"),
            (candidate, manifest(release=9), self.signer, "stale release"),
        ):
            with self.subTest(reason=error):
                self.sign(signed, signer)
                with self.assertRaises(subprocess.CalledProcessError) as exc:
                    preflight_then_stage(image, data, self.signer, check)
                self.assertIn(error, exc.exception.stderr)
                self.assertEqual(checksum(image), before)

        self.sign(metadata)
        swapped = self.root / "swapped.img"
        make_image(swapped, swap_slot_ids=True)
        swapped_hash = checksum(swapped)
        with self.assertRaisesRegex(ValueError, "slot extents disagree"):
            preflight_then_stage(swapped, candidate, self.signer, check)
        self.assertEqual(checksum(swapped), swapped_hash)

        start = slot_offsets(image)[B]
        with image.open("rb") as disk:
            prefix = hashlib.sha256(disk.read(start)).digest()
            disk.seek(start + SIZE)
            suffix = hashlib.file_digest(disk, "sha256").digest()
        staged = preflight_then_stage(image, candidate, self.signer, check)
        self.assertNotEqual(staged, before)
        with image.open("rb") as disk:
            self.assertEqual(hashlib.sha256(disk.read(start)).digest(), prefix)
            self.assertEqual(disk.read(SIZE), candidate)
            self.assertEqual(hashlib.file_digest(disk, "sha256").digest(), suffix)
