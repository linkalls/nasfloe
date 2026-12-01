#!/usr/bin/env python3
"""Boot the exact GPT image through OVMF, without QEMU kernel/initrd injection."""
import argparse
import hashlib
import os
import selectors
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from qemu_raid1 import IMAGE_DIR


def checksum(path: Path) -> bytes:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").digest()


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ovmf-code", required=True, type=Path)
    cli.add_argument("--ovmf-vars", required=True, type=Path)
    cli.add_argument("--ram", default=256, type=int, choices=(64, 128, 256, 512))
    args = cli.parse_args()
    disk_image = IMAGE_DIR / "nasfloe-x86_64-uefi.img"
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    if not qemu or not all(p.is_file() for p in (disk_image, args.ovmf_code, args.ovmf_vars)):
        cli.error("need QEMU, built disk image, and the OVMF code/vars files")
    verify_disk_boot(qemu, args.ram, disk_image, args.ovmf_code, args.ovmf_vars)


def verify_disk_boot(qemu: str, ram: int, disk_image: Path, ovmf_code: Path,
                     ovmf_vars: Path, label: str = "uefi",
                     expected: tuple[bytes, ...] = (), forbidden: tuple[bytes, ...] = (),
                     init_marker: bytes = b"Run /init as init process", *,
                     usb: bool = False, companion: Path | None = None,
                     boot_marker: bytes = b"nasfloe_boot=uefi-disk") -> None:
    if "," in str(ovmf_code.resolve()):
        raise ValueError("OVMF code path cannot contain a comma")
    with tempfile.TemporaryDirectory(prefix="nasfloe-uefi-", dir="/tmp") as scratch:
        variables = Path(scratch) / "vars.fd"
        mock_disk = Path(scratch) / "boot.img"
        shutil.copyfile(ovmf_vars, variables)
        shutil.copyfile(disk_image, mock_disk)
        command = [
            qemu, "-machine", "q35,accel=tcg", "-m", str(ram), "-smp", "2",
            "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
            "-nic", "none", "-no-reboot",
            "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={ovmf_code.resolve()}",
            "-drive", f"if=pflash,format=raw,unit=1,file={variables}",
            "-drive", f"if=none,id=bootdisk,format=raw,file={mock_disk}",
        ]
        if usb:
            command += ["-device", "qemu-xhci,id=xhci",
                        "-device", "usb-storage,bus=xhci.0,drive=bootdisk,bootindex=1"]
        else:
            command += ["-device", "ich9-ahci,id=sata",
                        "-device", "ide-hd,drive=bootdisk,bus=sata.0,bootindex=1"]
        if companion is not None:
            other = Path(scratch) / "companion.img"
            shutil.copyfile(companion, other)
            command += ["-drive", f"if=none,id=companion,format=raw,file={other},readonly=on",
                        "-device", "virtio-blk-pci,drive=companion"]
        log = bytearray()
        passed = False
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + 55
                while time.monotonic() < deadline:
                    if not sel.select(timeout=min(1, max(0, deadline - time.monotonic()))):
                        continue
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    log.extend(chunk)
                    if len(log) > 4 * 1024 * 1024:
                        break
                    if b"Failed to boot both default and fallback entries" in log:
                        break
                    if b"nasfloe login:" in log:
                        passed = (boot_marker in log and
                                  init_marker in log and
                                  all(marker in log for marker in expected) and
                                  not any(marker in log for marker in forbidden))
                        break
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            proc.stdout.close()
        if checksum(mock_disk) != checksum(disk_image):
            raise SystemExit("UEFI boot changed the disk image")
        if companion is not None and checksum(other) != checksum(companion):
            raise SystemExit("UEFI boot changed the companion disk image")
    path = IMAGE_DIR.parent / "test-logs" / f"{label}-{ram}MiB.log"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(log)
    if not passed:
        raise SystemExit(f"UEFI disk boot not verified: {path}")
    print(f"UEFI DISK BOOT PASS ram={ram}MiB")


if __name__ == "__main__":
    main()
