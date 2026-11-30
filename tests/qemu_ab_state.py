#!/usr/bin/env python3
"""Verify an independent ext4 settings partition survives slot fallback."""
import argparse
import gzip
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from qemu_ab_fixture import A, B, SECTOR, STATE, slot_offsets
from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import checksum

STATE_BYTES = 16 * 1024**2


def outside_state(path: Path, start: int) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for end in (start, path.stat().st_size):
            while f.tell() < end:
                chunk = f.read(min(1024**2, end - f.tell()))
                if not chunk:
                    raise RuntimeError("truncated virtual disk")
                digest.update(chunk)
            if end == start:
                f.seek(start + STATE_BYTES)
    return digest.digest()


def boot(qemu: str, ram: int, code: Path, template: Path, disk: Path, slot: str) -> str:
    variables = disk.parent / f"vars-{slot}.fd"
    shutil.copyfile(template, variables)
    args = [
        qemu, "-machine", "q35,accel=tcg", "-m", str(ram), "-smp", "2",
        "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
        "-nic", "none", "-no-reboot",
        "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
        "-drive", f"if=pflash,format=raw,unit=1,file={variables}",
        "-device", "ich9-ahci,id=sata",
        "-drive", f"if=none,id=bootdisk,format=raw,cache=directsync,file={disk}",
        "-device", "ide-hd,drive=bootdisk,bus=sata.0,bootindex=1",
    ]
    r = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=75)
    log = r.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
    name = IMAGE_DIR.parent / "test-logs" / f"ab-state-{ram}MiB-{slot}.log"
    name.parent.mkdir(exist_ok=True)
    name.write_text(log)
    match = re.findall(rf"^NASFLOE_STATE_OK {slot} ([0-9a-f]{{64}})$", log, re.MULTILINE)
    if (r.returncode or len(match) != 1 or "NASFLOE_STATE_FAILED" in log
            or f"nasfloe_slot={slot}" not in log):
        raise RuntimeError(f"slot {slot} state test did not pass: {name}")
    return match[0]


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ram", type=int, choices=(256, 512), default=256)
    cli.add_argument("--ovmf-code", type=Path, required=True)
    cli.add_argument("--ovmf-vars", type=Path, required=True)
    args = cli.parse_args()
    source = IMAGE_DIR / "nasfloe-x86_64-ab-fixture.img"
    mcopy = IMAGE_DIR.parent / "host/bin/mcopy"
    code = args.ovmf_code.resolve()
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    if not qemu or "," in str(code) or not all(p.is_file() for p in (
            source, mcopy, code, args.ovmf_vars, IMAGE_DIR / "rootfs.cpio.gz")):
        cli.error("need a built A/B fixture, host mcopy, QEMU and matching OVMF")
    source_sha = checksum(source)
    with tempfile.TemporaryDirectory(prefix="nasfloe-ab-state-", dir="/tmp") as tmp:
        fixture = Path(tmp) / "mutable-test.img"
        shutil.copyfile(source, fixture)
        offsets = slot_offsets(fixture)
        hook = (ROOT / "tests/guest-state.sh").read_bytes()
        archive = newc_entry("etc/init.d/S99nasfloe-state-test", hook, 0o100755, 1)
        archive += newc_entry("TRAILER!!!", b"", 0, 2)
        initrd = Path(tmp) / "rootfs.cpio.gz"
        with initrd.open("xb") as dest, (IMAGE_DIR / "rootfs.cpio.gz").open("rb") as base:
            shutil.copyfileobj(base, dest)
            dest.write(gzip.compress(archive, mtime=0))
        for slot in (A, B):
            subprocess.run([mcopy, "-o", "-i", f"{fixture}@@{offsets[slot]}",
                            initrd, "::rootfs.cpio.gz"], check=True, timeout=15)
        before = outside_state(fixture, offsets[STATE])
        first = boot(qemu, args.ram, code, args.ovmf_vars, fixture, "A")
        if outside_state(fixture, offsets[STATE]) != before:
            raise RuntimeError("settings write touched partitions outside state")
        with fixture.open("r+b") as disk:
            disk.seek(offsets[A])
            disk.write(b"\0" * SECTOR)
        before = checksum(fixture)
        second = boot(qemu, args.ram, code, args.ovmf_vars, fixture, "B")
        if first != second or checksum(fixture) != before or checksum(source) != source_sha:
            raise RuntimeError("state mismatch, read-only B rewrote disk, or source changed")
    print(f"A/B SETTINGS PERSISTENCE PASS ram={args.ram}MiB settings_sha256={second}")


if __name__ == "__main__":
    main()
