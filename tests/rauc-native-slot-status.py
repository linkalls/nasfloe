#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Test read-only RAUC slot mapping on private QEMU GPT images, never on disks."""
import argparse
import hashlib
import os
import re
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import uuid

from fixture_gpt import inspect_native_ab
from native_smb_ab_trial import exercise_trial

HERE = Path(__file__).resolve().parent


def write_fs(debugfs, fs, source, target):
    subprocess.run([debugfs, "-w", "-R", f"write {source} {target}", fs],
                   check=True, timeout=25)
    subprocess.run([debugfs, "-w", "-R", f"set_inode_field {target} mode 0100755", fs],
                   check=True, timeout=25)
    assert_fs(debugfs, fs, source, target)


def assert_fs(debugfs, fs, source, target):
    data = subprocess.check_output([debugfs, "-R", f"cat {target}", fs], timeout=25)
    stat = subprocess.check_output([debugfs, "-R", f"stat {target}", fs], timeout=25)
    if data != source.read_bytes() or b"Mode:  0755" not in stat:
        raise RuntimeError(f"fixture file failed readback: {target}")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def toggle_loader_order(image, source, stage, parts, mcopy):
    # Change only this temporary copy's loader ordering. This is not RAUC activation.
    shutil.copyfile(source, image)
    cfg = stage / "grub.cfg"
    env = {**os.environ, "MTOOLS_SKIP_CHECK": "1"}
    args = [mcopy, "-i", f"{image}@@{parts[0][0]}"]
    subprocess.run([*args, "::EFI/BOOT/grub.cfg", cfg], env=env, check=True, timeout=20)
    lines = cfg.read_text().splitlines(keepends=True)
    for slot, index in (("A", 1), ("B", 3)):
        match = [i for i, line in enumerate(lines) if
                 f"nasfloe_slot={slot} root=PARTUUID={parts[index][2]} " in line]
        if len(match) != 1:
            raise RuntimeError(f"expected one loader entry for {slot}")
        if slot == "A":
            left = match[0]
        else:
            right = match[0]
    lines[left], lines[right] = lines[right], lines[left]
    cfg.write_text("".join(lines))
    subprocess.run([*args, "-o", cfg, "::EFI/BOOT/grub.cfg"], env=env, check=True, timeout=20)
    disk_id, actual = inspect_native_ab(image)
    if disk_id != inspect_native_ab(source)[0] or actual[0][:3] != parts[0][:3] or actual[1:] != parts[1:]:
        raise RuntimeError("loader fixture changed non-EFI extents")


def grub_status_fixture(native, stage, image, contents, parts, name, primary, **flags):
    """Install and read back a test-owned GRUB env on the fixture ESP only."""
    env_file = stage / "grubenv"
    editor = native / "host/bin/grub-editenv"
    expected = {"ORDER": "B A", "A_OK": "1", "A_TRY": "0",
                "B_OK": "1", "B_TRY": "0", **flags}
    subprocess.run([editor, env_file, "create"], check=True, timeout=20)
    subprocess.run([editor, env_file, "set", *(f"{k}={v}" for k, v in expected.items())],
                   check=True, timeout=20)
    listed = subprocess.check_output([editor, env_file, "list"], text=True, timeout=20).splitlines()
    if sorted(listed) != sorted(f"{k}={v}" for k, v in expected.items()):
        raise RuntimeError("unexpected initial GRUB variables")
    disk_id, before = inspect_native_ab(image)
    env = {**os.environ, "MTOOLS_SKIP_CHECK": "1"}
    mcopy = [native / "host/bin/mcopy", "-i", f"{image}@@{parts[0][0]}"]
    dest = "::EFI/BOOT/grubenv"
    subprocess.run([*mcopy, "-o", env_file, dest], env=env, check=True, timeout=20)
    copy = stage / "verified-grubenv"
    subprocess.run([*mcopy, "-o", dest, copy], env=env, check=True, timeout=20)
    found_id, after = inspect_native_ab(image)
    if (found_id != disk_id or after[0][:3] != before[0][:3] or
            before[1:] != after[1:] or copy.read_bytes() != env_file.read_bytes()):
        raise RuntimeError("GRUB environment write failed isolation or readback")
    (contents / "grubenv.sha256").write_text(f"{digest(copy).hex()}  grubenv\n", encoding="ascii")
    (contents / "expected-primary").write_text(f"{primary}\n", encoding="ascii")
    try:
        return make_media(native, stage, contents, name, 32 * 1024 * 1024)
    finally:
        for item in ("grubenv.sha256", "expected-primary"):
            (contents / item).unlink()


