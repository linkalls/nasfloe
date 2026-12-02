# SPDX-License-Identifier: Apache-2.0
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest


SCRIPT = (Path(__file__).resolve().parents[1] /
          "buildroot-external/board/native-smb/provision-update-policy")
KEY = "0123456789abcdef" * 4


class NativeUpdatePolicy(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.target = Path(work.name)
        (self.target / "etc").mkdir()
        self.policy = self.target / "etc/nasfloe-update-policy"

    def provision(self, release=None, key=None):
        env = os.environ.copy()
        for name, value in (("NASFLOE_IMAGE_RELEASE", release),
                            ("NASFLOE_UPDATE_PUBLIC_KEY_HEX", key)):
            env.pop(name, None)
            if value is not None:
                env[name] = value
        return subprocess.run(["sh", SCRIPT, self.target], env=env, text=True,
                              capture_output=True, timeout=5)

    def test_canonical_policy_and_default_removal(self):
        self.assertEqual(self.provision().returncode, 0)
        self.assertFalse(self.policy.exists())
        for release in ("0", "123", "999999999999999999"):
            result = self.provision(release, KEY)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.policy.read_bytes(),
                             f"nasfloe-native-policy-v1\nrelease={release}\npublic_key={KEY}\n".encode())
            self.assertEqual(stat.S_IMODE(self.policy.stat().st_mode), 0o644)
        self.assertEqual(self.provision().returncode, 0)
        self.assertFalse(self.policy.exists())

    def test_invalid_input_leaves_previous_policy_untouched(self):
        self.assertEqual(self.provision("1", KEY).returncode, 0)
        previous = self.policy.read_bytes()
        for release, key in ((None, KEY), ("1", None), ("", ""), ("01", KEY),
                             ("+2", KEY), (" 2", KEY), ("2\n", KEY), ("２", KEY),
                             ("9" * 19, KEY), ("2", KEY[:-1]), ("2", KEY.upper()),
                             ("2", KEY[:63] + "\n"), ("2", "x" * 64)):
            with self.subTest(release=release, key=key):
                self.assertEqual(self.provision(release, key).returncode, 1)
                self.assertEqual(self.policy.read_bytes(), previous)
        self.assertEqual(list(self.policy.parent.iterdir()), [self.policy])
