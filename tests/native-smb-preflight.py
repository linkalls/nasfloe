#!/usr/bin/env python3
"""Run the installed preflight against real and rejected mounts in a disk-only fixture."""
import argparse
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from qemu_raid1 import ROOT, newc_entry


def sha256(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", type=Path, help="directory containing bzImage and rootfs.cpio.gz")
    args = parser.parse_args()
    kernel, base = (args.images / name for name in ("bzImage", "rootfs.cpio.gz"))
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    mkfs = shutil.which("mkfs.ext4")
    if not (qemu and mkfs and kernel.is_file() and base.is_file()):
        parser.error("need kernel, initramfs, mkfs.ext4 and QEMU")
    hook = (ROOT / "tests/native-smb-preflight.sh").read_bytes()
    with tempfile.TemporaryDirectory(prefix="native-smb-preflight-") as tmp:
        initrd = Path(tmp) / "initrd.gz"
        with base.open("rb") as src, initrd.open("xb") as out:
            shutil.copyfileobj(src, out)
            overlay = newc_entry("native-smb-test", hook, 0o100755, 1) + newc_entry("TRAILER!!!", b"", 0, 2)
            out.write(gzip.compress(overlay, mtime=0))
        command = [qemu, "-machine", "q35,accel=tcg", "-m", "512", "-nodefaults",
                   "-display", "none", "-serial", "stdio", "-monitor", "none", "-nic", "none",
                   "-no-reboot", "-kernel", str(kernel), "-initrd", str(initrd),
                   "-append", "console=ttyS0 rdinit=/native-smb-test panic=1"]
        seed = Path(tmp) / "seed"
        spare = seed / "unexpected-xattr"
        spare.mkdir(parents=True)
        os.setxattr(spare, "user.fixture", b"reject")
        disks = {}
        for label, serial in [("NASFSMBTEST", "nasfloe-smb-data"), ("NASFLOE_STATE", "nasfloe-state-test")]:
            path = Path(tmp) / label
            with path.open("xb") as disk:
                disk.truncate(32 << 20)
            subprocess.run([mkfs, "-qF", "-L", label, "-d", str(seed), str(path)], check=True)
            disks[path] = sha256(path)
            command.extend(["-drive", f"file={path},if=none,id={label},format=raw,snapshot=on",
                            "-device", f"virtio-blk-pci,drive={label},serial={serial}"])
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=90)
        log = result.stdout.decode(errors="replace").splitlines()
        if result.returncode or log.count("NATIVE_SMB_PREFLIGHT_OK") != 1:
            raise SystemExit("\n".join(log[-50:]))
        if any(sha256(disk) != digest for disk, digest in disks.items()):
            raise SystemExit("backing file changed")
        print("\n".join(line for line in log if line.startswith(("DENIED ", "native-smb preflight: /data verified", "NATIVE_SMB_PREFLIGHT_OK"))))


if __name__ == "__main__":
    main()