def seed_state(stage, image, layout, debugfs):
    disk_id, parts = layout
    start, length, _, _ = parts[2]
    state = stage / "state.ext4"
    marker = stage / "settings-marker"
    marker.write_text("volume_label=keep-me\n", encoding="ascii")
    with image.open("r+b") as disk:
        disk.seek(start)
        state.write_bytes(disk.read(length))
        write_fs(debugfs, state, marker, "/fixture-settings")
        subprocess.run([debugfs.with_name("e2fsck"), "-fn", state], check=True, timeout=25)
        data = state.read_bytes()
        if len(data) != length:
            raise RuntimeError("settings fixture resized the shared state slot")
        disk.seek(start)
        if disk.write(data) != length:
            raise RuntimeError("short fixture state write")
    found_id, found = inspect_native_ab(image)
    if (found_id != disk_id or found[:2] != parts[:2] or found[3] != parts[3]
            or found[2][:3] != parts[2][:3] or found[2][3] == parts[2][3]):
        raise RuntimeError("unexpected change outside shared state")
    return found


def add_late_stage_sentinel(debugfs, candidate):
    # Change one free block well beyond the cut window. The fixture's normal
    # ext4 metadata and marker write must also differ inside that window.
    stat = subprocess.check_output([debugfs, "-R", "stats", candidate], text=True, timeout=25)
    match = re.search(r"^Block size:\s+(\d+)$", stat, re.MULTILINE)
    if not match:
        raise RuntimeError("unknown ext4 block size")
    block_size = int(match[1])
    first = candidate.stat().st_size // (2 * block_size) + 1
    search = subprocess.check_output([debugfs, "-R", f"ffb 1 {first}", candidate],
                                     text=True, timeout=25)
    found = re.search(r"^Free blocks found:\s+(\d+)\s*$", search, re.MULTILINE)
    block = int(found[1]) if found else -1
    if not first <= block < candidate.stat().st_size // block_size:
        raise RuntimeError("no verified free block in second half of the inactive slot")
    usage = subprocess.check_output([debugfs, "-R", f"testb {block}", candidate],
                                    text=True, timeout=5)
    if f"Block {block} not in use" not in usage:
        raise RuntimeError("fixture sentinel block was not free")
    with candidate.open("r+b") as disk:
        disk.seek(block * block_size)
        before = disk.read(block_size)
        disk.seek(block * block_size)
        if len(before) != block_size or disk.write(bytes(byte ^ 0xA5 for byte in before)) != block_size:
            raise RuntimeError("short fixture sentinel read or write")


def prepare_stage(stage, source, start, length, contents, candidate, debugfs, rauc, openssl, mid_write_cut):
    # A test key is generated here and never added to the guest image.
    bundle = stage / "bundle"
    bundle.mkdir()
    marker = stage / "stage-marker"
    marker.write_text("nasfloe-real-rauc-test-release\n", encoding="ascii")
    with source.open("rb") as disk:
        disk.seek(start)
        payload = disk.read(length)
    if len(payload) != length:
        raise RuntimeError("truncated slot")
    candidate.write_bytes(payload)
    write_fs(debugfs, candidate, marker, "/etc/nasfloe-rauc-staged")
    if mid_write_cut:
        with candidate.open("rb") as stream:
            if stream.read(8 * 1024**2) == payload[:8 * 1024**2]:
                raise RuntimeError("fixture has no differing bytes in first 8 MiB")
        add_late_stage_sentinel(debugfs, candidate)
    subprocess.run([debugfs.with_name("e2fsck"), "-fn", candidate], check=True, timeout=25)
    (contents / "staged.sha256").write_text(digest(candidate).hex() + "\n", encoding="ascii")
    (bundle / "manifest.raucm").write_text(
        "[update]\ncompatible=nasfloe-qemu-native-status\nversion=2\n"
        "[bundle]\nformat=verity\n[image.rootfs]\nfilename=rootfs.ext4\n", encoding="ascii")
    for label in ("trusted", "unrelated"):
        subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-subj", f"/CN=Nasfloe native fixture {label}",
                        "-keyout", stage / f"{label}.key", "-out", contents / f"{label}.pem"],
                       check=True, capture_output=True, timeout=30)
    good = contents / "trusted.raucb"
    subprocess.run([rauc, "bundle", "--cert", contents / "trusted.pem", "--key", stage / "trusted.key",
                    "--signing-keyring", contents / "trusted.pem", bundle, good],
                   check=True, timeout=120)
    data = bytearray(good.read_bytes())
    if data[:4] != b"hsqs" or len(data) <= 8192:
        raise RuntimeError("expected a SquashFS verity bundle")
    data[4096] ^= 1
    (contents / "tampered.raucb").write_bytes(data)


