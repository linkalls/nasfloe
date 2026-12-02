#!/usr/bin/env python3
"""Exercise native ext4 slot fallback through normal QEMU/OVMF disk boot."""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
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
        for num, observer in ((97, "state"), (98, "stock"), (99, "ab")):
            target = ("/etc/init.d/S97stateobserver" if num == 97 else f"/etc/init.d/S{num}observer")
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
            ("A", image, "virtio", ["--observer", "--state-check", "mounted", "--slot", "A", "--partuuid", str(parts[1][2])]),
            ("B", stage / "only-b.img", "sata", ["--observer", "--state-check", "mounted", "--slot", "B", "--partuuid", str(parts[3][2])]),
            ("bad_slot", stage / "bad-slot.img", "sata", ["--observer", "--state-check", "slot-mismatch"]),
            ("none", stage / "neither.img", "virtio", ["--no-boot", "--state-decoy", str(image)]),
        )
        with image.open("rb") as source:
            source.seek(parts[2][0] + 1024 + 0x68)
            state_uuid = str(uuid.UUID(bytes=source.read(16)))
        for name, target, bus, options in cases:
            if name != "A":
                shutil.copyfile(image, target)
                if name == "bad_slot":
                    mcopy = build / "host/bin/mcopy"
                    env = {**os.environ, "MTOOLS_SKIP_CHECK": "1"}
                    esp = f"{target}@@{parts[0][0]}"
                    config = stage / "grub.cfg"
                    subprocess.run([mcopy, "-i", esp, "::EFI/BOOT/grub.cfg", config], env=env, check=True, timeout=20)
                    old = config.read_text()
                    key = "nasfloe_slot=A "
                    if old.count(key) != 1:
                        raise RuntimeError("expected exactly one A loader entry")
                    config.write_text(old.replace(key, "nasfloe_slot=B "))
                    subprocess.run([mcopy, "-o", "-i", esp, config, "::EFI/BOOT/grub.cfg"], env=env, check=True, timeout=20)
                    disk_id, actual = inspect_native_ab(target)
                    if disk_id != expected[0] or actual[1:] != parts[1:] or actual[0][:3] != parts[0][:3]:
                        raise RuntimeError("bad slot case changed non-ESP data")
                else:
                    blank_slot(target, expected, (1,) if name == "B" else (1, 3))
            check = subprocess.run(
                [sys.executable, root / "tests/native-smb-stock-uefi.py", target,
                 "--ovmf-code", cfg.ovmf_code, "--ovmf-vars", cfg.ovmf_vars,
                 "--bus", bus, *options], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=90,
            )
            print(check.stdout, end="", flush=True)
            check.check_returncode()
            if name in ("A", "B"):
                observed = re.findall(r"^NASFLOE_NATIVE_STATE_UUID=([0-9a-f-]{36})$", check.stdout, re.M)
                if observed != [state_uuid]:
                    raise RuntimeError("A/B did not mount the same state filesystem")
        if inspect_native_ab(image) != expected:
            raise RuntimeError("tests changed the source image")


if __name__ == "__main__":
    main()
