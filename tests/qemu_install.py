#!/usr/bin/env python3
"""Test clean image installation on disposable QEMU disk files only."""
import argparse
import gzip
import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from fixture_gpt import expand_fixture, inspect, reject_naive_copy
from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import checksum, verify_disk_boot


def installer_boot(qemu: str, ram: int, initramfs: Path, mode: str,
                   disks: dict[str, Path], blank: bytes, media: bytes,
                   size: int, code: Path, variables: Path, *, label: str) -> None:
    cmd = [
        qemu, "-machine", "q35,accel=tcg", "-m", str(ram), "-smp", "2",
        "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
        "-nic", "none", "-no-reboot",
        "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
        "-drive", f"if=pflash,format=raw,unit=1,file={variables}",
        "-kernel", str(IMAGE_DIR / "bzImage"),
        "-initrd", str(initramfs), "-append",
        f"console=ttyS0 rdinit=/nasfloe-test/init nf_install={mode} "
        f"nf_zero={blank.hex()} nf_media={media.hex()} nf_sectors={size // 512}",
    ]
    for role, path in disks.items():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise RuntimeError("invalid disposable disk fixture")
        opts = ",readonly=on" if role == "media" else ",cache=directsync"
        geometry = ",logical_block_size=4096,physical_block_size=4096" if (
            mode == "sector-4k" and role == "target") else ""
        cmd += ["-drive", f"if=none,id={role},file={path},format=raw{opts}",
                "-device", f"virtio-blk-pci,drive={role},serial=nf-install-{role}{geometry}"]
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=150)
    markers = {"cancel": "NASFLOE_INSTALL_CANCELLED", "occupied": "NASFLOE_INSTALL_OCCUPIED_REJECTED",
               "approve": "NASFLOE_INSTALL_COPIED", "sector-4k": "NASFLOE_INSTALL_4KN_REJECTED"}
    log = r.stdout.decode("utf-8", errors="replace")
    dest = IMAGE_DIR.parent / "test-logs" / f"install-{label}{ram}MiB-{mode}.log"
    dest.parent.mkdir(exist_ok=True)
    dest.write_text(log)
    if mode == "preview":
        reads = {"source": ["existing_partition", "kernel_read_only"], "target": []}
        for role, reasons in reads.items():
            prefix = f"NASFLOE_PREVIEW_{role} "
            rows = [line.removeprefix(prefix) for line in log.splitlines() if line.startswith(prefix)]
            if len(rows) != 1:
                raise RuntimeError(f"missing installer preview for {role}: {dest}")
            row = json.loads(rows[0])
            devices = row["selection"]["devices"]
            if (row["install_allowed"] is not False or row["boot_media_verified"] is not False
                    or row["signature_scan_performed"] is not False
                    or row["observed_protection_reasons"] != reasons or len(devices) != 1
                    or devices[0]["capacity_bytes"] != size
                    or devices[0]["serial"] != f"nf-install-{'media' if role == 'source' else role}"):
                raise RuntimeError(f"unsafe or incorrect preview for {role}: {dest}")
        if (r.returncode or log.splitlines().count("NASFLOE_PREVIEW_PARTITION_REFUSED") != 1
                or "NASFLOE_INSTALL_FAILED" in log):
            raise RuntimeError(f"installer preview failed: {dest}")
        return
    found = [s for s in log.splitlines() if s.startswith("NASFLOE_INSTALL_")]
    if r.returncode or found != [markers[mode]]:
        raise RuntimeError(f"installer {mode} stage failed: {dest}")


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ram", type=int, choices=(256, 512), default=256)
    cli.add_argument("--ovmf-code", required=True, type=Path)
    cli.add_argument("--ovmf-vars", required=True, type=Path)
    cli.add_argument("--usb", action="store_true",
                     help="boot the guarded serial installer and payload from private virtual USB media")
    cli.add_argument("--larger", action="store_true",
                     help="re-author the stock ESP into a 128 MiB 512-sector image before the fixture copy")
    cli.add_argument("--native-smb-image", type=Path,
                     help="install the optional native SMB UEFI payload in the same-size USB fixture")
    args = cli.parse_args()
    if args.native_smb_image is not None and (not args.usb or args.larger):
        cli.error("--native-smb-image requires --usb without --larger")
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    rootfs = IMAGE_DIR / "rootfs.cpio.gz"
    image = IMAGE_DIR / "nasfloe-x86_64-uefi.img"
    inputs = [rootfs, image, args.ovmf_code, args.ovmf_vars]
    if not args.usb:
        inputs.append(IMAGE_DIR / "bzImage")
    if not qemu or not all(p.is_file() for p in inputs):
        cli.error("need QEMU, both development images, and the OVMF code/vars files")
    code = args.ovmf_code.resolve()
    if "," in str(code):
        cli.error("OVMF code path cannot contain a comma")
    if args.usb:
        from qemu_install_usb import check_usb
        check_usb(qemu, args.ram, image, rootfs, code, args.ovmf_vars, args.larger,
                  native=args.native_smb_image)
        return
    overlay = b"".join((
        newc_entry("nasfloe-test", b"", 0o40755, 1),
        newc_entry("nasfloe-test/init", (ROOT / "tests/guest-install.sh").read_bytes(), 0o100755, 2),
        newc_entry("TRAILER!!!", b"", 0, 3),
    ))
    with tempfile.TemporaryDirectory(prefix="nasfloe-install-", dir="/tmp") as scratch:
        tmp = Path(scratch)
        initramfs = tmp / "test-initramfs.gz"
        with initramfs.open("xb") as f, rootfs.open("rb") as source:
            shutil.copyfileobj(source, f)
            f.write(gzip.compress(overlay, mtime=0))
        media = tmp / "source.img"
        original = checksum(image)
        if args.larger:
            expanded = expand_fixture(image, tmp / "gpt", IMAGE_DIR.parent / "host/bin/genimage")
            reject_naive_copy(image, tmp, expanded.stat().st_size)
            shutil.copyfile(expanded, media)
        else:
            shutil.copyfile(image, media)
        layout = inspect(media)
        size = media.stat().st_size
        if size == 0 or size % 512:
            raise RuntimeError("invalid source disk length")
        staged = checksum(media)
        guard, pristine, occupied = (tmp / f"{name}.img"
                                     for name in ("guard", "fresh", "occupied"))
        for file, marker in ((guard, b"never change"), (pristine, b""), (occupied, b"retain data")):
            with file.open("xb") as f:
                f.truncate(size)
                f.seek(size - 4096)  # Test that a partitionless disk is not assumed blank.
                f.write(marker)
        guard_sha, empty_sha, occupied_sha = map(checksum, (guard, pristine, occupied))
        for mode, target, expected in (
                ("preview", pristine, empty_sha), ("cancel", pristine, empty_sha),
                ("occupied", occupied, occupied_sha), ("sector-4k", pristine, empty_sha),
                ("approve", pristine, staged)):
            variables = tmp / f"vars-{mode}.fd"
            shutil.copyfile(args.ovmf_vars, variables)
            installer_boot(qemu, args.ram, initramfs, mode,
                           {"media": media, "target": target, "preserve": guard},
                           empty_sha, staged, size, code, variables, label="larger-" if args.larger else "")
            if (checksum(target) != expected or checksum(media) != staged
                    or checksum(guard) != guard_sha):
                raise RuntimeError(f"unexpected disk writes in stage {mode}")
        if checksum(image) != original or inspect(pristine) != layout:
            raise RuntimeError("source image or ESP/GPT metadata changed unexpectedly")
        verify_disk_boot(qemu, args.ram, pristine, args.ovmf_code, args.ovmf_vars,
                         label="install-larger-target-uefi" if args.larger else "install-target-uefi")
        print(f"CLEAN INSTALL FIXTURE PASS ram={args.ram}MiB target_bytes={size} "
              f"image_sha256={staged.hex()}")


if __name__ == "__main__":
    main()
