import subprocess
import tempfile
import unittest
from pathlib import Path

from qemu_raid1 import newc_entry


class NewcTest(unittest.TestCase):
    def test_header_and_alignment(self):
        sample = newc_entry("abcde", b"abc", 0o100755, 7)
        self.assertEqual(sample[:6], b"070701")
        self.assertEqual(int(sample[6:14], 16), 7)
        self.assertEqual(int(sample[54:62], 16), 3)
        self.assertEqual(int(sample[94:102], 16), 6)
        self.assertEqual(sample[110:116], b"abcde\0")
        self.assertEqual(sample[116:], b"abc\0")
        self.assertEqual(len(sample) % 4, 0)

    def test_extract_with_gnu_cpio(self):
        archive = b"".join((
            newc_entry("nasfloe-test", b"", 0o40755, 1),
            newc_entry("nasfloe-test/init", b"fixture", 0o100755, 2),
            newc_entry("TRAILER!!!", b"", 0, 3),
        ))
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["cpio", "-id", "--quiet"], input=archive, cwd=tmp, check=True)
            init = Path(tmp) / "nasfloe-test" / "init"
            self.assertEqual(init.read_bytes(), b"fixture")
            self.assertEqual(init.stat().st_mode & 0o777, 0o755)


if __name__ == "__main__":
    unittest.main()
