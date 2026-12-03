#!/usr/bin/env python3
"""Verify one bounded guest write on a disposable copy of the packaged UEFI A/B image."""
import argparse
import hashlib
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


def make_signed_media(stage, candidate, build, debugfs):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    signer = Ed25519PrivateKey.generate()
    public_key = signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    policy = stage / "policy"
    policy.write_text(f"nasfloe-native-policy-v1\nrelease=1\npublic_key={public_key}\n")
    payload = stage / "payload-dir"
    payload.mkdir()
    # Add a read-back marker to the old B.ext4; the new candidate must differ.
    release_marker = stage / "release-marker"
    release_marker.write_text("nasfloe-native-signed-guest-2\n")
    (payload / "payload").write_bytes(candidate)
    subprocess.run([debugfs, "-w", "-R",
                    f"write {release_marker} /etc/nasfloe-signed-guest-marker",
                    payload / "payload"], check=True, timeout=20)
    subprocess.run([debugfs.with_name("e2fsck"), "-fn", payload / "payload"],
                   check=True, timeout=20)
    candidate = (payload / "payload").read_bytes()
    manifest = (f"nasfloe-update-v1\nboard=nasfloe-native-x86_64\nrelease=2\n"
                f"size={len(candidate)}\nsha256={hashlib.sha256(candidate).hexdigest()}\n").encode()
    (payload / "manifest").write_bytes(manifest)
    (payload / "signature").write_bytes(signer.sign(manifest))
    (payload / "bad-signature").write_bytes(Ed25519PrivateKey.generate().sign(manifest))
    media = stage / "payload.img"
    with media.open("xb") as out:
        out.truncate(96 * 1024**2)
    subprocess.run([build / "host/sbin/mkfs.ext4", "-F", "-q", "-d", payload, media],
                   check=True, timeout=40)
    return media, policy, candidate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("ovmf_code", type=Path)
    parser.add_argument("ovmf_vars", type=Path)
    parser.add_argument("--cc", default="cc")
    parser.add_argument("--bus", choices=("virtio", "sata"), default="virtio")
    parser.add_argument("--signed", action="store_true", help="test signed full-slot staging")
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
        cc = ([build / "host/bin/x86_64-linux-gcc"] if cfg.signed else [cfg.cc, "-static"])
        code = "native-smb-ab-signed-writer.c" if cfg.signed else "native-smb-exclusive-claim.c"
        subprocess.run([*cc, "-std=c11", "-Os", "-Wall", "-Wextra", "-Werror",
                        HERE / code, "-o", binary, *(["-lhogweed", "-lnettle"] if cfg.signed else [])],
                       check=True, timeout=30)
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
        added = [(binary, "/opt/nasfloe-signed-writer" if cfg.signed else "/opt/nasfloe-held-write")]
        for source, target in (*added,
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
        media = None
        change = (b_start + MARKER_OFFSET, MARKER)
        guest_notice = b"NASFLOE_NATIVE_HELD_WRITE_OK"
        if cfg.signed:
            with trial.open("rb") as stream:
                stream.seek(b_start)
                candidate = stream.read(b_size)
            if len(candidate) != b_size:
                raise RuntimeError("truncated candidate slot")
            media, policy, candidate = make_signed_media(stage, candidate, build, debugfs)
            subprocess.run([debugfs, "-w", "-R", f"write {policy} /etc/nasfloe-update-policy", fs],
                           check=True, timeout=20)
            change = (b_start, candidate)
            guest_notice = b"NASFLOE_NATIVE_SIGNED_GUEST_COPY_OK bytes=83886080"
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
             partuuid=str(a_guid), fixture_change=change, fixture_media=media,
             fixture_log=guest_notice)
        if cfg.signed:
            # The guest copy disappears on return from boot(). Instrument the
            # pristine host fixture separately for the signature rejection run.
            reject = stage / "reject"
            reject.write_text("reject-only\n")
            subprocess.run([debugfs, "-w", "-R", f"write {reject} /etc/nasfloe-test-reject-only", fs],
                           check=True, timeout=20)
            if subprocess.check_output([debugfs, "-R", "cat /etc/nasfloe-test-reject-only", fs],
                                       timeout=20) != reject.read_bytes():
                raise RuntimeError("rejection fixture marker not installed")
            data = fs.read_bytes()
            if len(data) != a_size:
                raise RuntimeError("rejection fixture changed size")
            with trial.open("r+b") as out:
                out.seek(a_start)
                if out.write(data) != a_size:
                    raise RuntimeError("short rejection fixture write")
            del data
            boot(qemu, trial, *settings, True, state_check="mounted", slot="A",
                 partuuid=str(a_guid), fixture_media=media,
                 fixture_log=b"NASFLOE_NATIVE_SIGNED_GUEST_REFUSED")
    if digest(image) != original:
        raise RuntimeError("packaged source image changed")
    print("PACKAGED_NATIVE_HELD_WRITE_AND_STOCK_OK")


if __name__ == "__main__":
    main()
