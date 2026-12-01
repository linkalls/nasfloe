#!/usr/bin/env python3
"""Exercise native ext4 slot fallback through normal QEMU/OVMF disk boot."""
import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fixture_gpt import inspect_native_ab


def blank_slot(target, expected, indexes):
    _, parts = expected
    with target.open("r+b") as out:
        for i in indexes:
            start, _, _, _ = parts[i]
            # ext4's primary superblock lives within the first 4096 bytes.
            # No device paths allowed. Both inputs are temp regular files.
            out.seek(start)
            out.write(bytes(4096))
    disk_id, actual = inspect_native_ab(target)
    ids, _ = expected
    if disk_id != ids:
        raise RuntimeError("fixture changed disk ID")
    for i, (before, after) in enumerate(zip(parts, actual, strict=True)):
        if before[:3] != after[:3] or (before[3] != after[3]) != (i in indexes):
            raise RuntimeError("failure injection contaminated another partition")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("ovmf_code", type=Path)
    parser.add_argument("ovmf_vars", type=Path)
    cfg = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    build = cfg.build.resolve()
    with tempfile.TemporaryDirectory(prefix="nasfloe-ab-native-") as temp:
        stage = Path(temp)
        images = stage / "images"
        images.mkdir()
        for name in ("build", "host"):
            (stage / name).symlink_to(build / name, target_is_directory=True)
        (images / "bzImage").symlink_to(build / "images/bzImage")
        fs = images / "rootfs.ext4"
        shutil.copyfile(build / "images/rootfs.ext4", fs)
        debugfs = build / "host/sbin/debugfs"
        for num, observer in ((98, "stock"), (99, "ab")):
            target = f"/etc/init.d/S{num}observer"
            source = root / "tests" / f"native-smb-{observer}-observer.sh"
            for command in (f"write {source} {target}", f"set_inode_field {target} mode 0100755"):
                subprocess.run([debugfs, "-w", "-R", command, fs], check=True, timeout=20)
            stats = subprocess.check_output([debugfs, "-R", f"stat {target}", fs], text=True)
            if "Mode:  0755" not in stats:
                raise RuntimeError("test observer installation failed")
        image = Path(subprocess.check_output(
            [root / "scripts/build-native-smb-ab.sh", stage], text=True, timeout=60
        ).strip())
        expected = inspect_native_ab(image)
        parts = expected[1]
        if tuple(p[1] for p in parts) != tuple(x * 1024 * 1024 for x in (64, 80, 16, 80)):
            raise RuntimeError("unexpected A/B fixture geometry")
        cases = (
            ("A", image, "virtio", ["--observer", "--slot", "A", "--partuuid", str(parts[1][2])]),
            ("B", stage / "only-b.img", "sata", ["--observer", "--slot", "B", "--partuuid", str(parts[3][2])]),
            ("none", stage / "neither.img", "virtio", ["--no-boot", "--state-decoy", str(image)]),
        )
        for name, target, bus, options in cases:
            if name != "A":
                shutil.copyfile(image, target)
                blank_slot(target, expected, (1,) if name == "B" else (1, 3))
            subprocess.run(
                [sys.executable, root / "tests/native-smb-stock-uefi.py", target,
                 "--ovmf-code", cfg.ovmf_code, "--ovmf-vars", cfg.ovmf_vars,
                 "--bus", bus, *options], check=True, timeout=90,
            )
        if inspect_native_ab(image) != expected:
            raise RuntimeError("tests changed the source image")


if __name__ == "__main__":
    main()
