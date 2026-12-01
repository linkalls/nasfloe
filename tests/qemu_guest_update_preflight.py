#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise the offline gateway in a directly booted, isolated A/B fixture guest."""
import argparse
import gzip
import hashlib
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from qemu_ab_fixture import STATE, slot_offsets
from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import checksum
from test_guest_update_preflight import SIZE, build_verifier, manifest, public_key


def run(images, qemu, work):
    source = images / "nasfloe-x86_64-ab-fixture.img"
    kernel, rootfs = images / "bzImage", images / "rootfs.cpio.gz"
    debugfs = images.parent / "host/sbin/debugfs"
    if not all(p.is_file() and stat.S_ISREG(p.lstat().st_mode)
               for p in (source, rootfs, kernel)) or not debugfs.is_file():
        raise ValueError("need built A/B fixture, bzImage, rootfs.cpio.gz and host debugfs")
    original = checksum(source)
    disk = work / "fixture.img"
    shutil.copyfile(source, disk)
    seed_policy(disk, work, debugfs)
    check_bundle(images, qemu, work, disk, bytes(SIZE), Ed25519PrivateKey.generate())
    if checksum(source) != original:
        raise RuntimeError("source fixture checksum changed")


def seed_policy(disk, work, debugfs):
    state = work / "state.ext4"
    offset = slot_offsets(disk)[STATE]
    with disk.open("rb") as f:
        f.seek(offset)
        state.write_bytes(f.read(SIZE))
    (work / "policy").write_text("nasfloe-state-v1\nslot=A\nrelease=9\n")
    subprocess.run([debugfs, "-w", "-R", "write policy update-policy", state], cwd=work,
                   capture_output=True, check=True, timeout=15)
    recovered = subprocess.check_output([debugfs, "-R", "cat update-policy", state], timeout=15)
    if recovered != (work / "policy").read_bytes() or state.stat().st_size != SIZE:
        raise RuntimeError("failed to prepare committed state")
    with disk.open("r+b") as f:
        f.seek(offset)
        f.write(state.read_bytes())


def check_bundle(images, qemu, work, disk, payload, signer):
    kernel, rootfs = images / "bzImage", images / "rootfs.cpio.gz"
    exe = work / "guest_update_verify"
    build_verifier(exe)
    digest = hashlib.sha256(payload).hexdigest()
    entries = [
        ("candidate.img", payload, 0o100444),
        ("guest_slot_preflight.sh", (ROOT / "tools/guest_slot_preflight.sh").read_bytes(), 0o100644),
        ("guest_update_preflight.sh", (ROOT / "tools/guest_update_preflight.sh").read_bytes(), 0o100644),
        ("guest_update_verify", exe.read_bytes(), 0o100755),
        ("etc/nasfloe", b"", 0o040755),
        ("etc/nasfloe/update.pub", public_key(signer), 0o100644),
        ("etc/init.d/S99nasfloe-update-test", (ROOT / "tests/guest-update-preflight.sh").read_bytes(),
         0o100755),
    ]
    cases = ("valid", "wrong-key", "wrong-target", "incomplete", "digest")
    for case in cases:
        data = manifest(target="A" if case == "wrong-target" else "B",
                        digest="0" * 64 if case == "digest" else digest)
        key = Ed25519PrivateKey.generate() if case == "wrong-key" else signer
        entries.extend([(f"case-{case}.manifest", data, 0o100644),
                        (f"case-{case}.signature", key.sign(data), 0o100644)])
    entries.append(("TRAILER!!!", b"", 0))
    initrd = work / "test.cpio.gz"
    shutil.copyfile(rootfs, initrd)
    with initrd.open("ab") as f:
        f.write(gzip.compress(b"".join(newc_entry(name, data, mode, i)
                                       for i, (name, data, mode) in enumerate(entries, 1)), mtime=0))

    before = checksum(disk)
    result = subprocess.run([
        qemu, "-machine", "q35,accel=tcg", "-m", "256", "-smp", "2", "-nodefaults",
        "-display", "none", "-monitor", "none", "-serial", "stdio", "-nic", "none", "-no-reboot",
        "-kernel", kernel, "-initrd", initrd,
        "-append", "console=ttyS0 rdinit=/init nasfloe_boot=uefi-disk nasfloe_slot=A",
        "-device", "ich9-ahci,id=sata", "-drive", f"if=none,id=os,format=raw,file={disk}",
        "-device", "ide-hd,drive=os,bus=sata.0",
    ], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=150)
    records = re.findall(rb"^NASFLOE_UPDATE_CHECK ([a-z-]+) ([0-9a-f]{64})\r?$",
                         result.stdout, re.MULTILINE)
    if checksum(disk) != before:
        raise RuntimeError("complete fixture checksum changed")
    if result.returncode or records != [(case.encode(), before.hex().encode()) for case in cases]:
        raise RuntimeError(f"guest checks incomplete: {records!r}")
    for case in cases:
        print(f"PASS {case} whole_disk_sha256={before.hex()}")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.parse_args()
    qemu = shutil.which("qemu-system-x86_64")
    if not qemu:
        cli.error("need qemu-system-x86_64")
    with tempfile.TemporaryDirectory(prefix=".guest-update-", dir=ROOT) as tmp:
        run(IMAGE_DIR, qemu, Path(tmp))


if __name__ == "__main__":
    main()
