# SPDX-License-Identifier: Apache-2.0
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:
    Ed25519PrivateKey = None


ROOT = Path(__file__).resolve().parents[1]
BOARD = "qemu-x86_64"


@unittest.skipUnless(Ed25519PrivateKey, "optional host-only cryptography is not installed")
class PreflightTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        (self.dir / "public").write_bytes(public)
        self.image = b"test image" * 120000
        (self.dir / "image").write_bytes(self.image)
        self.manifest = (
            f"nasfloe-update-v1\nboard={BOARD}\nrelease=10\nsize={len(self.image)}\n"
            f"sha256={hashlib.sha256(self.image).hexdigest()}\n"
        ).encode()
        self.sign(self.manifest)

    def sign(self, manifest):
        (self.dir / "manifest").write_bytes(manifest)
        (self.dir / "sig").write_bytes(self.key.sign(manifest))

    def check(self, error=None, board=BOARD, current="9"):
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tools" / "update_preflight.py"), "--public-key", "public",
             "--signature", "sig", "--manifest", "manifest", "--board", board,
             "--current", current, "--image", "image"],
            cwd=self.dir, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 1 if error else 0, result.stderr)
        if error:
            self.assertEqual(result.stderr.strip(), "rejected: " + error)
            self.assertEqual(result.stdout, "")
        else:
            self.assertEqual(result.stdout.strip(), "preflight passed")

    def test_valid(self):
        self.check()

    def test_tampered_manifest(self):
        (self.dir / "manifest").write_bytes(self.manifest.replace(b"10\n", b"11\n"))
        self.check("invalid signature")

    def test_other_signer(self):
        (self.dir / "sig").write_bytes(Ed25519PrivateKey.generate().sign(self.manifest))
        self.check("invalid signature")

    def test_board_before_image_access(self):
        (self.dir / "image").unlink()
        self.check("board mismatch", board="other")

    def test_downgrade_and_replay(self):
        for current in ("11", "10"):
            with self.subTest(current=current):
                self.check("release must increase", current=current)

    def test_digest(self):
        (self.dir / "image").write_bytes(b"x" + self.image[1:])
        self.check("digest mismatch")

    def test_size(self):
        (self.dir / "image").write_bytes(self.image[:-1])
        self.check("image size mismatch")

    def test_duplicate_field(self):
        self.sign(self.manifest + b"board=other\n")
        self.check("invalid manifest")

    def test_signed_oversize_image(self):
        self.sign(self.manifest.replace(str(len(self.image)).encode(), b"8589934593"))
        self.check("invalid image size")

    def test_symbolic_image_is_not_followed(self):
        image = self.dir / "image"
        image.rename(self.dir / "actual-image")
        image.symlink_to("actual-image")
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tools" / "update_preflight.py"),
             "--public-key", "public", "--signature", "sig", "--manifest", "manifest",
             "--board", BOARD, "--current", "9", "--image", "image"],
            cwd=self.dir, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")

    def test_oversize_manifest(self):
        self.sign(b"x" * 513)
        self.check("input exceeds size limit")


if __name__ == "__main__":
    unittest.main()
