#!/usr/bin/env python3
"""Exercise native ext4 slot fallback through normal QEMU/OVMF disk boot."""
import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from fixture_gpt import inspect_native_ab

EXPECTED_NATIVE_UPDATE = "native-update-test-release-2"


def sha256_ranges(path, start, length):
    """Hash the complete fixture except the selected slot extent."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        remaining = start
        while remaining:
            data = stream.read(min(remaining, 1024**2))
            if not data:
                raise RuntimeError("truncated fixture prefix")
            digest.update(data)
            remaining -= len(data)
        stream.seek(start + length)
        for data in iter(lambda: stream.read(1024**2), b""):
            digest.update(data)
    return path.stat().st_size, digest.hexdigest()


def exercise_signed_stage(root, stage, source, expected, debugfs, ovmf_code, ovmf_vars,
                          guest_uuid=None, *, verify_policy=None, confirmation=None, proof_signer=None):
    # Host test only: its only writable disk is a regular file constructed in
    # our private temp directory. Never take a target path from guest input.
    sys.path.insert(0, str(root / "tools"))
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from update_preflight import verify_contents, verify_manifest

    disk_id, parts = expected
    start, length, _, _ = parts[3]
    candidate = stage / "candidate.ext4"
    with source.open("rb") as raw:
        raw.seek(start)
        candidate.write_bytes(raw.read(length))
    marker = stage / "update-marker"
    marker.write_text(EXPECTED_NATIVE_UPDATE + "\n")
    subprocess.run([debugfs, "-w", "-R",
                    f"write {marker} /etc/nasfloe-native-test-release", candidate],
                   check=True, timeout=20)
    observed = subprocess.check_output([debugfs, "-R", "cat /etc/nasfloe-native-test-release",
                                        candidate], text=True, timeout=20)
    if observed.strip() != EXPECTED_NATIVE_UPDATE:
        raise RuntimeError("candidate marker was not installed")
    if guest_uuid is not None:
        from native_smb_ab_guest import install_guest
        install_guest(root, stage, candidate, debugfs, confirmation, guest_uuid)
    if verify_policy is not None:
        policy_path = "/etc/nasfloe-update-policy"
        policy_b = stage / "verify-policy-b"
        policy_b.write_bytes(verify_policy.replace(b"release=1\n", b"release=2\n"))
        for command in (f"rm {policy_path}", f"write {policy_b} {policy_path}"):
            subprocess.run([debugfs, "-w", "-R", command, candidate], check=True, timeout=20)
        if subprocess.check_output([debugfs, "-R", f"cat {policy_path}", candidate],
                                   timeout=20) != policy_b.read_bytes():
            raise RuntimeError("B policy failed readback")
    e2fsck = debugfs.with_name("e2fsck")
    subprocess.run([e2fsck, "-fn", candidate], check=True, timeout=20)

    clean = candidate.read_bytes()
    if len(clean) != length:
        raise RuntimeError("candidate does not fill exactly one native slot")
    board = "nasfloe-native-x86_64"
    digest = hashlib.sha256(clean).hexdigest()
    manifest = f"nasfloe-update-v1\nboard={board}\nrelease=2\nsize={length}\nsha256={digest}\n".encode()
    signer = proof_signer or Ed25519PrivateKey.generate()
    signature = signer.sign(manifest)
    key = signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    target = stage / "signed-inactive-b.img"
    shutil.copyfile(source, target)
    with target.open("rb") as raw:
        before = hashlib.file_digest(raw, "sha256").hexdigest()
    outside = sha256_ranges(target, start, length)

    def stage_candidate(data, sig, local_board, current):
        size, expected_digest = verify_manifest(manifest, sig, key, local_board, current)
        if size != length:
            raise ValueError("slot size mismatch")
        # Immutable bytes, not a path reopened after verification.
        verify_contents(io.BytesIO(data), size, expected_digest)
        with target.open("r+b") as out:
            out.seek(start)
            if out.write(data) != length:
                raise RuntimeError("short staging write")
            out.flush()
            os.fsync(out.fileno())

    tampered = bytes([clean[0] ^ 1]) + clean[1:]
    for label, args in (
        ("tampered", (tampered, signature, board, "1")),
        ("untrusted-signer", (clean, Ed25519PrivateKey.generate().sign(manifest), board, "1")),
        ("wrong-board", (clean, signature, "other-board", "1")),
        ("replay", (clean, signature, board, "2")),
    ):
        try:
            stage_candidate(*args)
        except ValueError:
            with target.open("rb") as raw:
                unchanged = hashlib.file_digest(raw, "sha256").hexdigest()
            if unchanged != before:
                raise RuntimeError(f"{label} changed the fixture")
            print(f"NASFLOE_NATIVE_UPDATE_REJECTED {label}", flush=True)
        else:
            raise RuntimeError(f"{label} was accepted")
    del tampered

    # Make the old B tail distinguishable from the candidate even when both
    # ext4 images end in zero padding. Simulate interruption after a durable
    # first-half write, before touching any boot selection or shared state.
    cutoff = length // 2
    with target.open("r+b") as out:
        out.seek(start + length - 1)
        if out.write(bytes([clean[-1] ^ 1])) != 1:
            raise RuntimeError("short old-slot sentinel write")
        out.seek(start)
        if out.write(clean[:cutoff]) != cutoff:
            raise RuntimeError("short partial staging write")
        out.flush()
        os.fsync(out.fileno())
        out.seek(start)
        partial = out.read(length)
    if (len(partial) != length or partial[:cutoff] != clean[:cutoff]
            or partial[-1] == clean[-1]
            or sha256_ranges(target, start, length) != outside):
        raise RuntimeError("partial staging fixture failed readback or isolation")
    try:
        verify_contents(io.BytesIO(partial), length, digest)
    except ValueError:
        pass
    else:
        raise RuntimeError("partial slot passed the signed payload check")
    del partial
    check = subprocess.run(
        [sys.executable, root / "tests/native-smb-stock-uefi.py", target,
         "--ovmf-code", ovmf_code, "--ovmf-vars", ovmf_vars, "--bus", "virtio",
         "--observer", "--state-check", "mounted", "--slot", "A",
         "--partuuid", str(parts[1][2])],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=90,
    )
    print(check.stdout, end="", flush=True)
    check.check_returncode()
    # The stock runner also checks the entire guest disk is unchanged.
    if sha256_ranges(target, start, length) != outside:
        raise RuntimeError("partial-stage boot changed bytes outside B")
    print(f"NASFLOE_NATIVE_PARTIAL_STAGE_RECOVERY_OK bytes={cutoff} slot=A", flush=True)

    stage_candidate(clean, signature, board, "1")
    with target.open("rb") as stream:
        stream.seek(start)
        actual = stream.read(length)
    actual_id, actual_parts = inspect_native_ab(target)
    if (actual_id != disk_id or actual_parts[:3] != parts[:3]
            or actual_parts[3] != (*parts[3][:3], bytes.fromhex(digest))
            or hashlib.sha256(actual).hexdigest() != digest):
        raise RuntimeError("staged slot failed readback")
    if sha256_ranges(target, start, length) != outside:
        raise RuntimeError("staging changed bytes outside B")
    print(f"NASFLOE_NATIVE_UPDATE_STAGE_OK bytes={length} sha256={digest}", flush=True)
    return target, manifest


def install_verify_fixtures(root, stage, fs, debugfs, confirmation):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    signer = Ed25519PrivateKey.generate()
    other = Ed25519PrivateKey.generate()
    payload = bytes(range(256)) * 512 + b"!"
    digest = hashlib.sha256(payload).hexdigest().encode()
    manifest = (b"nasfloe-update-v1\nboard=nasfloe-native-x86_64\nrelease=2\nsize=131073\n"
                b"sha256=" + digest + b"\n")
    files = {"key": signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
             "other-key": other.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
             "manifest": manifest, "signature": signer.sign(manifest), "payload": payload,
             "changed-manifest": manifest.replace(b"release=2", b"release=3"),
             "changed-payload": b"x" + payload[1:], "short-payload": payload[:-1],
             "run.sh": (root / "tests/native-smb-update-verify.sh").read_bytes()}
    files["installed-policy"] = (b"nasfloe-native-policy-v1\nrelease=1\npublic_key="
                                 + files["key"].hex().encode() + b"\n")
    for name, content in (("stale", manifest.replace(b"release=2", b"release=1")),
                          ("wrong-board", manifest.replace(b"native", b"other")),
                          ("padded", manifest.replace(b"release=2", b"release=02")),
                          ("nul-digest", manifest.replace(digest, b"\0" + digest[1:]))):
        files[name], files[name + ".sig"] = content, signer.sign(content)
    from native_smb_ab_guest import env_block, previous_confirmation

    files["committed-env"] = env_block(confirmation)
    if "--" in confirmation:
        files["previous-env"] = env_block(previous_confirmation(confirmation))
    files["next-manifest"] = files["changed-manifest"]
    files["next-signature"] = signer.sign(files["next-manifest"])
    # A valid, signed 80 MiB + 1 byte candidate exceeds the 80 MiB slot.
    # Only its manifest is inserted into the fixture; the guest creates a
    # sparse, all-zero regular payload on tmpfs.
    oversize = 80 * 1024**2 + 1
    digest = hashlib.sha256()
    chunk = bytes(1024**2)
    for _ in range(80):
        digest.update(chunk)
    digest.update(b"\0")
    content = (f"nasfloe-update-v1\nboard=nasfloe-native-x86_64\nrelease=3\n"
               f"size={oversize}\nsha256={digest.hexdigest()}\n").encode()
    files["oversize"], files["oversize.sig"] = content, signer.sign(content)
    directory = "/opt/nasfloe-verify-test"

    def write(command):
        subprocess.run([debugfs, "-w", "-R", command, fs], check=True, timeout=20)

    write(f"mkdir {directory}")
    for name, content in files.items():
        source = stage / f"verify-{name}"
        source.write_bytes(content)
        target = ("/etc/nasfloe-update-policy" if name == "installed-policy"
                  else f"{directory}/{name}")
        write(f"write {source} {target}")
        if subprocess.check_output([debugfs, "-R", f"cat {target}", fs], timeout=20) != content:
            raise RuntimeError(f"candidate test fixture did not round-trip: {name}")
    return files["installed-policy"], signer


def seed_state_record(stage, disk, expected, debugfs, record, name="update-floor"):
    if name not in ("update-floor", "update-pending", "update-pending.manifest", "update-pending.sig"):
        raise RuntimeError("unexpected fixture record name")
    # Only private fixture disks and the positively inspected state extent.
    start, length, _, _ = expected[1][2]
    state = stage / "floor-state.ext4"
    source = stage / "floor-record"
    source.write_bytes(record)
    if not disk.is_file() or disk.is_symlink() or disk.parent != stage:
        raise RuntimeError("not a private disposable fixture image")
    with disk.open("rb") as stream:
        stream.seek(start)
        data = stream.read(length)
    if len(data) != length:
        raise RuntimeError("not an intact disposable state extent")
    state.write_bytes(data)
    outside = sha256_ranges(disk, start, length)
    subprocess.run([debugfs, "-w", "-R", f"write {source} /{name}", state],
                   check=True, timeout=20)
    if subprocess.check_output([debugfs, "-R", f"cat /{name}", state],
                               timeout=20) != record:
        raise RuntimeError("fixture state record did not round-trip")
    data = state.read_bytes()
    if len(data) != length:
        raise RuntimeError("fixture record changed state image size")
    with disk.open("r+b") as stream:
        stream.seek(start)
        if stream.write(data) != length:
            raise RuntimeError("short fixture state write")
    if sha256_ranges(disk, start, length) != outside:
        raise RuntimeError("fixture record changed another disk extent")


def blank_slot(target, expected, indexes):
    _, parts = expected
    with target.open("r+b") as out:
        for i in indexes:
            start, _, _, _ = parts[i]
            # ext4's primary superblock lives within the first 4096 bytes.
            # No device paths allowed. Both inputs are temp regular files.
            out.seek(start)
            out.write(bytes(4096))
    disk_id, actual = inspect_native_ab(target)
    ids, _ = expected
    if disk_id != ids:
        raise RuntimeError("fixture changed disk ID")
    for i, (before, after) in enumerate(zip(parts, actual, strict=True)):
        if before[:3] != after[:3] or (before[3] != after[3]) != (i in indexes):
            raise RuntimeError("failure injection contaminated another partition")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("ovmf_code", type=Path)
    parser.add_argument("ovmf_vars", type=Path)
    parser.add_argument("--signed-stage", action="store_true",
                        help="also stage a signed update on a disposable host fixture")
    parser.add_argument("--trial", action="store_true",
                        help="also test native one-shot rollback after a signed B stage")
    parser.add_argument("--ready", action="store_true",
                        help="also test host-verified health and persist a test boot choice")
    parser.add_argument("--guest-ready", action="store_true",
                        help="also persist readiness from within signed B on a disposable state partition")
    parser.add_argument("--candidate-verify", action="store_true",
                        help="exercise the installed read-only candidate verifier in A and B")
    parser.add_argument("--floor-observation", action="store_true",
                        help="test observational reading of a local floor record")
    parser.add_argument("--pending-observation", action="store_true",
                        help="test read-only pending record observation")
    parser.add_argument("--booted-proof", action="store_true",
                        help="verify a signed pending image against the actual readonly booted slot")
    cfg = parser.parse_args()
    if cfg.booted_proof and not (cfg.signed_stage and cfg.candidate_verify):
        parser.error("--booted-proof requires --signed-stage and --candidate-verify")
    if cfg.floor_observation and (cfg.signed_stage or not cfg.candidate_verify):
        parser.error("--floor-observation requires --candidate-verify without --signed-stage")
    if cfg.pending_observation and (cfg.signed_stage or not cfg.candidate_verify):
        parser.error("--pending-observation requires --candidate-verify without --signed-stage")
    if cfg.guest_ready and not (cfg.ready and cfg.candidate_verify):
        parser.error("--guest-ready requires --ready and --candidate-verify")
    if cfg.ready and not cfg.trial:
        parser.error("--ready requires --trial")
    if cfg.trial and not cfg.signed_stage:
        parser.error("--trial requires --signed-stage")
    attempt = uuid.uuid4().hex if cfg.guest_ready else None
    confirmation = f"{EXPECTED_NATIVE_UPDATE}--{attempt}" if attempt else EXPECTED_NATIVE_UPDATE
    root = Path(__file__).resolve().parent.parent
    build = cfg.build.resolve()
    with tempfile.TemporaryDirectory(prefix="nasfloe-ab-native-") as temp:
        stage = Path(temp)
        images = stage / "images"
        images.mkdir()
        for name in ("build", "host"):
            (stage / name).symlink_to(build / name, target_is_directory=True)
        (images / "bzImage").symlink_to(build / "images/bzImage")
        fs = images / "rootfs.ext4"
        shutil.copyfile(build / "images/rootfs.ext4", fs)
        debugfs = build / "host/sbin/debugfs"
        for num, observer in ((97, "state"), (98, "stock"), (99, "ab")):
            target = ("/etc/init.d/S97stateobserver" if num == 97 else f"/etc/init.d/S{num}observer")
            source = root / "tests" / f"native-smb-{observer}-observer.sh"
            for command in (f"write {source} {target}", f"set_inode_field {target} mode 0100755"):
                subprocess.run([debugfs, "-w", "-R", command, fs], check=True, timeout=20)
            stats = subprocess.check_output([debugfs, "-R", f"stat {target}", fs], text=True)
            if "Mode:  0755" not in stats:
                raise RuntimeError("test observer installation failed")
        verify_policy, proof_signer = (install_verify_fixtures(root, stage, fs, debugfs, confirmation)
                                       if cfg.candidate_verify else (None, None))
        image = Path(subprocess.check_output(
            [root / "scripts/build-native-smb-ab.sh", stage], text=True, timeout=60
        ).strip())
        expected = inspect_native_ab(image)
        parts = expected[1]
        if tuple(p[1] for p in parts) != tuple(x * 1024 * 1024 for x in (64, 80, 16, 80)):
            raise RuntimeError("unexpected A/B fixture geometry")
        cases = [
            ("A", image, "virtio", ["--observer", "--state-check", "mounted", "--slot", "A", "--partuuid", str(parts[1][2])]),
            ("B", stage / "only-b.img", "sata", ["--observer", "--state-check", "mounted", "--slot", "B", "--partuuid", str(parts[3][2])]),
            ("bad_slot", stage / "bad-slot.img", "sata", ["--observer", "--state-check", "slot-mismatch"]),
            ("bad_state", stage / "bad-state.img", "sata", ["--observer", "--state-check", "mismatch"]),
            ("none", stage / "neither.img", "virtio", ["--no-boot", "--state-decoy", str(image)]),
        ]
        with image.open("rb") as source:
            source.seek(parts[2][0] + 1024 + 0x68)
            state_uuid = str(uuid.UUID(bytes=source.read(16)))
        if cfg.signed_stage:
            staged, staged_manifest = exercise_signed_stage(root, stage, image, expected, debugfs,
                                           cfg.ovmf_code, cfg.ovmf_vars,
                                           state_uuid if cfg.guest_ready else None, verify_policy=verify_policy, confirmation=confirmation,
                                           proof_signer=proof_signer if cfg.booted_proof else None)
            # First boot is stock A without any bootloader change. Then use a
            # separate copy with A's primary superblock blanked to exercise
            # the already-tested loader fallback, not an updater promotion.
            cases += [
                ("staged_a", staged, "virtio",
                 ["--observer", "--state-check", "mounted", "--slot", "A", "--partuuid", str(parts[1][2])]),
                ("staged_b", stage / "staged-fallback.img", "sata",
                 ["--observer", "--state-check", "mounted", "--slot", "B", "--partuuid", str(parts[3][2])]),
            ]
        if cfg.floor_observation:
            normal_a = cases[0][3]
            cases += [(name, stage / f"{name}.img", "virtio", normal_a)
                      for name in ("floor_a", "floor_bad", "floor_equal")]
            cases += [("floor_b", stage / "floor_b.img", "sata", cases[1][3])]
        sha, attempt = "c3" * 32, "ab" * 16
        pending_records = {}
        def pending(slot, release, digest=sha, attempt_id=attempt):
            return (f"nasfloe-native-pending-v1\nslot={slot}\nrelease={release}\n"
                    f"sha256={digest}\nattempt={attempt_id}\n").encode()
        if cfg.pending_observation:
            pending_records = {
                "pending_a": pending("B", 2),
                "pending_b": pending("B", 1),
                "pending_stale": pending("B", 1),
                "pending_wrong_running": pending("A", 2),
                "pending_bad_digest": pending("B", 2, "C" + sha[1:]),
                "pending_trailing": pending("B", 2) + b"extra\n",
                "pending_large": pending("B", 2) + b"x" * 224,
            }
            cases += [(name, stage / f"{name}.img",
                       "sata" if name == "pending_b" else "virtio",
                       cases[1 if name == "pending_b" else 0][3])
                      for name in pending_records]
        if cfg.booted_proof:
            valid_sha = staged_manifest.decode().split("sha256=", 1)[1].strip()
            wrong_sha = "de" * 32
            good_pending = pending("B", 2, valid_sha)
            cases_proof = (
                ("good", "B", good_pending, staged_manifest, True, True),
                # The exact same signature predates this fresh pending ID.
                # The bytes still match but the observer must not attest a trial.
                ("alternate-attempt", "B", pending("B", 2, valid_sha, "ed" * 16),
                 staged_manifest, True, True),
                ("old-slot", "A", good_pending, staged_manifest, True, False),
                ("no-manifest", "B", good_pending, None, True, False),
                ("bad-signature", "B", good_pending, staged_manifest, False, False),
                ("unsigned-pending-digest", "B", pending("B", 2, wrong_sha), staged_manifest, True, False),
                ("wrong-booted-payload", "B", pending("B", 2, wrong_sha),
                 staged_manifest.replace(valid_sha.encode(), wrong_sha.encode()), True, False),
            )
            for label, active, record, manifest, valid_sig, ok in cases_proof:
                target = stage / f"proof-{label}.img"
                shutil.copyfile(staged, target)
                seed_state_record(stage, target, expected, debugfs, record, "update-pending")
                if manifest is not None:
                    signature = proof_signer.sign(manifest) if valid_sig else bytes(64)
                    for suffix, content in ((".manifest", manifest), (".sig", signature)):
                        seed_state_record(stage, target, expected, debugfs, content, "update-pending" + suffix)
                if active == "B":
                    blank_slot(target, inspect_native_ab(target), (1,))
                check = subprocess.run(
                    [sys.executable, root / "tests/native-smb-stock-uefi.py", target,
                     "--ovmf-code", cfg.ovmf_code, "--ovmf-vars", cfg.ovmf_vars,
                     "--bus", "sata" if active == "B" else "virtio", "--observer",
                     "--state-check", "mounted", "--slot", active,
                     "--partuuid", str(parts[3 if active == "B" else 1][2])],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=90,
                )
                print(check.stdout, end="", flush=True)
                check.check_returncode()
                verdict = "verified_under_running_policy" if ok else "unverified"
                if re.findall(r"^NASFLOE_NATIVE_BOOT_PROOF=([a-z_]+)$", check.stdout, re.M) != [verdict]:
                    raise RuntimeError(f"unexpected booted proof: {label}")
                rows = re.findall(r"^NASFLOE_NATIVE_PROOF_JSON=(.+)$", check.stdout, re.M)
                if rows != [json.dumps({"schema": 1, "booted_payload": verdict,
                                        "boot_attempt": "unverified", "update_apply": "unavailable"},
                                       separators=(",", ":"))]:
                    raise RuntimeError(f"unexpected booted proof CLI JSON: {label}")
                print(f"NASFLOE_NATIVE_BOOT_PROOF_CASE_OK {label}", flush=True)
                target.unlink()
        for name, target, bus, options in cases:
            if name not in ("A", "staged_a"):
                shutil.copyfile(staged if name == "staged_b" else image, target)
                if name in ("bad_slot", "bad_state"):
                    mcopy = build / "host/bin/mcopy"
                    env = {**os.environ, "MTOOLS_SKIP_CHECK": "1"}
                    esp = f"{target}@@{parts[0][0]}"
                    config = stage / "grub.cfg"
                    subprocess.run([mcopy, "-i", esp, "::EFI/BOOT/grub.cfg", config], env=env, check=True, timeout=20)
                    old = config.read_text()
                    if name == "bad_slot":
                        key, replacement = "nasfloe_slot=A ", "nasfloe_slot=B "
                    else:
                        key = f"nasfloe_state={state_uuid}; then"
                        replacement = f"nasfloe_state={uuid.uuid4()}; then"
                    expected_count = 1 if name == "bad_slot" else 2
                    if old.count(key) != expected_count:
                        raise RuntimeError("unexpected loader entry count")
                    config.write_text(old.replace(key, replacement, 1))
                    subprocess.run([mcopy, "-o", "-i", esp, config, "::EFI/BOOT/grub.cfg"], env=env, check=True, timeout=20)
                    disk_id, actual = inspect_native_ab(target)
                    if disk_id != expected[0] or actual[1:] != parts[1:] or actual[0][:3] != parts[0][:3]:
                        raise RuntimeError("bad slot case changed non-ESP data")
                elif name in pending_records:
                    seed_state_record(stage, target, expected, debugfs,
                                      pending_records[name], "update-pending")
                    if name == "pending_b":
                        blank_slot(target, inspect_native_ab(target), (1,))
                elif name.startswith("floor_"):
                    release = {"floor_bad": b"09", "floor_equal": b"1"}.get(name, b"9")
                    seed_state_record(stage, target, expected, debugfs,
                               b"nasfloe-native-floor-v1\nrelease=" + release + b"\n")
                    if name == "floor_b":
                        blank_slot(target, inspect_native_ab(target), (1,))
                else:
                    blank_slot(target, inspect_native_ab(staged) if name == "staged_b" else expected,
                               (1,) if name in ("B", "staged_b") else (1, 3))
            check = subprocess.run(
                [sys.executable, root / "tests/native-smb-stock-uefi.py", target,
                 "--ovmf-code", cfg.ovmf_code, "--ovmf-vars", cfg.ovmf_vars,
                 "--bus", bus, *options], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=90,
            )
            print(check.stdout, end="", flush=True)
            check.check_returncode()
            if name != "none":
                slot = "unknown" if name == "bad_slot" else ("B" if name in ("B", "staged_b", "floor_b", "pending_b") else "A")
                state = "unverified" if name in ("bad_slot", "bad_state") else "sibling_readonly"
                reason = {"bad_slot": "active_root_mismatch", "bad_state": "state_mount_mismatch"}.get(
                    name, "native_apply_not_implemented")
                fields = ("update_apply=unavailable", f"active_slot={slot}", f"state={state}", f"reason={reason}")
                observed_status = re.findall(r"^(?:update_apply|active_slot|state|reason)=[a-zA-Z_]+$", check.stdout, re.M)
                if observed_status != list(fields):
                    raise RuntimeError(f"incorrect native update status: {observed_status!r}")
                policy_fields = re.findall(
                    r"^(?:candidate_policy|running_release|device_release_floor)=[a-z_0-9]+$", check.stdout, re.M)
                expected_policy = []
                if state == "sibling_readonly":
                    if cfg.candidate_verify:
                        expected_policy = ["candidate_policy=running_image",
                                           f"running_release={2 if name == 'staged_b' else 1}"]
                    else:
                        expected_policy = ["candidate_policy=not_configured"]
                    expected_policy += ["device_release_floor=unavailable"]
                if policy_fields != expected_policy:
                    raise RuntimeError(f"incorrect native update policy status: {policy_fields!r}")
                target_fields = re.findall(
                    r"^(?:inactive_slot_observation|inactive_slot_capacity_bytes)=[a-zA-Z_0-9]+$",
                    check.stdout, re.M)
                expected_target = []
                if state == "sibling_readonly":
                    expected_target = [f"inactive_slot_observation={'B' if slot == 'A' else 'A'}",
                                       "inactive_slot_capacity_bytes=83886080"]
                if target_fields != expected_target:
                    raise RuntimeError(f"incorrect inactive slot observation: {target_fields!r}")
            floor_fields = re.findall(r"^(?:floor_record|observed_floor_release)=[a-z_0-9]+$",
                                      check.stdout, re.M)
            expected_floor = {
                "floor_a": ["floor_record=observed", "observed_floor_release=9"],
                "floor_b": ["floor_record=observed", "observed_floor_release=9"],
                "floor_bad": ["floor_record=unverified"],
                "floor_equal": ["floor_record=observed", "observed_floor_release=1"],
            }.get(name, ["floor_record=absent"] if name in ("A", "B", "staged_a", "staged_b") or name in pending_records else [])
            if floor_fields != expected_floor:
                raise RuntimeError(f"unexpected floor observation in {name}: {floor_fields!r}")
            advisory = re.findall(r"^settings_compatibility=([a-z_]+)$", check.stdout, re.M)
            expected_advisory = {
                "floor_a": "rollback_possible",
                "floor_b": "rollback_possible",
                "floor_equal": "not_assessed",
            }.get(name, "unknown")
            if advisory != ([] if name == "none" else [expected_advisory]):
                raise RuntimeError(f"unexpected settings advisory in {name}: {advisory!r}")
            recovery_rows = re.findall(r"^NASFLOE_NATIVE_RECOVERY_JSON=(.*)$", check.stdout, re.M)
            if name != "none" and check.stdout.count("NASFLOE_NATIVE_CLI_RECOVERY_MATCH") != 1:
                raise RuntimeError("CLI recovery view was not exercised")
            if name == "none":
                if recovery_rows:
                    raise RuntimeError("a nonbooting image emitted recovery status")
            else:
                expected_recovery = dict(field.split("=", 1) for field in fields)
                expected_recovery["settings_compatibility"] = expected_advisory
                def unique_json_fields(pairs):
                    values = dict(pairs)
                    if len(values) != len(pairs):
                        raise ValueError("duplicate recovery key")
                    return values
                if (len(recovery_rows) != 1 or
                        json.loads(recovery_rows[0], object_pairs_hook=unique_json_fields)
                        != expected_recovery):
                    raise RuntimeError(f"unexpected recovery status in {name}: {recovery_rows!r}")
            pending_fields = re.findall(r"^(?:pending_record|observed_pending_[a-z0-9]+)=[a-zA-Z_0-9]+$",
                                         check.stdout, re.M)
            expected_pending = []
            if name in ("pending_a", "pending_b"):
                expected_pending = ["pending_record=observed", "observed_pending_slot=B",
                                    f"observed_pending_release={2 if name == 'pending_a' else 1}",
                                    f"observed_pending_sha256={sha}", f"observed_pending_attempt={attempt}"]
                if check.stdout.count("NASFLOE_NATIVE_PENDING_SUBSTITUTION_REJECTED") != 1:
                    raise RuntimeError("pending substitution verification missing")
            elif name in pending_records:
                expected_pending = ["pending_record=unverified"]
            elif name not in ("bad_slot", "bad_state", "none"):
                expected_pending = ["pending_record=absent"]
            if pending_fields != expected_pending:
                raise RuntimeError(f"incorrect pending observation in {name}: {pending_fields!r}")
            if name in ("A", "staged_a", "floor_a", "floor_bad", "floor_equal"):
                if check.stdout.count("NASFLOE_NATIVE_MOUNTED_SLOT_WITHHELD") != 1:
                    raise RuntimeError("mounted inactive slot was not withheld and rediscovered")
            if name in ("A", "B", "staged_a", "staged_b", "floor_a", "floor_b", "floor_bad", "floor_equal") or name in pending_records:
                markers = re.findall(r"^NASFLOE_NATIVE_CANDIDATE_VERIFY_OK$", check.stdout, re.M)
                if len(markers) != int(cfg.candidate_verify):
                    raise RuntimeError("candidate verification missing or unexpected")
                fits = re.findall(r"^NASFLOE_NATIVE_CANDIDATE_FIT_OK$", check.stdout, re.M)
                if len(fits) != int(cfg.candidate_verify):
                    raise RuntimeError("capacity preflight missing or unexpected")
                counters = re.findall(r"^NASFLOE_NATIVE_POLICY_COUNTER=([12])$", check.stdout, re.M)
                if counters != (["2" if name == "staged_b" else "1"] if cfg.candidate_verify else []):
                    raise RuntimeError(f"incorrect slot policy result: {counters!r}")
                observed = re.findall(r"^NASFLOE_NATIVE_STATE_UUID=([0-9a-f-]{36})$", check.stdout, re.M)
                if observed != [state_uuid]:
                    raise RuntimeError("A/B did not mount the same state filesystem")
            releases = re.findall(r"^NASFLOE_NATIVE_TEST_RELEASE=([^\r\n]+)$", check.stdout, re.M)
            if releases != ([EXPECTED_NATIVE_UPDATE] if name == "staged_b" else []):
                raise RuntimeError("unexpected native update marker")
        if cfg.trial:
            from native_smb_ab_trial import exercise_trial
            exercise_trial(root, stage, staged, build, cfg.ovmf_code, cfg.ovmf_vars,
                           state_uuid, EXPECTED_NATIVE_UPDATE if cfg.ready else None,
                           guest_ready=cfg.guest_ready, verify_counter=cfg.candidate_verify,
                           confirmation=confirmation)
        if inspect_native_ab(image) != expected:
            raise RuntimeError("tests changed the source image")


if __name__ == "__main__":
    main()
