# SPDX-License-Identifier: Apache-2.0
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

UTILITY = Path(__file__).resolve().parents[1] / "tools" / "guest_slot_preflight.sh"


class GuestSlotFixture(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.cmdline = self.root / "proc/cmdline"
        self.cmdline.parent.mkdir()
        self.boot("A")
        block = self.root / "sys/block"
        devices = self.root / "sys/devices"
        block.mkdir(parents=True)
        self.disk = devices / "nvme0n1"
        self.disk.mkdir(parents=True)
        (block / "nvme0n1").symlink_to("../devices/nvme0n1")
        (self.disk / "dev").write_text("259:0\n")
        (self.disk / "diskseq").write_text("9007199254740993\n")
        self.parts = []
        for i, (name, start, size) in enumerate([
            ("esp", 2048, 81920),
            ("slot-a", 83968, 32768),
            ("slot-b", 116736, 32768),
            ("state", 149504, 32768),
        ], start=1):
            part = self.disk / f"nvme0n1p{i}"
            self.parts.append(part)
            part.mkdir()
            for field, value in {
                "dev": f"259:{i}", "partition": i, "start": start, "size": size,
                "uevent": f"DEVTYPE=partition\nPARTN={i}\nPARTNAME={name}",
            }.items():
                (part / field).write_text(f"{value}\n")

    def boot(self, slot):
        self.cmdline.write_text(f"console=ttyS0 nasfloe_boot=uefi-disk nasfloe_slot={slot}\n")


class GuestSlotPreflightTest(GuestSlotFixture):
    def check(self, status, env=None):
        result = subprocess.run(
            ["sh", str(UTILITY), "--fixture-root", str(self.root)],
            capture_output=True, text=True, timeout=5, env=env,
        )
        self.assertEqual(result.returncode, int(status != "observed"), result)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(report["schema"], 1)
        self.assertEqual(report["source"], "fixture_input")
        self.assertEqual(report["status"], status)
        self.assertIs(report["mutations_authorized"], False)
        if status != "observed":
            self.assertIsNone(report["active"])
            self.assertIsNone(report["inactive"])
            self.assertNotIn("disk", report)
        return report

    def test_active_and_inactive_in_both_directions(self):
        identities = [
            {"slot": "A", "partition": 2, "dev": "259:2"},
            {"slot": "B", "partition": 3, "dev": "259:3"},
        ]
        for i, active in enumerate(identities):
            with self.subTest(slot=active["slot"]):
                self.boot(active["slot"])
                report = self.check("observed")
                self.assertEqual(report["disk"], {"dev": "259:0", "diskseq": "9007199254740993"})
                self.assertEqual(report["active"], active)
                self.assertEqual(report["inactive"], identities[1 - i])
        self.assertEqual((self.disk / "diskseq").read_text(), "9007199254740993\n")

    def test_unsupported_boot_markers(self):
        for params in (
            "nasfloe_slot=A",
            "nasfloe_boot=uefi-disk",
            "nasfloe_boot=uefi-disk nasfloe_slot=C",
            "nasfloe_boot=uefi-disk nasfloe_slot=A nasfloe_slot",
            "nasfloe_boot=uefi-disk nasfloe_slot=A nasfloe_slot=A",
            "nasfloe_boot=uefi-disk nasfloe_slot=B nasfloe_slot=A",
            "nasfloe_boot=uefi-disk nasfloe_boot=direct nasfloe_slot=A",
            'nasfloe_boot=uefi-disk other=" nasfloe_slot=A "',
            "nasfloe_boot=uefi-disk -- nasfloe_slot=A",
        ):
            with self.subTest(params=params):
                self.cmdline.write_text(params + "\n")
                self.check("unresolved_boot_marker")

    def test_missing_cmdline(self):
        self.cmdline.unlink()
        self.check("scan_incomplete")

    def test_second_partitioned_disk(self):
        shutil.copytree(self.disk, self.root / "sys/block/sdb")
        self.check("ambiguous_partitioned_disks")

    def test_unpartitioned_device(self):
        (self.root / "sys/block/loop0").mkdir()
        self.check("observed")

    def test_layout_mismatches(self):
        slot_a = self.parts[1]
        for field, content in (
            ("uevent", "PARTNAME=slot-b\n"),
            ("uevent", "PARTNAME=slot-a\nPARTNAME=slot-a\n"),
            ("uevent", "PARTNAME=slot-a \n"),
            ("start", "83969\n"),
            ("size", "32767\n"),
            ("dev", "259:3\n"),
            ("partition", "3\n"),
        ):
            with self.subTest(field=field, content=content):
                attr = slot_a / field
                before = attr.read_text()
                attr.write_text(content)
                self.check("fixture_layout_mismatch")
                attr.write_text(before)
        shutil.rmtree(slot_a)
        self.check("fixture_layout_mismatch")

    def test_missing_layout_data(self):
        (self.parts[2] / "uevent").unlink()
        self.check("scan_incomplete")

    def test_disk_sequence_changes_during_observation(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        fake_cat = bin_dir / "cat"
        fake_cat.write_text(
            '#!/bin/sh\n'
            'case "$1" in\n'
            '    */diskseq)\n'
            '        if mkdir "$TEST_DISKSEQ_READ" 2>/dev/null; then\n'
            "            printf '40\\n'\n"
            '        else\n'
            "            printf '41\\n'\n"
            '        fi ;;\n'
            '    *) exec "$TEST_REAL_CAT" "$@" ;;\n'
            'esac\n'
        )
        fake_cat.chmod(0o755)
        self.check("observation_changed", {
            **os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "TEST_DISKSEQ_READ": str(self.root / "diskseq-read"),
            "TEST_REAL_CAT": shutil.which("cat"),
        })
