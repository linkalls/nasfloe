"""Host checks for the native RAUC interruption fixture's disk assertions."""
from pathlib import Path
import runpy
import tempfile
import unittest

verify = runpy.run_path(str(Path(__file__).with_name("native-smb-stock-uefi.py")))["verify_partial_stage"]


class PartialStageTest(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.original = Path(scratch) / "original"
        self.actual = Path(scratch) / "actual"
        self.before = b"a" * 512
        self.replacement = b"b" * 512
        # Span a 1 MiB read boundary; preserve unrelated bytes before and after.
        self.offset = 1024**2 - 512
        self.prefix = b"g" * self.offset
        self.suffix = b"t" * 512
        self.original.write_bytes(self.prefix + self.before * 2 + self.suffix)

    def write(self, slots):
        self.actual.write_bytes(self.prefix + slots + self.suffix)

    def verify(self):
        return verify(self.original, self.actual, self.offset, self.replacement * 2)

    def test_mixed_complete_sectors(self):
        self.write(self.replacement + self.before)
        self.assertEqual(self.verify(), (1, 1))

    def test_noop_and_complete_rejected(self):
        for sector in self.before, self.replacement:
            with self.subTest(sector=sector[:1]):
                self.write(sector * 2)
                with self.assertRaisesRegex(RuntimeError, "both old and new"):
                    self.verify()

    def test_wrong_sector_rejected(self):
        self.write(self.replacement + b"x" * 512)
        with self.assertRaisesRegex(RuntimeError, "unexpected sector"):
            self.verify()

    def test_other_extents_and_size_rejected(self):
        mixed = self.replacement + self.before
        for prefix, suffix in ((b"x" + self.prefix[1:], self.suffix),
                               (self.prefix, b"x" + self.suffix[1:]),
                               (self.prefix, self.suffix + b"x")):
            with self.subTest(disk_size=len(prefix + mixed + suffix)):
                self.actual.write_bytes(prefix + mixed + suffix)
                with self.assertRaisesRegex(RuntimeError, "extent|outside"):
                    self.verify()
