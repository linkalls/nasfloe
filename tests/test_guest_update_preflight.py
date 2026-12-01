# SPDX-License-Identifier: Apache-2.0
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from test_guest_slot_preflight import GuestSlotFixture

TOOLS = Path(__file__).resolve().parents[1] / "tools"
SIZE = 16 * 1024 * 1024
DIGEST = hashlib.sha256(bytes(SIZE)).hexdigest()


def manifest(target="B", release=10, digest=DIGEST):
    return (f"nasfloe-guest-update-v1\nboard=qemu-x86_64\ntarget={target}\n"
            f"release={release}\nsize={SIZE}\nsha256={digest}\n").encode()


def public_key(signer):
    return signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def build_verifier(output):
    flags = subprocess.check_output(["pkg-config", "--static", "--libs", "libcrypto"], text=True)
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-Os", "-static",
                    TOOLS / "guest_update_verify.c", "-o", output, *shlex.split(flags)],
                   check=True, timeout=60)


class GuestUpdateFixture(GuestSlotFixture):
    def setUp(self):
        super().setUp()
        self.tools = self.root / "tools"
        self.tools.mkdir()
        for name in ("guest_slot_preflight.sh", "guest_update_preflight.sh"):
            shutil.copy(TOOLS / name, self.tools)
        build_verifier(self.tools / "guest_update_verify")
        self.signer = Ed25519PrivateKey.generate()
        key = self.root / "etc/nasfloe/update.pub"
        key.parent.mkdir(parents=True)
        key.write_bytes(public_key(self.signer))
        self.mountinfo = self.root / "proc/self/mountinfo"
        self.mountinfo.parent.mkdir()
        self.mountinfo.write_text("17 1 259:4 / /nasfloe-state ro - ext4 /dev/test ro\n")
        self.policy = self.root / "nasfloe-state/update-policy"
        self.policy.parent.mkdir()
        self.policy.write_bytes(b"nasfloe-state-v1\nslot=A\nrelease=9\n")
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.payload = self.bundle / "slot.img"
        with self.payload.open("wb") as slot:
            slot.truncate(SIZE)
        self.sign(manifest())

    def sign(self, data, signer=None):
        (self.bundle / "manifest").write_bytes(data)
        (self.bundle / "signature").write_bytes((signer or self.signer).sign(data))

    def gateway(self):
        return subprocess.run(["sh", self.tools / "guest_update_preflight.sh", "--fixture-root",
                               self.root, self.bundle], capture_output=True, text=True, timeout=5)


class GuestUpdateTest(GuestUpdateFixture):
    def run_gateway(self, error=None):
        r = self.gateway()
        self.assertEqual(r.returncode, int(error is not None), r)
        if error:
            self.assertIn(error, r.stderr)
            self.assertEqual(r.stdout, "")
        else:
            report = json.loads(r.stdout)
            self.assertEqual(report["source"], "fixture_input")
            self.assertEqual(report["status"], "verified")
            self.assertIs(report["mutations_authorized"], False)
            return report

    def test_both_directions(self):
        for running, target in (("A", "B"), ("B", "A")):
            self.boot(running)
            self.policy.write_text(f"nasfloe-state-v1\nslot={running}\nrelease=9\n")
            self.sign(manifest(target))
            result = self.run_gateway()
            self.assertEqual((result["running"], result["target"]), (running, target))

    def test_rejected_bundles(self):
        self.sign(manifest(), Ed25519PrivateKey.generate())
        self.run_gateway("invalid signature")
        self.sign(manifest("A"))
        self.run_gateway("wrong target")
        self.sign(manifest(release=9))
        self.run_gateway("stale release")
        self.sign(manifest(digest="0" * 64))
        self.run_gateway("digest or canonical manifest mismatch")
        self.sign(manifest())
        self.payload.write_bytes(b"short")
        self.run_gateway("incomplete slot")
        self.payload.unlink()
        self.payload.symlink_to(self.policy)
        self.run_gateway("nonregular")

    def test_rejected_state(self):
        for invalid in (b"slot=A\nrelease=9\n", b"nasfloe-state-v1\nslot=B\nrelease=9\n",
                        b"nasfloe-state-v1\nslot=A\nrelease=09\n",
                        b"nasfloe-state-v1\nslot=A\nrelease=9\n\x00"):
            self.policy.write_bytes(invalid)
            self.run_gateway("bundle_or_policy")
        row = self.mountinfo.read_text()
        for invalid in (row.replace("259:4", "259:3"), row.replace(" ro", " rw"),
                        row + row.replace("/nasfloe-state ", "/nasfloe-state/update-policy ")):
            self.mountinfo.write_text(invalid)
            self.run_gateway("state_mount")


if __name__ == "__main__":
    unittest.main()
