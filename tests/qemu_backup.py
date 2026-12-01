#!/usr/bin/env python3
"""Recover a RAID1 fixture's files on a new disk with both RAID members absent."""
import argparse
import gzip
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from qemu_raid1 import FIXTURE_BYTES, IMAGE_DIR, ROOT, newc_entry


def digest(path: Path) -> bytes:
    with path.open("rb") as disk:
        return hashlib.file_digest(disk, "sha256").digest()


def run(qemu: str, ram: int, initrd: Path, mode: str,
        fixtures: dict[str, tuple[Path, bool]]) -> tuple[str, str]:
    command = [
        qemu, "-machine", "q35,accel=tcg", "-m", str(ram), "-smp", "2",
        "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
        "-nic", "none", "-no-reboot", "-kernel", str(IMAGE_DIR / "bzImage"),
        "-initrd", str(initrd), "-append",
        f"console=ttyS0 rdinit=/nasfloe-test/init nasfloe_backup_fixture={mode}",
    ]
    for role, (path, ro) in fixtures.items():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != FIXTURE_BYTES:
            raise RuntimeError("invalid disposable disk file")
        options = f"if=none,id={role},file={path},format=raw"
        options += ",readonly=on" if ro else ",cache=directsync"
        command += ["-drive", options, "-device",
                    f"virtio-blk-pci,drive={role},serial=nfbackup-{role}"]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=180)
    log = result.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
    report = IMAGE_DIR.parent / "test-logs" / f"backup-{ram}MiB-{mode}.log"
    report.parent.mkdir(exist_ok=True)
    report.write_text(log)
    found = re.findall(rf"^NASFLOE_BACKUP_OK {mode} ([a-f0-9]{{64}}) ([a-f0-9]{{64}})$", log, re.MULTILINE)
    if (result.returncode or len(found) != 1 or "NASFLOE_BACKUP_FAILED" in log
            or (mode == "restore" and log.splitlines().count("NASFLOE_CORRUPT_BACKUP_REJECTED") != 1)):
        raise RuntimeError(f"backup test {mode} did not pass: {report}")
    return found[0]


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ram", type=int, choices=(64, 128, 256, 512), default=128)
    args = cli.parse_args()
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    rootfs = IMAGE_DIR / "rootfs.cpio.gz"
    if not qemu or not rootfs.is_file() or not (IMAGE_DIR / "bzImage").is_file():
        cli.error("need QEMU and built bzImage/rootfs.cpio.gz")
    overlay = b"".join((
        newc_entry("nasfloe-test", b"", 0o40755, 1),
        newc_entry("nasfloe-test/init", (ROOT / "tests/guest-backup.sh").read_bytes(), 0o100755, 2),
        newc_entry("TRAILER!!!", b"", 0, 3),
    ))
    with tempfile.TemporaryDirectory(prefix="nasfloe-backup-", dir="/tmp") as scratch:
        tmp = Path(scratch)
        initrd = tmp / "test-initramfs.gz"
        with initrd.open("xb") as f, rootfs.open("rb") as source:
            shutil.copyfileobj(source, f)
            f.write(gzip.compress(overlay, mtime=0))
        disks = {role: tmp / f"{role}.img" for role in ("source-a", "source-b", "backup", "restore")}
        for file in disks.values():
            with file.open("xb") as f:
                f.truncate(FIXTURE_BYTES)
        expected = run(qemu, args.ram, initrd, "create",
                       {k: (disks[k], False) for k in ("source-a", "source-b", "backup")})
        archive_disk_hash = digest(disks["backup"])
        actual = run(qemu, args.ram, initrd, "restore",
                     {"backup": (disks["backup"], True), "restore": (disks["restore"], False)})
        if actual != expected or digest(disks["backup"]) != archive_disk_hash:
            raise RuntimeError("restored payload or metadata differs, or backup disk was modified")
        print(f"BACKUP RESTORE PASS ram={args.ram}MiB payload_sha256={actual[0]} metadata_sha256={actual[1]}")


if __name__ == "__main__":
    main()
