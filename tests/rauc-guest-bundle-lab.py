#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Verify file bundles with Buildroot RAUC inside a diskless QEMU guest."""
import argparse
import gzip
import hashlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from qemu_raid1 import newc_entry

INIT = r"""#!/bin/sh
set -eu
export PATH=/fixture/bin:/bin:/sbin:/usr/bin:/usr/sbin LC_ALL=C
trap 'poweroff -f' EXIT
mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
cd /fixture
run() { LD_LIBRARY_PATH=/fixture/lib /fixture/bin/rauc "$@"; }
run --version
run --keyring trusted.pem extract good.raucb good
sha256sum -c payload.sha256
echo NASFLOE_RAUC_GUEST_TRUSTED
reject() {
    if run --keyring "$1" extract "$2" "$3" > "$3.log" 2>&1; then
        cat "$3.log"
        exit 1
    fi
    cat "$3.log"
    grep -iq "$4" "$3.log"
    [ ! -e "$3/payload.img" ]
}
reject unrelated.pem good.raucb wrong 'signature verification failed'
echo NASFLOE_RAUC_GUEST_UNTRUSTED
reject trusted.pem tampered.raucb damaged 'bundle payload is corrupted'
echo NASFLOE_RAUC_GUEST_DAMAGED
awk '/^MemTotal:|^MemAvailable:/ { print }' /proc/meminfo
"""


def checked_file(root, path):
    real = path.resolve(strict=True)
    if not real.is_relative_to(root) or not real.is_file():
        raise ValueError(f"not a regular target file: {path}")
    return real


def target_items(root, readelf):
    """Include only dependency closure from the supplied Buildroot target."""
    root = root.resolve(strict=True)
    paths = [(f"bin/{x}", checked_file(root, root / "usr/bin" / x))
             for x in ("rauc", "unsquashfs")]
    seen = set()
    for name, path in paths:
        if name in seen:
            raise ValueError(f"duplicate fixture path {name}")
        seen.add(name)
        yield "fixture/" + name, path.read_bytes(), 0o100755 if name.startswith("bin/") else 0o100644
        result = subprocess.check_output([readelf, "-d", path], text=True, timeout=20)
        for dependency in re.findall(r"\(NEEDED\).*\[([A-Za-z0-9._+-]+)\]", result):
            dst = "lib/" + dependency
            if any(n == dst for n, _ in paths):
                continue
            found = {checked_file(root, root / d / dependency)
                     for d in ("lib", "usr/lib", "lib64", "usr/lib64")
                     if (root / d / dependency).exists()}
            if len(found) != 1:
                raise ValueError(f"dependency {dependency} not uniquely available in target")
            paths.append((dst, found.pop()))


def prepare(work, rauc, openssl):
    for label in ("trusted", "unrelated"):
        subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-subj", f"/CN=Nasfloe guest lab {label}", "-keyout", f"{label}.key",
                        "-out", f"{label}.pem"], cwd=work, check=True, capture_output=True, timeout=60)
    (work / "contents").mkdir()
    data = hashlib.shake_256(b"Nasfloe diskless RAUC guest fixture").digest(128 * 1024)
    (work / "contents/payload.img").write_bytes(data)
    (work / "contents/manifest.raucm").write_text(
        "[update]\ncompatible=nasfloe-rauc-guest-fixture\nversion=1\n[bundle]\nformat=verity\n"
        "[image.rootfs]\nfilename=payload.img\n", encoding="ascii")
    subprocess.run([rauc, "bundle", "--cert", "trusted.pem", "--key", "trusted.key",
                    "contents", "good.raucb"], check=True, cwd=work, timeout=60)
    good = (work / "good.raucb").read_bytes()
    if good[:4] != b"hsqs" or len(good) <= 8192:
        raise ValueError("expected a SquashFS verity bundle")
    corrupt = bytearray(good)
    corrupt[4096] ^= 1
    return {"trusted.pem": (work / "trusted.pem").read_bytes(),
            "unrelated.pem": (work / "unrelated.pem").read_bytes(),
            "good.raucb": good, "tampered.raucb": bytes(corrupt),
            "payload.sha256": f"{hashlib.sha256(data).hexdigest()}  good/payload.img\n".encode()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("kernel", "rootfs", "target"):
        p.add_argument("--" + key, required=True, type=Path)
    p.add_argument("--host-rauc", default="rauc")
    p.add_argument("--openssl", default="openssl")
    p.add_argument("--readelf", default="readelf")
    p.add_argument("--qemu", default="qemu-system-x86_64")
    p.add_argument("--bios", type=Path)
    args = p.parse_args()
    tools = [shutil.which(x) for x in (args.host_rauc, args.openssl, args.readelf, args.qemu)]
    if not all(tools):
        p.error("missing host tool")
    rauc, openssl, readelf, qemu = (str(Path(x).resolve()) for x in tools)
    for v in (args.kernel, args.rootfs, args.bios):
        if v is not None and not v.is_file():
            p.error(f"missing file: {v}")
    with tempfile.TemporaryDirectory(prefix="nasfloe-rauc-guest-") as tmp:
        work = Path(tmp)
        fixture = prepare(work, rauc, openssl)
        entries = [("fixture", b"", 0o040755), ("fixture/bin", b"", 0o040755),
                   ("fixture/lib", b"", 0o040755), ("rauc-guest-init", INIT.encode(), 0o100755)]
        entries += [("fixture/" + name, data, 0o100444) for name, data in fixture.items()]
        runtime = list(target_items(args.target, readelf))
        entries += runtime
        entries.append(("TRAILER!!!", b"", 0))
        initrd = work / "test.cpio.gz"
        shutil.copyfile(args.rootfs, initrd)
        with initrd.open("ab") as out:
            out.write(gzip.compress(b"".join(newc_entry(*e, i) for i, e in enumerate(entries, 1)), mtime=0))
        cmd = [qemu, "-machine", "q35,accel=tcg", "-m", "256", "-smp", "2", "-nodefaults",
               "-display", "none", "-monitor", "none", "-serial", "stdio", "-nic", "none",
               "-no-reboot", "-kernel", str(args.kernel), "-initrd", str(initrd),
               "-append", "console=ttyS0 rdinit=/rauc-guest-init"]
        if args.bios:
            cmd += ["-bios", str(args.bios)]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                errors="replace", encoding="utf-8", timeout=120)
        log = result.stdout
        tags = re.findall(r"^NASFLOE_RAUC_GUEST_([A-Z]+)$", log, re.MULTILINE)
        if (result.returncode or tags != ["TRUSTED", "UNTRUSTED", "DAMAGED"]
                or not re.search(r"^rauc 1\.13(?:\s|$)", log, re.MULTILINE)):
            raise RuntimeError(log)
        print("Verified trusted bytes, unrelated trust rejection, and damaged payload rejection")
        print(f"Buildroot tool and library bytes: {sum(len(data) for _, data, _ in runtime)}")
        print(f"Compressed fixture addition: {initrd.stat().st_size - args.rootfs.stat().st_size} bytes")
        print("\n".join(re.findall(r"^(?:rauc 1\.13[^\n]*|Mem(?:Total|Available):[^\n]+)$", log, re.MULTILINE)))


if __name__ == "__main__":
    main()