def make_media(native, stage, contents, filename, size):
    media = stage / filename
    with media.open("xb") as stream:
        stream.truncate(size)
    subprocess.run([native / "host/sbin/mke2fs", "-q", "-t", "ext4", "-d", contents, media],
                   check=True, timeout=60)
    # RAUC verifies bundle ownership and permissions; this medium is attached read-only.
    debugfs = native / "host/sbin/debugfs"
    for name in ("trusted.raucb", "tampered.raucb"):
        if not (contents / name).exists():
            continue
        for field, value in (("uid", "0"), ("gid", "0"), ("mode", "0100444")):
            subprocess.run([debugfs, "-w", "-R", f"set_inode_field /{name} {field} {value}", media],
                           check=True, timeout=25)
        stat = subprocess.check_output([debugfs, "-R", f"stat /{name}", media], timeout=25)
        if b"Mode:  0444" not in stat or b"User:     0" not in stat:
            raise RuntimeError("bundle did not become root-owned and read-only")
    return media


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("native-build", "rauc-target", "ovmf-code", "ovmf-vars"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--readelf", default="readelf")
    p.add_argument("--host-rauc", help="also exercise actual staging in a disposable A boot; requires the lab kernel")
    p.add_argument("--mid-write-cut", action="store_true",
                   help="interrupt actual RAUC after a few MiB and retry from the existing boot slot")
    p.add_argument("--trial-after-stage", action="store_true",
                   help="exercise test-only GRUB rollback after booting the verified RAUC-written slot")
    p.add_argument("--rauc-grub-trial", action="store_true",
                   help="use host RAUC to arm the disposable GRUB rollback trial")
    p.add_argument("--rauc-grub-confirm", action="store_true",
                   help="confirm a healthy disposable GRUB trial with host RAUC")
    p.add_argument("--exclusive-busy", action="store_true",
                   help="check that actual RAUC refuses a competing exclusive B claim, then run staging")
    p.add_argument("--reverse-stage", action="store_true",
                   help="exercise signed staging to inactive A while booted in B, without activation")
    p.add_argument("--grub-status-target", type=Path,
                   help="observe RAUC's real GRUB primary without installing or selecting a boot")
    p.add_argument("--openssl", default="openssl")
    p.add_argument("--qemu", default="qemu-system-x86_64")
    args = p.parse_args()
    if (args.mid_write_cut or args.trial_after_stage or args.exclusive_busy or args.reverse_stage) and not args.host_rauc:
        p.error("--mid-write-cut, --trial-after-stage, --exclusive-busy, and --reverse-stage require --host-rauc")
    if args.rauc_grub_trial and not args.trial_after_stage:
        p.error("--rauc-grub-trial requires --trial-after-stage")
    if args.rauc_grub_confirm and not args.rauc_grub_trial:
        p.error("--rauc-grub-confirm requires --rauc-grub-trial")
    if args.reverse_stage and args.exclusive_busy:
        p.error("--reverse-stage does not support --exclusive-busy")
    if args.grub_status_target and args.host_rauc:
        p.error("--grub-status-target is read-only and cannot be combined with staging")
    native = args.native_build.resolve(strict=True)
    disk_boot = runpy.run_path(str(HERE / "native-smb-stock-uefi.py"))["boot"]
    target_files = runpy.run_path(str(HERE / "rauc-guest-bundle-lab.py"))["target_items"]
    debugfs = native / "host/sbin/debugfs"
    inputs = [native / "images/rootfs.ext4", native / "images/bzImage",
              args.ovmf_code.resolve(strict=True), args.ovmf_vars.resolve(strict=True)]
    for file in inputs:
        if not file.is_file():
            p.error(f"expected regular fixture input: {file}")
    before = [digest(file) for file in inputs]
    with tempfile.TemporaryDirectory(prefix="nasfloe-rauc-status-") as temp:
        stage = Path(temp)
        for name in ("host", "build"):
            (stage / name).symlink_to(native / name)
        images = stage / "images"
        images.mkdir()
        (images / "bzImage").symlink_to(inputs[1])
        system = images / "rootfs.ext4"
        shutil.copyfile(inputs[0], system)
        for number, name, source in (
            (97, "state", "native-smb-state-observer.sh"),
            (98, "stock", "native-smb-stock-observer.sh"),
            (99, "ab", "native-smb-ab-observer.sh"),
            (99, "rauc", "rauc-native-slot-observer.sh"),
        ):
            write_fs(debugfs, system, HERE / source, f"/etc/init.d/S{number}{name}observer")
        if args.host_rauc:
            write_fs(debugfs, system, HERE / "rauc-native-stage-test.sh", "/etc/nasfloe-rauc-stage-test.sh")
        if args.exclusive_busy:
            claim = stage / "claim"
            subprocess.run([native / "host/bin/x86_64-linux-gcc", "-std=c11", "-Os", "-Wall",
                            "-Wextra", "-Werror", HERE / "native-smb-exclusive-claim.c",
                            "-o", claim], check=True, timeout=60)
            claim.chmod(0o755)
            write_fs(debugfs, system, claim, "/usr/bin/nasfloe-rauc-claim-fixture")
        source = Path(subprocess.check_output(
            [HERE.parent / "scripts/build-native-smb-ab.sh", stage], text=True,
            timeout=80).strip())
        parts = seed_state(stage, source, inspect_native_ab(source), debugfs)

        contents = stage / "medium"
        contents.mkdir()
        with source.open("rb") as disk:
            for slot, index in (("A", 1), ("B", 3)):
                start, length, partition_id, _ = parts[index]
                disk.seek(start + 1024 + 0x68)  # ext4 superblock UUID
                metadata = {"partuuid": partition_id, "start": start // 512,
                            "size": length // 512, "fsuuid": uuid.UUID(bytes=disk.read(16))}
                for name, value in metadata.items():
                    (contents / f"{slot}.{name}").write_text(f"{value}\n", encoding="ascii")
        for name, data, mode in target_files(args.rauc_target, args.readelf):
            path = contents / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode & 0o777)
        media = make_media(native, stage, contents, "media.ext4", 32 * 1024 * 1024)
        def health_inputs(candidate):
            if not args.rauc_grub_confirm:
                return None
            marker = contents / "expected-release"
            original = marker.read_bytes()
            # The staged slot is checked byte-for-byte against the verity
            # bundle payload before this separately supplied expectation is used.
            fields = {
                "trial-root.sha256": digest(candidate).hex(),
                "trial-slot": "A" if args.reverse_stage else "B",
                "ESP.start": str(parts[0][0] // 512),
                "ESP.size": str(parts[0][1] // 512),
            }
            for name, value in fields.items():
                (contents / name).write_text(value + "\n", encoding="ascii")
            try:
                verified = make_media(native, stage, contents, "health.ext4", 32 * 1024 * 1024)
                (contents / "trial-root.sha256").write_text("0" * 64 + "\n", encoding="ascii")
                bad_digest = make_media(native, stage, contents, "wrong-digest.ext4", 32 * 1024 * 1024)
                (contents / "trial-root.sha256").write_text(fields["trial-root.sha256"] + "\n", encoding="ascii")
                (contents / "ESP.start").write_text(str(int(fields["ESP.start"]) + 1) + "\n", encoding="ascii")
                bad_esp = make_media(native, stage, contents, "wrong-esp.ext4", 32 * 1024 * 1024)
                (contents / "ESP.start").write_text(fields["ESP.start"] + "\n", encoding="ascii")
                marker.write_bytes(b"different-release\n")
                mismatch = make_media(native, stage, contents, "wrong-release.ext4", 32 * 1024 * 1024)
            finally:
                marker.write_bytes(original)
                for name in fields:
                    (contents / name).unlink()
            return verified, mismatch, bad_digest, bad_esp

        chosen_b = stage / "observed-b.img"
        toggle_loader_order(chosen_b, source, stage, parts, native / "host/bin/mcopy")
        if args.grub_status_target:
            for field, value in (("start", parts[0][0] // 512), ("size", parts[0][1] // 512)):
                (contents / f"ESP.{field}").write_text(f"{value}\n", encoding="ascii")
            editor = args.grub_status_target.resolve(strict=True)
            if not editor.is_file():
                p.error(f"expected regular target grub-editenv binary: {editor}")
            # The pinned target grub-editenv uses the native image's glibc.
            shutil.copyfile(editor, contents / "fixture/bin/grub-editenv")
            (contents / "fixture/bin/grub-editenv").chmod(0o755)
            aux = stage / "grub-b-attempted.img"
            shutil.copyfile(chosen_b, aux)
            for image, current, primary, index, flags in (
                (source, "A", "B", 1, {}),
                (chosen_b, "B", "A", 3, {"B_TRY": "1"}),
                (aux, "B", "B", 3, {}),
            ):
                medium = grub_status_fixture(native, stage, image, contents, parts,
                                             image.stem + "-grub-media.ext4", primary, **flags)
                disk_boot(args.qemu, image, inputs[2], inputs[3], 256, "virtio", True,
                          state_check="mounted", slot=current, partuuid=parts[index][2],
                          readonly_system=True,
                          fixture_media=medium,
                          fixture_log=f"RAUC_GRUB_STATUS_OK current={current} primary={primary}".encode())
            print("NASFLOE_RAUC_GRUB_READONLY_ALL_OK", flush=True)
            if [digest(file) for file in inputs] != before:
                raise RuntimeError("a build or firmware source fixture changed")
            return
        for slot, opposite, image, index, bus in (
            ("A", "B", source, 1, "virtio"),
            ("B", "A", chosen_b, 3, "sata"),
        ):
            disk_boot(args.qemu, image, inputs[2], inputs[3], 256, bus, True,
                      state_check="mounted", slot=slot, partuuid=parts[index][2],
                      fixture_media=media,
                      fixture_log=f"NASFLOE_RAUC_NATIVE_STATUS_OK current={slot} inactive={opposite}".encode())
        print(f"NASFLOE_RAUC_NATIVE_STATUS_BOTH_OK disk_bytes={source.stat().st_size}", flush=True)
        if args.reverse_stage:
            start, length, _, _ = parts[1]
            candidate = stage / "bundle/rootfs.ext4"
            prepare_stage(stage, chosen_b, start, length, contents, candidate, debugfs,
                          args.host_rauc, args.openssl, args.mid_write_cut)
            (contents / "reverse-stage").touch()
            reverse_media = make_media(native, stage, contents, "reverse-media.ext4", 128 * 1024 * 1024)
            if args.mid_write_cut:
                (contents / "interrupted-retry").touch()
                reverse_retry = make_media(native, stage, contents, "reverse-retry.ext4", 128 * 1024 * 1024)
                (contents / "interrupted-retry").unlink()
            for name in ("staged.sha256", "trusted.raucb", "tampered.raucb", "trusted.pem", "unrelated.pem"):
                (contents / name).unlink()
            (contents / "expected-release").write_text("nasfloe-real-rauc-test-release\n", encoding="ascii")
            inspect_media = make_media(native, stage, contents, "reverse-inspect.ext4", 32 * 1024 * 1024)

            health = health_inputs(candidate)

            def boot_after_reverse(disk, vars_file):
                disk_boot(args.qemu, disk, inputs[2], vars_file, 256, "virtio", True,
                          state_check="mounted", slot="B", partuuid=parts[3][2],
                          fixture_media=media,
                          fixture_log=b"NASFLOE_RAUC_NATIVE_STATUS_OK current=B inactive=A")
                print("NASFLOE_RAUC_NATIVE_REVERSE_REBOOT_B_OK", flush=True)
                staged_a = stage / "staged-boot-a.img"
                toggle_loader_order(staged_a, disk, stage, inspect_native_ab(disk)[1], native / "host/bin/mcopy")
                disk_boot(args.qemu, staged_a, inputs[2], inputs[3], 256, "sata", True,
                          state_check="mounted", slot="A", partuuid=parts[1][2],
                          fixture_media=inspect_media,
                          fixture_log=b"NASFLOE_RAUC_NATIVE_STAGED_IMAGE_BOOTED")
                print("NASFLOE_RAUC_NATIVE_SIGNED_REVERSE_STAGE_OK", flush=True)
                if args.trial_after_stage:
                    with disk.open("rb") as actual:
                        actual.seek(parts[2][0] + 1024 + 0x68)
                        state_uuid = str(uuid.UUID(bytes=actual.read(16)))
                    exercise_trial(
                        HERE.parent, stage, disk, native, inputs[2], vars_file, state_uuid,
                        bus="virtio", memory=256, fixture_media=media, qemu_binary=args.qemu,
                        host_rauc=args.host_rauc if args.rauc_grub_trial else None,
                        rauc_health=health,
                        prior_slot="B", prior_markers=(
                            b"NASFLOE_RAUC_NATIVE_STATUS_OK current=B inactive=A",
                        ),
                    )
                    print("NASFLOE_RAUC_NATIVE_STAGED_A_TRIAL_FALLBACK_OK", flush=True)

            def reverse_stage_boot(disk, vars_file, medium, **options):
                disk_boot(args.qemu, disk, inputs[2], vars_file, 256, "virtio", True,
                          state_check="mounted", slot="B", partuuid=parts[3][2],
                          fixture_change=(start, candidate.read_bytes()), fixture_media=medium,
                          **options)

            def recover_reverse(disk, vars_file):
                disk_boot(args.qemu, disk, inputs[2], vars_file, 256, "virtio", True,
                          state_check="mounted", slot="B", partuuid=parts[3][2],
                          fixture_media=media,
                          fixture_log=b"NASFLOE_RAUC_NATIVE_STATUS_OK current=B inactive=A")
                print("NASFLOE_RAUC_NATIVE_REVERSE_CUT_COLD_BOOT_B_OK", flush=True)
                reverse_stage_boot(disk, vars_file, reverse_retry,
                                   fixture_log=b"NASFLOE_RAUC_NATIVE_STAGE_OK bytes=83886080",
                                   after_verified=boot_after_reverse)
                print("NASFLOE_RAUC_NATIVE_REVERSE_CUT_TRUSTED_RETRY_OK", flush=True)

            if args.mid_write_cut:
                reverse_stage_boot(chosen_b, inputs[3], reverse_media, cut_block_write=True,
                                   fixture_log=b"NASFLOE_RAUC_NATIVE_TRUSTED_INSTALL_START",
                                   after_power_cut=recover_reverse)
            else:
                reverse_stage_boot(chosen_b, inputs[3], reverse_media,
                                   fixture_log=b"NASFLOE_RAUC_NATIVE_STAGE_OK bytes=83886080",
                                   after_verified=boot_after_reverse)
        elif args.host_rauc:
            start, length, _, _ = parts[3]
            candidate = stage / "bundle/rootfs.ext4"
            prepare_stage(stage, source, start, length, contents, candidate, debugfs,
                          args.host_rauc, args.openssl, args.mid_write_cut)
            stage_media = make_media(native, stage, contents, "stage-media.ext4", 128 * 1024 * 1024)
            if args.mid_write_cut:
                (contents / "interrupted-retry").touch()
                retry_media = make_media(native, stage, contents, "retry-media.ext4", 128 * 1024 * 1024)
                (contents / "interrupted-retry").unlink()
            if args.exclusive_busy:
                (contents / "exclusive-busy-test").touch()
                busy_media = make_media(native, stage, contents, "busy-media.ext4", 128 * 1024 * 1024)
                (contents / "exclusive-busy-test").unlink()
                disk_boot(args.qemu, source, inputs[2], inputs[3], 256, "virtio", True,
                          state_check="mounted", slot="A", partuuid=parts[1][2],
                          fixture_media=busy_media,
                          fixture_log=b"NASFLOE_RAUC_NATIVE_EXCLUSIVE_BUSY_REFUSED")
                print(f"NASFLOE_RAUC_NATIVE_BUSY_DISK_UNCHANGED bytes={source.stat().st_size}", flush=True)
            for name in ("staged.sha256", "trusted.raucb", "tampered.raucb", "trusted.pem", "unrelated.pem"):
                (contents / name).unlink()
            (contents / "expected-release").write_text("nasfloe-real-rauc-test-release\n", encoding="ascii")
            inspect_media = make_media(native, stage, contents, "inspect-media.ext4", 32 * 1024 * 1024)

            health = health_inputs(candidate)

            def boot_after_stage(disk, vars_file):
                disk_boot(args.qemu, disk, inputs[2], vars_file, 256, "virtio", True,
                          state_check="mounted", slot="A", partuuid=parts[1][2],
                          fixture_media=media,
                          fixture_log=b"NASFLOE_RAUC_NATIVE_STATUS_OK current=A inactive=B")
                print("NASFLOE_RAUC_NATIVE_STAGE_REBOOT_A_OK", flush=True)
                staged_b = stage / "staged-boot-b.img"
                toggle_loader_order(staged_b, disk, stage, inspect_native_ab(disk)[1], native / "host/bin/mcopy")
                disk_boot(args.qemu, staged_b, inputs[2], inputs[3], 256, "sata", True,
                          state_check="mounted", slot="B", partuuid=parts[3][2],
                          fixture_media=inspect_media, fixture_log=b"NASFLOE_RAUC_NATIVE_STAGED_IMAGE_BOOTED")

                if args.trial_after_stage:
                    state_start = parts[2][0]
                    with disk.open("rb") as actual:
                        actual.seek(state_start + 1024 + 0x68)  # ext4 superblock UUID
                        state_uuid = str(uuid.UUID(bytes=actual.read(16)))
                    exercise_trial(
                        HERE.parent, stage, disk, native, inputs[2], vars_file, state_uuid,
                        bus="virtio", memory=256, fixture_media=media, qemu_binary=args.qemu,
                        host_rauc=args.host_rauc if args.rauc_grub_trial else None,
                        rauc_health=health,
                        prior_markers=(
                            b"NASFLOE_RAUC_NATIVE_STATUS_OK current=A inactive=B",
                        ),
                    )
                    print("NASFLOE_RAUC_NATIVE_STAGED_B_TRIAL_FALLBACK_OK", flush=True)

            def stage_boot(disk, vars_file, medium, **kwargs):
                disk_boot(args.qemu, disk, inputs[2], vars_file, 256, "virtio", True,
                          state_check="mounted", slot="A", partuuid=parts[1][2],
                          fixture_change=(start, candidate.read_bytes()), fixture_media=medium,
                          **kwargs)

            def recover_after_cut(disk, vars_file):
                disk_boot(args.qemu, disk, inputs[2], vars_file, 256, "virtio", True,
                          state_check="mounted", slot="A", partuuid=parts[1][2],
                          fixture_media=media,
                          fixture_log=b"NASFLOE_RAUC_NATIVE_STATUS_OK current=A inactive=B")
                print("NASFLOE_RAUC_NATIVE_CUT_COLD_BOOT_A_OK", flush=True)
                stage_boot(disk, vars_file, retry_media,
                           fixture_log=b"NASFLOE_RAUC_NATIVE_STAGE_OK bytes=83886080",
                           after_verified=boot_after_stage)
                print("NASFLOE_RAUC_NATIVE_CUT_TRUSTED_RETRY_OK", flush=True)

            if args.mid_write_cut:
                stage_boot(source, inputs[3], stage_media, cut_block_write=True,
                           fixture_log=b"NASFLOE_RAUC_NATIVE_TRUSTED_INSTALL_START",
                           after_power_cut=recover_after_cut)
            else:
                stage_boot(source, inputs[3], stage_media,
                           fixture_log=b"NASFLOE_RAUC_NATIVE_STAGE_OK bytes=83886080",
                           after_verified=boot_after_stage)
    if [digest(file) for file in inputs] != before:
        raise RuntimeError("a build or firmware source fixture changed")


if __name__ == "__main__":
    main()
