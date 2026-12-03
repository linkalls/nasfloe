#!/usr/bin/env python3
"""Verify one bounded guest write on a disposable copy of the packaged UEFI A/B image."""
import argparse
import hashlib
import os
from pathlib import Path
import runpy
import secrets
import shutil
import subprocess
import tempfile
from uuid import UUID

from fixture_gpt import inspect_native_ab

HERE = Path(__file__).resolve().parent
MARKER_OFFSET = 4096
MARKER = b"\xa5" * 512
RETRY_RELEASE = "nasfloe-native-signed-guest-2"


def install_observer(debugfs, target, source, destination):
    for command in (f"write {source} {destination}",
                    f"set_inode_field {destination} mode 0100755"):
        subprocess.run([debugfs, "-w", "-R", command, target], check=True, timeout=20)
    contents = subprocess.check_output([debugfs, "-R", f"cat {destination}", target],
                                       timeout=20)
    stats = subprocess.check_output([debugfs, "-R", f"stat {destination}", target],
                                    timeout=20)
    if contents != source.read_bytes() or b"Mode:  0755" not in stats:
        raise RuntimeError(f"candidate observer readback failed: {destination}")


def make_signed_media(stage, candidate, build, debugfs, *, trial=False, ack=None, schema_probe=None):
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
    release_marker.write_text(RETRY_RELEASE + "\n")
    (payload / "payload").write_bytes(candidate)
    target = payload / "payload"
    marker_path = "/etc/nasfloe-native-test-release" if trial else "/etc/nasfloe-signed-guest-marker"
    subprocess.run([debugfs, "-w", "-R", f"write {release_marker} {marker_path}",
                    target], check=True, timeout=20)
    if trial:
        for name, order in (("state", "97"), ("stock", "98"), ("ab", "99")):
            source = HERE / f"native-smb-{name}-observer.sh"
            destination = f"/etc/init.d/S{order}{name}observer"
            install_observer(debugfs, target, source, destination)
        install_observer(debugfs, target, HERE / "native-smb-ab-trial-watchdog.sh",
                         "/etc/init.d/S99zzretrywatchdog")
    if schema_probe is not None:
        install_observer(debugfs, target, schema_probe, "/opt/nasfloe-settings-fixture")
    if ack is not None:
        from native_smb_ab_guest import install_guest

        confirmation, state_uuid = ack
        # The same ephemeral signer is trusted by A. B must identify
        # itself as signed release 2, before its bytes are signed.
        policy_b = stage / "policy-b"
        policy_b.write_bytes(policy.read_bytes().replace(b"release=1\n", b"release=2\n"))
        path = "/etc/nasfloe-update-policy"
        subprocess.run([debugfs, "-w", "-R", f"write {policy_b} {path}", target],
                       check=True, timeout=20)
        if subprocess.check_output([debugfs, "-R", f"cat {path}", target],
                                   timeout=20) != policy_b.read_bytes():
            raise RuntimeError("retry trial B policy did not round-trip")
        install_guest(HERE.parent, stage, target, debugfs, confirmation, state_uuid)
    # The new file changes allocated metadata in the first half. Also
    # distinguish the tail without changing any ext4 allocation metadata.
    info = subprocess.check_output([debugfs, "-R", "stats", payload / "payload"],
                                   text=True, timeout=20)
    block_size = int(next(line.split(":", 1)[1] for line in info.splitlines()
                          if line.startswith("Block size:")))
    block = 78 * 1024**2 // block_size
    with (payload / "payload").open("r+b") as stream:
        for index in range(block, block + 32):
            result = subprocess.check_output(
                [debugfs, "-R", f"testb {index}", payload / "payload"],
                text=True, timeout=20)
            if result.strip() == f"Block {index} not in use":
                stream.seek(index * block_size)
                previous = stream.read(block_size)
                if len(previous) != block_size:
                    raise RuntimeError("truncated unused candidate block")
                stream.seek(index * block_size)
                stream.write(bytes(value ^ 0xff for value in previous))
                break
        else:
            raise RuntimeError("no spare block in candidate test range")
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
    parser.add_argument("--ram", type=int, choices=(128, 144, 160, 192, 256), default=256)
    parser.add_argument("--signed", action="store_true", help="test signed full-slot staging")
    parser.add_argument("--power-cut", action="store_true",
                        help="stop the VM midway through a signed staging write and reboot")
    parser.add_argument("--retry", action="store_true",
                        help="after power-cut recovery, re-verify and rewrite B from byte zero")
    parser.add_argument("--trial-after-retry", action="store_true",
                        help="boot the retried B once using a disposable test loader")
    parser.add_argument("--ack-after-retry", action="store_true",
                        help="verify a disposable durable acknowledgement after retry")
    parser.add_argument("--settings-migration", action="store_true",
                        help="exercise a separate SQLite trial settings copy")
    cfg = parser.parse_args()
    if cfg.settings_migration and not cfg.ack_after_retry:
        parser.error("--settings-migration requires --ack-after-retry")
    if cfg.ack_after_retry and not cfg.trial_after_retry:
        parser.error("--ack-after-retry requires --trial-after-retry")
    if cfg.trial_after_retry and not cfg.retry:
        parser.error("--trial-after-retry requires --retry")
    if cfg.power_cut and not cfg.signed:
        parser.error("--power-cut requires --signed")
    if cfg.retry and not cfg.power_cut:
        parser.error("--retry requires --power-cut")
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
    settings = (cfg.ovmf_code.resolve(), cfg.ovmf_vars.resolve(), cfg.ram, cfg.bus)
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
        schema_probe = None
        if cfg.settings_migration:
            # Reuse the pinned Buildroot host package's source, not its
            # host executable or libraries. No production dependency.
            amalgamation, = build.glob("build/host-sqlite-*/sqlite3.c")
            schema_probe = stage / "settings-probe"
            subprocess.run([*cc, "-std=c11", "-Os", "-static", "-DSQLITE_THREADSAFE=0",
                            "-DSQLITE_OMIT_LOAD_EXTENSION", "-I", amalgamation.parent,
                            HERE / "native-smb-settings-fixture.c", amalgamation,
                            "-o", schema_probe, "-lm"], check=True, timeout=120)
            install_observer(debugfs, fs, schema_probe, "/opt/nasfloe-settings-fixture")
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
        ack = None
        if cfg.ack_after_retry:
            # Resolve the ext4 UUID from this exact private GPT state
            # extent, rather than the PARTUUID or an external disk.
            state_start, state_size, *_ = parts[2]
            probe_state = stage / "probe-state.ext4"
            with trial.open("rb") as stream:
                stream.seek(state_start)
                state_data = stream.read(state_size)
            if len(state_data) != state_size:
                raise RuntimeError("short state extent")
            probe_state.write_bytes(state_data)
            del state_data
            state_info = subprocess.check_output([debugfs, "-R", "stats", probe_state],
                                                 text=True, timeout=20)
            uuid = str(UUID(next(line.split(":", 1)[1].strip() for line in state_info.splitlines()
                                 if line.startswith("Filesystem UUID:"))))
            ack = (RETRY_RELEASE + "--" + secrets.token_hex(16), uuid)
        change = (b_start + MARKER_OFFSET, MARKER)
        guest_notice = b"NASFLOE_NATIVE_HELD_WRITE_OK"
        if cfg.signed:
            with trial.open("rb") as stream:
                stream.seek(b_start)
                candidate = stream.read(b_size)
            if len(candidate) != b_size:
                raise RuntimeError("truncated candidate slot")
            old_candidate = candidate
            media, policy, candidate = make_signed_media(stage, candidate, build, debugfs,
                                                             trial=cfg.trial_after_retry, ack=ack, schema_probe=schema_probe)
            span = b_size // 2
            if old_candidate[:span] == candidate[:span] or old_candidate[span:] == candidate[span:]:
                raise RuntimeError("candidate must differ in both halves")
            del old_candidate
            subprocess.run([debugfs, "-w", "-R", f"write {policy} /etc/nasfloe-update-policy", fs],
                           check=True, timeout=20)
            change = (b_start, candidate)
            guest_notice = b"NASFLOE_NATIVE_SIGNED_GUEST_COPY_OK bytes=83886080"
        state_digest = parts[2][3]
        if cfg.power_cut:
            # Seed only the private test disk, then require the guest to
            # read these bytes both before interruption and after recovery.
            state_start, state_size, *_ = parts[2]
            state_fs = stage / "state.ext4"
            with trial.open("rb") as stream:
                stream.seek(state_start)
                state_bytes = stream.read(state_size)
            if len(state_bytes) != state_size:
                raise RuntimeError("truncated settings partition in test fixture")
            state_fs.write_bytes(state_bytes)
            settings_file = stage / "fixture-settings"
            settings_file.write_text("volume_label=keep-me\n")
            target = "/fixture-settings"
            subprocess.run([debugfs, "-w", "-R", f"write {settings_file} {target}",
                            state_fs], check=True, timeout=20)
            if subprocess.check_output([debugfs, "-R", f"cat {target}", state_fs],
                                       timeout=20) != settings_file.read_bytes():
                raise RuntimeError("settings sentinel was not installed")
            subprocess.run([debugfs.with_name("e2fsck"), "-fn", state_fs],
                           check=True, timeout=20)
            state_fields = subprocess.check_output([debugfs, "-R", "stats", state_fs],
                                                   text=True, timeout=20)
            state_fs_uuid = str(UUID(next(line.split(":", 1)[1].strip()
                                         for line in state_fields.splitlines()
                                         if line.startswith("Filesystem UUID:"))))
            state_bytes = state_fs.read_bytes()
            if len(state_bytes) != state_size:
                raise RuntimeError("settings fixture changed size")
            with trial.open("r+b") as out:
                out.seek(state_start)
                if out.write(state_bytes) != state_size:
                    raise RuntimeError("short settings fixture write")
            state_digest = hashlib.sha256(state_bytes).digest()
            marker = stage / "cut"
            marker.write_text("power-cut-test-only\n")
            target = "/etc/nasfloe-test-power-cut"
            subprocess.run([debugfs, "-w", "-R", f"write {marker} {target}", fs],
                           check=True, timeout=20)
            if subprocess.check_output([debugfs, "-R", f"cat {target}", fs],
                                       timeout=20) != marker.read_bytes():
                raise RuntimeError("power cut control was not installed")
            change = (b_start, candidate[:span])
            guest_notice = b"NASFLOE_NATIVE_SIGNED_GUEST_CUT_READY bytes=41943040"

        def boot_stage(disk, vars_file, checkpoint, **kwargs):
            boot(qemu, disk, settings[0], vars_file, *settings[2:],
                 True, state_check="mounted", slot="A", partuuid=str(a_guid),
                 fixture_log=checkpoint, **kwargs)

        def trial_after_retry(disk, vars_file):
            from native_smb_ab_trial import exercise_trial

            _, written = inspect_native_ab(disk)
            if written[3][3] != hashlib.sha256(candidate).digest():
                raise RuntimeError("trial input is not the exact signed guest-written B")
            if ack is not None and ack[1] != state_fs_uuid:
                raise RuntimeError("state UUID changed after signing")
            exercise_trial(HERE.parent, stage, disk, build, settings[0], vars_file,
                           state_fs_uuid, RETRY_RELEASE, once_only=True, bus=cfg.bus, memory=cfg.ram,
                           retry_ack=ack[0] if ack is not None else None,
                           settings_migration=cfg.settings_migration)

        def retry_valid(disk, vars_file):
            # Require a fresh signed staging run, not merely the
            # remaining suffix. The entire B must match the payload.
            boot_stage(disk, vars_file, b"NASFLOE_NATIVE_SIGNED_GUEST_RETRY_OK",
                       fixture_change=(b_start, candidate), fixture_media=media,
                       fixture_retry="valid",
                       after_verified=trial_after_retry if cfg.trial_after_retry else None)

        def retry_invalid(disk, vars_file):
            boot_stage(disk, vars_file, b"NASFLOE_NATIVE_SIGNED_GUEST_REFUSED",
                       fixture_media=media, fixture_retry="invalid", after_verified=retry_valid)

        def recovery(interrupted, interrupted_vars):
            # Only boot the verified interrupted disk and OVMF vars
            # retained in boot()'s private directory after its own kill.
            boot_stage(interrupted, interrupted_vars,
                       b"NASFLOE_NATIVE_SIGNED_GUEST_RECOVERY_NO_MEDIA",
                       after_verified=retry_invalid if cfg.retry else None)

        subprocess.run([debugfs.with_name("e2fsck"), "-fn", fs], check=True, timeout=20)
        data = fs.read_bytes()
        if len(data) != a_size:
            raise RuntimeError("instrumented A extent changed size")
        a_digest = hashlib.sha256(data).digest()
        with trial.open("r+b") as out:
            out.seek(a_start)
            if out.write(data) != a_size:
                raise RuntimeError("short private fixture write")
        del data
        new_id, observed = inspect_native_ab(trial)
        expected_parts = (parts[0], (*parts[1][:3], a_digest),
                          (*parts[2][:3], state_digest), parts[3])
        if new_id != disk_id or tuple(observed) != expected_parts:
            raise RuntimeError("fixture installation modified another partition")
        boot(qemu, trial, *settings, True, state_check="mounted", slot="A",
             partuuid=str(a_guid), fixture_change=change, fixture_media=media,
             fixture_log=guest_notice, after_power_cut=recovery if cfg.power_cut else None)
        if cfg.signed and not cfg.power_cut:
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
