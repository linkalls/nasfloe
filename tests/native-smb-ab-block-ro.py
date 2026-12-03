#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise read-only slot and disk flags on a disposable QEMU image."""
import argparse
import hashlib
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile

from fixture_gpt import inspect_native_ab

HERE = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("ovmf_code", type=Path)
    parser.add_argument("ovmf_vars", type=Path)
    parser.add_argument("--bus", choices=("sata", "virtio"), default="virtio")
    cfg = parser.parse_args()
    build = cfg.build.resolve()
    image = build / "images/nasfloe-native-smb-x86_64-uefi-ab.img"
    if not image.is_file() or image.is_symlink():
        raise SystemExit("expected a regular packaged image")
    debugfs = build / "host/sbin/debugfs"
    qemu = os.environ.get("QEMU", "qemu-system-x86_64")
    runner = runpy.run_path(str(HERE / "native-smb-stock-uefi.py"))
    fixtures = runpy.run_path(str(HERE / "native-smb-ab-uefi.py"))
    original = runner["digest"](image)
    disk_id, parts = inspect_native_ab(image)
    a_start, a_size, a_uuid, _ = parts[1]
    with tempfile.TemporaryDirectory(prefix="nasfloe-native-block-ro-") as tmp:
        stage = Path(tmp)
        disk, a, ro, verify = (stage / n for n in ("disk.img", "a.ext4", "block-ro", "verify"))
        shutil.copyfile(image, disk)
        fs = HERE.parent / "buildroot-external/board/native-smb"
        subprocess.run([build / "host/bin/x86_64-linux-gcc", "-std=c11", "-Os",
                        "-Wall", "-Wextra", "-Werror", fs / "update-verify.c",
                        "-o", verify, "-lhogweed", "-lnettle"], check=True, timeout=30)
        with disk.open("rb") as source:
            source.seek(a_start)
            a.write_bytes(source.read(a_size))
        subprocess.run([build / "host/bin/x86_64-linux-gcc", "-D_GNU_SOURCE",
                        "-std=c11", "-Os", "-Wall", "-Wextra", "-Werror",
                        HERE / "native-smb-ab-block-ro.c", "-o", ro],
                       check=True, timeout=30)
        for source, dest, replacement in (
            (ro, "/opt/nasfloe-test-block-ro", False),
            (verify, "/usr/bin/nasfloe-update-verify", True),
            (fs / "update-status", "/usr/bin/nasfloe-update-status", True),
            (HERE / "native-smb-state-observer.sh", "/etc/init.d/S97stateobserver", False),
            (HERE / "native-smb-stock-observer.sh", "/etc/init.d/S98stockobserver", False),
            (HERE / "native-smb-ab-observer.sh", "/etc/init.d/S99observer", False),
            (HERE / "native-smb-ab-block-ro.sh", "/etc/init.d/S99blockroobserver", False),
        ):
            commands = [f"write {source} {dest}", f"set_inode_field {dest} mode 0100755"]
            if replacement:
                commands.insert(0, f"rm {dest}")
            for command in commands:
                subprocess.run([debugfs, "-w", "-R", command, a], check=True, timeout=20)
            stats = subprocess.check_output([debugfs, "-R", f"stat {dest}", a], timeout=20)
            exact = subprocess.check_output([debugfs, "-R", f"cat {dest}", a], timeout=20)
            if b"Mode:  0755" not in stats or exact != source.read_bytes():
                raise RuntimeError(f"fixture readback mismatch: {dest}")
        fixtures["install_verify_fixtures"](
            HERE.parent, stage, a, debugfs, fixtures["EXPECTED_NATIVE_UPDATE"])
        subprocess.run([debugfs.with_name("e2fsck"), "-fn", a], check=True, timeout=20)
        expected = list(parts)
        data = a.read_bytes()
        if len(data) != a_size:
            raise RuntimeError("invalid private extent size")
        with disk.open("r+b") as writer:
            writer.seek(a_start)
            if writer.write(data) != a_size:
                raise RuntimeError("short write to private fixture")
        expected[1] = (*parts[1][:3], hashlib.sha256(data).digest())
        if inspect_native_ab(disk) != (disk_id, tuple(expected)):
            raise RuntimeError("fixture changed an unexpected partition")
        runner["boot"](qemu, disk, cfg.ovmf_code.resolve(), cfg.ovmf_vars.resolve(),
                       256, cfg.bus, True, state_check="mounted", slot="A", partuuid=str(a_uuid),
                       fixture_log=b"NASFLOE_NATIVE_BLOCK_RO_WITHHELD_AND_RESTORED")
    if runner["digest"](image) != original:
        raise RuntimeError("original packaged image changed")


if __name__ == "__main__":
    main()
