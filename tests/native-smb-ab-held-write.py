#!/usr/bin/env python3
"""Verify one bounded guest write on a disposable copy of the packaged UEFI A/B image."""
import argparse
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile

from fixture_gpt import inspect_native_ab

HERE = Path(__file__).resolve().parent
MARKER_OFFSET = 4096
MARKER = b"\xa5" * 512


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("ovmf_code", type=Path)
    parser.add_argument("ovmf_vars", type=Path)
    parser.add_argument("--cc", default="cc")
    parser.add_argument("--bus", choices=("virtio", "sata"), default="virtio")
    cfg = parser.parse_args()
    build = cfg.build.resolve()
    image = build / "images/nasfloe-native-smb-x86_64-uefi-ab.img"
    ops = runpy.run_path(str(HERE / "native-smb-stock-uefi.py"))
    boot, digest = ops["boot"], ops["digest"]
    if not image.is_file() or image.is_symlink():
        raise SystemExit("expected a regular local packaged image")
    original = digest(image)
    structure = inspect_native_ab(image)
    disk_id, parts = structure
    a_start, a_size, a_guid, _ = parts[1]
    b_start, b_size, _, _ = parts[3]
    if a_size != b_size or b_size != 80 * 1024**2:
        raise RuntimeError("unexpected slot geometry")
    settings = (cfg.ovmf_code.resolve(), cfg.ovmf_vars.resolve(), 256, cfg.bus)
    qemu = os.environ.get("QEMU", "qemu-system-x86_64")
    # Run stock first: no writer, no observer, normal locked login and no disk writes.
    boot(qemu, image, *settings, False, state_check="mounted-stock")
    with tempfile.TemporaryDirectory(prefix="nasfloe-held-uefi-") as temp:
        stage = Path(temp)
        binary, fs, trial = (stage / n for n in ("probe", "a.ext4", "test.img"))
        subprocess.run([cfg.cc, "-static", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        HERE / "native-smb-exclusive-claim.c", "-o", binary], check=True, timeout=30)
        shutil.copyfile(image, trial)
        with trial.open("rb") as stream:
            stream.seek(a_start)
            data = stream.read(a_size)
            stream.seek(b_start + MARKER_OFFSET)
            old = stream.read(len(MARKER))
        if len(data) != a_size or len(old) != len(MARKER) or old == MARKER:
            raise RuntimeError("invalid original test extent")
        fs.write_bytes(data)
        del data
        debugfs = build / "host/sbin/debugfs"
        for source, target in (
            (binary, "/opt/nasfloe-held-write"),
            (HERE / "native-smb-state-observer.sh", "/etc/init.d/S97stateobserver"),
            (HERE / "native-smb-stock-observer.sh", "/etc/init.d/S98stockobserver"),
            (HERE / "native-smb-ab-observer.sh", "/etc/init.d/S99observer"),
            (HERE / "native-smb-ab-held-write.sh", "/etc/init.d/S99uefiheldwrite"),
        ):
            for command in (f"write {source} {target}", f"set_inode_field {target} mode 0100755"):
                subprocess.run([debugfs, "-w", "-R", command, fs], check=True, timeout=20)
            stats = subprocess.check_output([debugfs, "-R", f"stat {target}", fs], text=True, timeout=20)
            if "Mode:  0755" not in stats:
                raise RuntimeError(f"could not inject test observer: {target}")
        subprocess.run([debugfs.with_name("e2fsck"), "-fn", fs], check=True, timeout=20)
        data = fs.read_bytes()
        if len(data) != a_size:
            raise RuntimeError("instrumented A extent changed size")
        with trial.open("r+b") as out:
            out.seek(a_start)
            if out.write(data) != a_size:
                raise RuntimeError("short private fixture write")
        del data
        new_id, observed = inspect_native_ab(trial)
        if new_id != disk_id or observed[1][:3] != parts[1][:3] or observed[0] != parts[0] or observed[2:] != parts[2:]:
            raise RuntimeError("fixture installation modified another partition")
        boot(qemu, trial, *settings, True, state_check="mounted", slot="A",
             partuuid=str(a_guid), fixture_change=(b_start + MARKER_OFFSET, MARKER))
    if digest(image) != original:
        raise RuntimeError("packaged source image changed")
    print("PACKAGED_NATIVE_HELD_WRITE_AND_STOCK_OK")


if __name__ == "__main__":
    main()
