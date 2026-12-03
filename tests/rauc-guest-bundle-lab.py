#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Verify or mount signed bundles with Buildroot RAUC inside diskless QEMU."""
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


MOUNT_INIT = r"""#!/bin/sh
set -eu
export PATH=/fixture/bin:/bin:/sbin:/usr/bin:/usr/sbin LC_ALL=C
trap 'poweroff -f' EXIT
mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
cd /fixture
mnt=/fixture/mount/bundle
run() {
    LD_LIBRARY_PATH=/fixture/lib /fixture/bin/rauc \
        --conf /fixture/mount.conf --mount /fixture/mount "$@"
}
assert_unmounted() {
    awk -v path="$mnt" '$2 == path { found=1 } END { exit found }' /proc/mounts
    [ ! -e "$mnt/payload.img" ]
}
run --version
# Reject the invalid trust chain before allowing any bundle mount.
if run --keyring unrelated.pem mount good.raucb >wrong.log 2>&1; then
    exit 1
fi
cat wrong.log
grep -iq 'signature verification failed' wrong.log
assert_unmounted
echo NASFLOE_RAUC_MOUNT_UNTRUSTED

# Require the real kernel mapping and read-only filesystem, not an extraction.
run --keyring trusted.pem mount good.raucb
awk -v path="$mnt" '$2 == path && $1 ~ /^\/dev\/dm-[0-9]+$/ &&
    $3 == "squashfs" && $4 ~ /(^|,)ro(,|$)/ { found=1 }
    END { exit !found }' /proc/mounts
(cd "$mnt" && sha256sum -c /fixture/mount.sha256)
umount "$mnt"
assert_unmounted
echo NASFLOE_RAUC_MOUNT_TRUSTED

# Corruption is rejected by the kernel verity precheck; no filesystem may stay mounted.
if run --keyring trusted.pem mount tampered.raucb >damaged.log 2>&1; then
    exit 1
fi
cat damaged.log
dmesg | grep -E 'device-mapper: verity: .*corrupted'
assert_unmounted
echo NASFLOE_RAUC_MOUNT_DAMAGED
awk '/^MemTotal:|^MemAvailable:/ { print }' /proc/meminfo
"""

MOUNT_CONFIG = b"""[system]
compatible=nasfloe-rauc-guest-fixture
bootloader=noop
bundle-formats=verity
perform-pre-check=true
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
                    "--signing-keyring", "trusted.pem", "contents", "good.raucb"],
                   check=True, cwd=work, timeout=60)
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
    p.add_argument("--verify-mount", action="store_true",
                   help="exercise kernel dm-verity and SquashFS; requires the RAUC lab kernel")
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
        init = MOUNT_INIT if args.verify_mount else INIT
        if args.verify_mount:
            fixture["mount.conf"] = MOUNT_CONFIG
            fixture["mount.sha256"] = fixture["payload.sha256"].replace(b"good/payload.img", b"payload.img")
        entries = [("fixture", b"", 0o040755), ("fixture/bin", b"", 0o040755),
                   ("fixture/lib", b"", 0o040755), ("rauc-guest-init", init.encode(), 0o100755)]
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
        mode = "MOUNT" if args.verify_mount else "GUEST"
        tags = re.findall(rf"^NASFLOE_RAUC_{mode}_([A-Z]+)$", log, re.MULTILINE)
        expected = ["UNTRUSTED", "TRUSTED", "DAMAGED"] if args.verify_mount else [
            "TRUSTED", "UNTRUSTED", "DAMAGED"
        ]
        if (result.returncode or tags != expected
                or not re.search(r"^rauc 1\.13(?:\s|$)", log, re.MULTILINE)):
            raise RuntimeError(log)
        if args.verify_mount:
            print("Verified read-only dm-verity/SquashFS bytes, unmount, and trust/corruption rejection")
        else:
            print("Verified trusted bytes, unrelated trust rejection, and damaged payload rejection")
        print(f"Buildroot tool and library bytes: {sum(len(data) for _, data, _ in runtime)}")
        print(f"Compressed fixture addition: {initrd.stat().st_size - args.rootfs.stat().st_size} bytes")
        print("\n".join(re.findall(r"^(?:rauc 1\.13[^\n]*|Mem(?:Total|Available):[^\n]+)$", log, re.MULTILINE)))


if __name__ == "__main__":
    main()
