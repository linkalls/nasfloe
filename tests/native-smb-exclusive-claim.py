#!/usr/bin/env python3
"""Boot a disposable Linux VM and verify Linux block-device claim behavior."""
import argparse
import gzip
import hashlib
import lzma
import shutil
from pathlib import Path
import struct
import subprocess
import tempfile

MIB = 1024 * 1024
PARTITION_SECTORS = (2048, 34816)
MARKER_OFFSET = PARTITION_SECTORS[1] * 512 + 4096
MARKER = b"\xa5" * 512
HERE = Path(__file__).resolve().parent
INIT = b"""#!/bin/busybox sh
/bin/busybox mount -t devtmpfs devtmpfs /dev || /bin/busybox poweroff -f
/bin/busybox mount -t proc proc /proc
/bin/busybox mkdir -p /a /b
for module in /modules/*; do
  [ -f "$module" ] || continue
  /bin/busybox insmod "$module" || /bin/busybox poweroff -f
done
/bin/busybox grep "^MemAvailable:" /proc/meminfo
n=0
while { [ ! -b /dev/vda2 ] || [ ! -b /dev/vdb2 ]; } && [ "$n" -lt 15 ]; do
  /bin/busybox sleep 1
  n=$((n + 1))
done
/claim && echo NASFLOE_CLAIM_PASS
/bin/busybox poweroff -f
"""


def newc(items):
    result = bytearray()
    for inode, (name, mode, data) in enumerate(
        [*items, ("TRAILER!!!", 0, b"")], 1
    ):
        name = name.encode() + b"\0"
        fields = [inode, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name), 0]
        result += b"070701" + "".join(f"{n:08x}" for n in fields).encode() + name
        result += b"\0" * (-len(result) % 4)
        result += data
        result += b"\0" * (-len(result) % 4)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--kernel", type=Path, required=True)
    p.add_argument("--busybox", type=Path, required=True, help="static x86-64 BusyBox")
    p.add_argument("--qemu", default="qemu-system-x86_64")
    p.add_argument("--mkfs", default="mkfs.ext4")
    p.add_argument("--module", type=Path, action="append", default=[],
                   help="optional .ko or .ko.xz; repeat in dependency order")
    p.add_argument("--cc", default="cc")
    p.add_argument("--write-test", action="store_true",
                   help="allow exactly one marker write to a harness-created VM disk")
    a = p.parse_args()
    with tempfile.TemporaryDirectory(prefix="nasfloe-claim-") as d:
        d = Path(d)
        probe, cpio, disk, fs = [d / n for n in ("claim", "init.gz", "disk", "ext4")]
        subprocess.run([a.cc, "-static", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        str(HERE / "native-smb-exclusive-claim.c"), "-o", str(probe)], check=True)
        modules = []
        for i, path in enumerate(a.module):
            data = path.read_bytes()
            if path.suffix == ".xz":
                data = lzma.decompress(data)
            modules.append((f"modules/{i:04d}.ko", 0o100644, data))
        init = INIT.replace(b"/claim &&", b"/claim --write-test &&") if a.write_test else INIT
        cpio.write_bytes(gzip.compress(newc([
            ("dev", 0o40755, b""), ("proc", 0o40755, b""), ("bin", 0o40755, b""),
            ("bin/busybox", 0o100755, a.busybox.read_bytes()),
            ("modules", 0o40755, b""), *modules,
            ("init", 0o100755, init), ("claim", 0o100755, probe.read_bytes()),
        ]), mtime=0))
        with fs.open("wb") as f:
            f.truncate(16 * MIB)
        subprocess.run([a.mkfs, "-q", "-F", str(fs)], check=True)
        ext4 = fs.read_bytes()
        mbr = bytearray(512)
        with disk.open("xb") as f:
            for i, start in enumerate(PARTITION_SECTORS):
                struct.pack_into("<B3sB3sII", mbr, 446 + 16 * i, 0,
                                 b"\0" * 3, 0x83, b"\0" * 3, start, len(ext4) // 512)
                f.seek(start * 512)
                f.write(ext4)
            mbr[510:] = b"\x55\xaa"
            f.seek(0)
            f.write(mbr)
        clone = d / "clone"
        shutil.copyfile(disk, clone)
        original = disk.read_bytes()
        before = hashlib.sha256(original).hexdigest()
        mode = "off" if a.write_test else "on"
        r = subprocess.run([a.qemu, "-machine", "q35,accel=tcg", "-m", "256M", "-display", "none",
                            "-vga", "none", "-nic", "none", "-serial", "stdio", "-monitor", "none", "-no-reboot",
                            "-kernel", str(a.kernel.resolve()), "-initrd", str(cpio),
                            "-append", "console=ttyS0 rdinit=/init",
                            "-drive", f"if=virtio,format=raw,readonly={mode},file={disk}",
                            "-drive", f"if=virtio,format=raw,readonly={mode},file={clone}"],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, timeout=90)
        print(r.stdout, end="")
        if r.returncode or "NASFLOE_CLAIM_PASS" not in r.stdout:
            raise SystemExit("exclusive claim guest test did not pass")
        if clone.read_bytes() != original:
            raise SystemExit("clone disk changed")
        actual = disk.read_bytes()
        if a.write_test:
            end = MARKER_OFFSET + len(MARKER)
            if original[MARKER_OFFSET:end] == MARKER:
                raise SystemExit("initial fixture already contains marker")
            expected = original[:MARKER_OFFSET] + MARKER + original[end:]
            if ("writable_identical_clone_rejected=pass" not in r.stdout
                    or "held_writable_descriptor_readback=pass" not in r.stdout
                    or actual != expected):
                raise SystemExit("wrong virtual disk bytes after marker write")
            print(f"isolated_virtual_write=pass offset={MARKER_OFFSET} bytes={len(MARKER)}"
                  f" source_sha256={before} result_sha256={hashlib.sha256(actual).hexdigest()}")
        elif actual != original:
            raise SystemExit("read-only fixture disk changed")
        else:
            print(f"unchanged_virtual_disks={before} bytes_each={disk.stat().st_size}")


if __name__ == "__main__":
    main()
