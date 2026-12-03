#!/usr/bin/env python3
"""Reject active swap in the inactive native slot; every write is to a VM fixture."""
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
    parser.add_argument("--unrelated", action="store_true",
                        help="test a separate disposable disk used for swap")
    cfg = parser.parse_args()
    build = cfg.build.resolve()
    image = build / "images/nasfloe-native-smb-x86_64-uefi-ab.img"
    if not image.is_file() or image.is_symlink():
        raise SystemExit("expected a regular packaged image")
    debugfs = build / "host/sbin/debugfs"
    mkswap = shutil.which("mkswap")
    if not mkswap:
        raise SystemExit("mkswap is required for the private regular-file fixture")
    qemu = os.environ.get("QEMU", "qemu-system-x86_64")
    runner = runpy.run_path(str(HERE / "native-smb-stock-uefi.py"))
    original = runner["digest"](image)
    disk_id, parts = inspect_native_ab(image)
    a_start, a_size, a_uuid, _ = parts[1]
    b_start, b_size, _, _ = parts[3]
    with tempfile.TemporaryDirectory(prefix="nasfloe-native-swap-") as tmp:
        stage = Path(tmp)
        disk, a, swap, verify = (stage / n for n in ("disk.img", "a.ext4", "swap.img", "verify"))
        shutil.copyfile(image, disk)
        fs = HERE.parent / "buildroot-external/board/native-smb"
        subprocess.run([build / "host/bin/x86_64-linux-gcc", "-std=c11", "-Os",
                        "-Wall", "-Wextra", "-Werror", fs / "update-verify.c",
                        "-o", verify, "-lhogweed", "-lnettle"], check=True, timeout=30)
        with disk.open("rb") as source:
            source.seek(a_start)
            a.write_bytes(source.read(a_size))
        with swap.open("xb") as out:
            out.truncate(b_size)
        swap.chmod(0o600)
        # mkswap gets only the regular file created above, never a device.
        subprocess.run([mkswap, "-L", "nasfloe-swap", swap], check=True, timeout=20)
        marker = stage / "expect-unrelated"
        marker.write_text("unrelated\n")
        optional = [(marker, "/etc/nasfloe-test-unrelated-swap", False)] if cfg.unrelated else []
        for source, dest, replacement in (*optional,
            (verify, "/usr/bin/nasfloe-update-verify", True),
            (fs / "update-status", "/usr/bin/nasfloe-update-status", True),
            (HERE / "native-smb-state-observer.sh", "/etc/init.d/S97stateobserver", False),
            (HERE / "native-smb-stock-observer.sh", "/etc/init.d/S98stockobserver", False),
            (HERE / "native-smb-ab-observer.sh", "/etc/init.d/S99observer", False),
            (HERE / "native-smb-ab-swap.sh", "/etc/init.d/S99swapobserver", False),
        ):
            commands = [f"write {source} {dest}", f"set_inode_field {dest} mode 0100755"]
            if replacement:
                commands.insert(0, f"rm {dest}")
            if source == marker:
                commands.remove(f"set_inode_field {dest} mode 0100755")
            for command in commands:
                subprocess.run([debugfs, "-w", "-R", command, a], check=True, timeout=20)
            stats = subprocess.check_output([debugfs, "-R", f"stat {dest}", a], timeout=20)
            exact = subprocess.check_output([debugfs, "-R", f"cat {dest}", a], timeout=20)
            if (source != marker and b"Mode:  0755" not in stats) or exact != source.read_bytes():
                raise RuntimeError(f"fixture readback mismatch: {dest}")
        subprocess.run([debugfs.with_name("e2fsck"), "-fn", a], check=True, timeout=20)
        expected = list(parts)
        extents = [(1, a_start, a_size, a)]
        if not cfg.unrelated:
            extents.append((3, b_start, b_size, swap))
        with disk.open("r+b") as writer:
            for index, start, length, file in extents:
                data = file.read_bytes()
                if len(data) != length:
                    raise RuntimeError("invalid private extent size")
                writer.seek(start)
                if writer.write(data) != length:
                    raise RuntimeError("short write to private fixture")
                expected[index] = (*parts[index][:3], hashlib.sha256(data).digest())
        if inspect_native_ab(disk) != (disk_id, tuple(expected)):
            raise RuntimeError("fixture changed an unexpected partition")
        runner["boot"](qemu, disk, cfg.ovmf_code.resolve(), cfg.ovmf_vars.resolve(),
                       256, cfg.bus, True, state_check="mounted", slot="A", partuuid=str(a_uuid),
                       state_decoy=swap if cfg.unrelated else None,
                       fixture_log=(b"NASFLOE_NATIVE_UNRELATED_SWAP_CLEAR" if cfg.unrelated
                                    else b"NASFLOE_NATIVE_INACTIVE_SWAP_WITHHELD"))
    if runner["digest"](image) != original:
        raise RuntimeError("original packaged image changed")


if __name__ == "__main__":
    main()
