"""Exercise the private installer's serial protocol without firmware or block devices."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import qemu_install_usb

from qemu_install_usb import confirmation_reply, console_run


SERIAL = "nf-t-0123456789ab"
SECTORS = 131072
PROMPT = b"NASFLOE_USB_CONFIRM INSTALL nf-t-0123456789ab 252:16@3 131072"


class UsbConfirmationTest(unittest.TestCase):
    def test_replies(self):
        for mode, expected in (
            ("approve", b"INSTALL nf-t-0123456789ab 252:16@3 131072"),
            ("wrong-serial", b"INSTALL nf-install-preserve 252:16@3 131072"),
            ("stale", b"INSTALL nf-t-0123456789ab 252:16@4 131072"),
            ("cancel", b"CANCEL"),
            ("cancel-occupied", b""),
        ):
            with self.subTest(mode=mode):
                self.assertEqual(confirmation_reply(PROMPT, mode, SERIAL, SECTORS), expected)

    def test_refuse_unexpected_target_or_ambiguous_stage(self):
        for line in (PROMPT + b" ", PROMPT.replace(b"0123456789ab", b"1123456789ab"),
                     PROMPT.replace(b"131072", b"262144"), PROMPT.replace(b"@3", b"@0")):
            with self.subTest(line=line), self.assertRaises(ValueError):
                confirmation_reply(line, "approve", SERIAL, SECTORS)
        with self.assertRaises(ValueError):
            confirmation_reply(PROMPT, "duplicate", SERIAL, SECTORS)

    def test_serial_conversation(self):
        marker = b"NASFLOE_INSTALL_COPIED"
        script = ("import sys\n"
                  f"sys.stdout.buffer.write({PROMPT!r} + b'\\r\\n'); sys.stdout.flush()\n"
                  f"assert input().encode() == {PROMPT.split(b' ', 1)[1]!r}\n"
                  f"print({marker.decode()!r})")
        with tempfile.TemporaryDirectory() as tmp:
            console_run([sys.executable, "-c", script], "approve", SERIAL, SECTORS,
                        marker, Path(tmp) / "console.log")

    def test_ambiguous_refusal_requires_specific_result_and_no_prompt(self):
        marker = b"NASFLOE_INSTALL_AMBIGUOUS_TARGET"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "console.log"
            for result in (marker, b"NASFLOE_INSTALL_FAILED 1"):
                cmd = [sys.executable, "-c", f"print({result.decode()!r})"]
                if result == marker:
                    console_run(cmd, "duplicate", SERIAL, SECTORS, marker, path)
                else:
                    with self.assertRaises(RuntimeError):
                        console_run(cmd, "duplicate", SERIAL, SECTORS, marker, path)

    def test_host_detects_write_to_unrelated_disk_on_cancel(self):
        def build_usb(tmp, *args):
            usb = tmp / "usb.img"
            usb.write_bytes(b"read-only USB fixture")
            return usb

        def change_sentinel(cmd, mode, *args):
            self.assertEqual(mode, "cancel")
            drive = next(opt for opt in cmd if opt.startswith("if=none,id=preserve,"))
            guard = Path(drive.split("file=", 1)[1])
            with guard.open("r+b") as stream:
                stream.seek(1024)
                stream.write(b"unexpected change")
            raise RuntimeError("simulated console failure")

        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stock = root / "stock.img"
            stock.write_bytes(bytes(4096))
            with (patch.object(qemu_install_usb, "IMAGE_DIR", root / "images"),
                  patch.object(qemu_install_usb, "build_usb", build_usb),
                  patch.object(qemu_install_usb, "console_run", change_sentinel)):
                with self.assertRaisesRegex(RuntimeError, r"guard.img during cancel"):
                    qemu_install_usb.check_usb("unused", 256, stock, stock, stock, stock, False)


if __name__ == "__main__":
    unittest.main()
