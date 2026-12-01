#!/usr/bin/env python3
"""Exercise health-gated boot promotion on disposable UEFI disk images."""
import argparse
import gzip
import os
import selectors
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from qemu_ab_fixture import A, B, ESP, SECTOR, STATE, slot_offsets
from qemu_ab_signed_stage import BOARD, SLOT_BYTES, range_digest, signed_manifest, stage
from qemu_ab_state import STATE_BYTES, outside_state
from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import checksum, verify_disk_boot

TRIAL = b"NASFLOE_PROMOTION_TRIAL"
PRIOR = b"NASFLOE_PROMOTION_PRIOR"
COMMITTED = b"NASFLOE_PROMOTION_COMMITTED"
REJECTED = b"NASFLOE_PROMOTION_REJECTED"
ACK = b"NASFLOE_PROMOTION_ACKNOWLEDGED"
FAILED = b"NASFLOE_PROMOTION_FAILED"
WRONG = b"NASFLOE_PROMOTION_WRONG_RELEASE"
CUT = b"NASFLOE_PROMOTION_CUT_BEFORE_RENAME"


def run(args: argparse.Namespace, work: Path, source: Path) -> None:
    tools = IMAGE_DIR.parent / "host"
    grub_modules = IMAGE_DIR.parent / "build/grub2-2.12/build-x86_64-efi/grub-core"
    config = ROOT / "buildroot-external/board/qemu-x86_64/grub-ab-promote.cfg"
    baseline = work / "base.img"
    shutil.copyfile(source, baseline)
    offsets = slot_offsets(baseline)
    efi = work / "BOOTX64.EFI"
    armed = work / "armed.env"
    good = work / "good.env"
    ready = work / "settings.conf"
    ready.write_bytes(b"schema=1\nname=nasfloe-test\n")

    def tool(*cmd: str | Path) -> None:
        subprocess.run(cmd, check=True, timeout=25, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def mcopy(disk: Path, slot: UUID, pathname: Path, target: str) -> None:
        tool(tools / "bin/mcopy", "-o", "-i", f"{disk}@@{offsets[slot]}", pathname, target)

    tool(tools / "bin/grub-script-check", config)
    tool(tools / "bin/grub-mkimage", "-d", grub_modules, "-O", "x86_64-efi",
         "-o", efi, "-p", "/EFI/BOOT", "boot", "linux", "fat", "part_gpt",
         "normal", "serial", "test", "echo", "loadenv", "ext2")
    for env, flag in ((armed, "nasfloe_trial=1"), (good, "nasfloe_boot_good=B-10")):
        tool(tools / "bin/grub-editenv", env, "create")
        tool(tools / "bin/grub-editenv", env, "set", flag)
    mcopy(baseline, ESP, efi, "::/EFI/BOOT/BOOTX64.EFI")
    mcopy(baseline, ESP, config, "::/EFI/BOOT/grub.cfg")
    mcopy(baseline, ESP, armed, "::/EFI/BOOT/grubenv")

    signer = Ed25519PrivateKey.generate()
    key = signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)

    def build_slot(release_marker: bytes) -> bytes:
        archive = b""
        for index, (name, data, mode) in enumerate((
            ("etc/init.d/S99nasfloe-promote", (ROOT / "tests/guest-ab-promote.sh").read_bytes(), 0o100755),
            ("etc/nasfloe-fixture-good.env", good.read_bytes(), 0o100644),
            ("etc/nasfloe-fixture-release", release_marker + b"\n", 0o100644),
            ("TRAILER!!!", b"", 0),
        ), start=1):
            archive += newc_entry(name, data, mode, index)
        initrd = work / ("rootfs-" + release_marker.decode("ascii") + ".cpio.gz")
        with initrd.open("xb") as dst, (IMAGE_DIR / "rootfs.cpio.gz").open("rb") as src:
            shutil.copyfileobj(src, dst)
            dst.write(gzip.compress(archive, mtime=0))
        slot_image = work / ("slot-" + release_marker.decode("ascii") + ".img")
        with baseline.open("rb") as source_image:
            source_image.seek(offsets[B])
            slot_image.write_bytes(source_image.read(SLOT_BYTES))
        tool(tools / "bin/mcopy", "-o", "-i", slot_image, initrd, "::rootfs.cpio.gz")
        return slot_image.read_bytes()

    def stage_release(disk: Path, payload: bytes) -> None:
        manifest = signed_manifest(BOARD, "10", payload)
        expected = range_digest(disk, offsets[B], payload)
        stage(disk, payload, manifest, signer.sign(manifest), key)
        if checksum(disk) != expected:
            raise RuntimeError("signed staging changed bytes outside slot B")

    payload = build_slot(b"10")
    incorrect_payload = build_slot(b"11")
    baseline_digest = checksum(baseline)
    manifest = signed_manifest(BOARD, "10", payload)
    tampered = payload[:-1] + bytes([payload[-1] ^ 1])
    try:
        stage(baseline, tampered, manifest, signer.sign(manifest), key)
    except ValueError as error:
        if str(error) != "digest mismatch" or checksum(baseline) != baseline_digest:
            raise RuntimeError("tampered update was not rejected without changes") from error
    else:
        raise RuntimeError("tampered update was accepted")

    wrong = work / "wrong-release.img"
    shutil.copyfile(baseline, wrong)
    stage_release(wrong, incorrect_payload)
    stage_release(baseline, payload)

    flags = armed.read_bytes()
    consumed = flags.replace(b"nasfloe_trial=1\n", b"nasfloe_trial=0\n")
    contents = baseline.read_bytes()
    start = contents.find(flags, offsets[ESP])
    if start < offsets[ESP] or start + len(flags) > offsets[ESP] + 40 * 1024**2:
        raise RuntimeError("could not find the contiguous armed EFI environment")
    if contents.find(flags, start + 1) != -1:
        raise RuntimeError("multiple copies of the armed EFI environment block")
    standard = work / "consumed.img"
    with standard.open("wb") as f:
        f.write(contents[:start])
        f.write(consumed)
        f.write(contents[start + len(flags):])
    del contents
    state = offsets[STATE]

    def cold_trial(disk: Path, marker: bytes, label: str, *, cut_power: bool = False) -> None:
        variables = work / f"{label}.fd"
        shutil.copyfile(args.ovmf_vars, variables)
        cmd = [args.qemu, "-machine", "q35,accel=tcg", "-m", str(args.ram), "-smp", "2",
               "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
               "-nic", "none", "-no-reboot",
               "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={args.ovmf_code}",
               "-drive", f"if=pflash,format=raw,unit=1,file={variables}",
               "-device", "ich9-ahci,id=sata",
               "-drive", f"if=none,id=os,format=raw,cache=directsync,file={disk}",
               "-device", "ide-hd,drive=os,bus=sata.0,bootindex=1"]
        log = IMAGE_DIR.parent / "test-logs" / f"promote-{args.ram}MiB-{label}.log"
        log.parent.mkdir(exist_ok=True)
        if cut_power:
            trace = bytearray()
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as guest:
                assert guest.stdout is not None
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(guest.stdout, selectors.EVENT_READ)
                        deadline = time.monotonic() + 75
                        while marker not in trace:
                            wait = deadline - time.monotonic()
                            if wait <= 0 or not selector.select(wait):
                                raise RuntimeError(f"power-cut marker timed out: {log}")
                            data = os.read(guest.stdout.fileno(), 8192)
                            if not data:
                                raise RuntimeError(f"VM exited before the power-cut marker: {log}")
                            trace.extend(data)
                finally:
                    if guest.poll() is None:
                        guest.kill()
                    remainder, _ = guest.communicate(timeout=10)
                    trace.extend(remainder)
                    log.write_bytes(trace)
                failed = guest.returncode != -9
        else:
            result = subprocess.run(cmd, capture_output=True, timeout=75)
            trace = result.stdout + result.stderr
            log.write_bytes(trace)
            failed = result.returncode != 0
        if (failed or trace.count(marker) != 1
                or not (0 <= trace.find(TRIAL) < trace.find(b"nasfloe_slot=B nasfloe_trial_release=10")
                        < trace.find(marker))
                or any(blocked != marker and blocked in trace for blocked in
                       (FAILED, PRIOR, COMMITTED, b"nasfloe_slot=A", ACK, REJECTED, WRONG, CUT))):
            raise RuntimeError(f"trial did not report expected status: {log}")

    def login(disk: Path, slot: bytes, marker: bytes, label: str) -> None:
        verify_disk_boot(args.qemu, args.ram, disk, args.ovmf_code, args.ovmf_vars,
                         label=f"promote-{label}", expected=(marker, b"nasfloe_slot=" + slot),
                         forbidden=(TRIAL, ACK, REJECTED, WRONG, FAILED, CUT,
                                    b"nasfloe_slot=" + (b"A" if slot == b"B" else b"B")))

    denied = work / "not-ready.img"
    shutil.copyfile(baseline, denied)
    cold_trial(denied, REJECTED, "not-ready")
    if checksum(denied) != checksum(standard):
        raise RuntimeError("rejected promotion changed more than the trial flag")
    login(denied, b"A", PRIOR, "rollback")
    if checksum(denied) != checksum(standard):
        raise RuntimeError("rollback changed the disk")

    def install_settings(disk: Path, state_img: Path, *, power_cut: bool = False) -> None:
        with disk.open("r+b") as f:
            f.seek(state)
            state_img.write_bytes(f.read(STATE_BYTES))
            tool(tools / "sbin/debugfs", "-w", "-R", f"write {ready} settings.conf", state_img)
            if power_cut:
                tool(tools / "sbin/debugfs", "-w", "-R", f"write {ready} power-cut-fixture", state_img)
            f.seek(state)
            f.write(state_img.read_bytes())

    state_img = work / "state.ext4"
    install_settings(wrong, state_img)
    wrong_contents = wrong.read_bytes()
    if wrong_contents[start:start + len(flags)] != flags:
        raise RuntimeError("wrong-release image was not armed")
    wrong_expected = range_digest(wrong, start, consumed)
    del wrong_contents
    cold_trial(wrong, WRONG, "wrong-release")
    if checksum(wrong) != wrong_expected:
        raise RuntimeError("wrong-release rejection touched more than the trial flag")
    login(wrong, b"A", PRIOR, "wrong-release-rollback")
    if checksum(wrong) != wrong_expected:
        raise RuntimeError("wrong-release fallback wrote to disk")

    interrupted = work / "interrupted.img"
    shutil.copyfile(baseline, interrupted)
    install_settings(interrupted, work / "interrupted-seed.ext4", power_cut=True)
    cold_trial(interrupted, CUT, "cut-before-rename", cut_power=True)
    if outside_state(interrupted, state) != outside_state(standard, state):
        raise RuntimeError("interrupted promotion touched A, B, GPT or other EFI bytes")
    interrupted_digest = checksum(interrupted)
    login(interrupted, b"A", PRIOR, "interrupted-fallback")
    if checksum(interrupted) != interrupted_digest:
        raise RuntimeError("fallback after interrupted promotion wrote to disk")
    # Recover the journal on an extracted test copy only, not the VM disk.
    extracted = work / "interrupted-audit.ext4"
    with interrupted.open("rb") as f:
        f.seek(state)
        extracted.write_bytes(f.read(STATE_BYTES))
    result = subprocess.run([tools / "sbin/e2fsck", "-p", extracted], capture_output=True, timeout=25)
    if result.returncode not in (0, 1):
        raise RuntimeError(f"interrupted state could not be recovered: {result.stderr!r}")
    tool(tools / "sbin/e2fsck", "-fn", extracted)
    recovered_tmp = work / "interrupted-tmp.env"
    recovered_settings = work / "interrupted-settings.conf"
    tool(tools / "sbin/debugfs", "-R", f"dump boot-good.tmp {recovered_tmp}", extracted)
    tool(tools / "sbin/debugfs", "-R", f"dump settings.conf {recovered_settings}", extracted)
    entries = subprocess.check_output(
        [tools / "sbin/debugfs", "-R", "ls -p /", extracted], stderr=subprocess.PIPE, timeout=25)
    names = {line.split(b"/")[5] for line in entries.splitlines() if line.count(b"/") >= 6}
    if (not {b"boot-good.tmp", b"settings.conf", b"power-cut-fixture"} <= names
            or b"boot-good.env" in names or recovered_tmp.read_bytes() != good.read_bytes()
            or recovered_settings.read_bytes() != ready.read_bytes()):
        raise RuntimeError("unexpected persisted acknowledgement or lost settings after the cut")

    healthy = work / "ready.img"
    shutil.copyfile(baseline, healthy)
    install_settings(healthy, state_img)
    before_health = checksum(state_img)
    cold_trial(healthy, ACK, "acknowledge")
    if outside_state(healthy, state) != outside_state(standard, state):
        raise RuntimeError("promotion wrote outside the state partition and EFI flag")
    with healthy.open("rb") as f:
        f.seek(state)
        state_img.write_bytes(f.read(STATE_BYTES))
    if checksum(state_img) == before_health:
        raise RuntimeError("guest did not persist promotion")
    state_marker = work / "observed.env"
    settings = work / "observed-settings.conf"
    tool(tools / "sbin/e2fsck", "-fn", state_img)
    tool(tools / "sbin/debugfs", "-R", f"dump boot-good.env {state_marker}", state_img)
    tool(tools / "sbin/debugfs", "-R", f"dump settings.conf {settings}", state_img)
    if state_marker.read_bytes() != good.read_bytes() or settings.read_bytes() != ready.read_bytes():
        raise RuntimeError("unexpected boot acknowledgment or altered settings")
    digest = checksum(healthy)
    for retry in (1, 2):
        login(healthy, b"B", COMMITTED, f"committed-{retry}")
        if checksum(healthy) != digest:
            raise RuntimeError("committed boot wrote to the disk")
    with healthy.open("r+b") as f:
        f.seek(offsets[B])
        f.write(b"\0" * SECTOR)
    digest = checksum(healthy)
    login(healthy, b"A", PRIOR, "committed-unreadable")
    if checksum(healthy) != digest:
        raise RuntimeError("fallback after a committed slot load failure wrote to disk")


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ovmf-code", required=True, type=Path)
    cli.add_argument("--ovmf-vars", required=True, type=Path)
    cli.add_argument("--ram", type=int, choices=(256, 512), default=256)
    args = cli.parse_args()
    args.ovmf_code = args.ovmf_code.resolve()
    args.qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    source = IMAGE_DIR / "nasfloe-x86_64-ab-fixture.img"
    if not args.qemu or not all(path.is_file() for path in (source, args.ovmf_vars, args.ovmf_code)):
        cli.error("need the A/B fixture, QEMU, and matching OVMF firmware files")
    original = checksum(source)
    try:
        with tempfile.TemporaryDirectory(prefix="nasfloe-ab-promote-", dir="/tmp") as tmp:
            run(args, Path(tmp), source)
    finally:
        if checksum(source) != original:
            raise RuntimeError("source fixture changed")
    print(f"SIGNED A/B HEALTH PROMOTION PASS ram={args.ram}MiB source={original.hex()}")


if __name__ == "__main__":
    main()
