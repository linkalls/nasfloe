#!/usr/bin/env python3
"""Exercise health-gated boot promotion on disposable UEFI disk images."""
import argparse
import gzip
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import UUID

from qemu_ab_fixture import A, B, ESP, SECTOR, STATE, slot_offsets
from qemu_ab_state import STATE_BYTES, outside_state
from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import checksum, verify_disk_boot

TRIAL = b"NASFLOE_PROMOTION_TRIAL"
PRIOR = b"NASFLOE_PROMOTION_PRIOR"
COMMITTED = b"NASFLOE_PROMOTION_COMMITTED"
REJECTED = b"NASFLOE_PROMOTION_REJECTED"
ACK = b"NASFLOE_PROMOTION_ACKNOWLEDGED"
FAILED = b"NASFLOE_PROMOTION_FAILED"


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

    archive = b""
    for index, (name, payload, mode) in enumerate((
        ("etc/init.d/S99nasfloe-promote", (ROOT / "tests/guest-ab-promote.sh").read_bytes(), 0o100755),
        ("etc/nasfloe-fixture-good.env", good.read_bytes(), 0o100644),
        ("TRAILER!!!", b"", 0),
    ), start=1):
        archive += newc_entry(name, payload, mode, index)
    initrd = work / "rootfs.cpio.gz"
    with initrd.open("xb") as dst, (IMAGE_DIR / "rootfs.cpio.gz").open("rb") as src:
        shutil.copyfileobj(src, dst)
        dst.write(gzip.compress(archive, mtime=0))
    mcopy(baseline, B, initrd, "::rootfs.cpio.gz")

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

    def cold_trial(disk: Path, marker: bytes, label: str) -> None:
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
        result = subprocess.run(cmd, capture_output=True, timeout=75)
        trace = result.stdout + result.stderr
        log = IMAGE_DIR.parent / "test-logs" / f"promote-{args.ram}MiB-{label}.log"
        log.parent.mkdir(exist_ok=True)
        log.write_bytes(trace)
        if (result.returncode or trace.count(marker) != 1
                or not (0 <= trace.find(TRIAL) < trace.find(b"nasfloe_slot=B nasfloe_trial_release=10")
                        < trace.find(marker))
                or any(blocked in trace for blocked in (FAILED, PRIOR, COMMITTED, b"nasfloe_slot=A",
                                                         ACK if marker == REJECTED else REJECTED))):
            raise RuntimeError(f"trial did not report expected status: {log}")

    def login(disk: Path, slot: bytes, marker: bytes, label: str) -> None:
        verify_disk_boot(args.qemu, args.ram, disk, args.ovmf_code, args.ovmf_vars,
                         label=f"promote-{label}", expected=(marker, b"nasfloe_slot=" + slot),
                         forbidden=(TRIAL, ACK, REJECTED, FAILED,
                                    b"nasfloe_slot=" + (b"A" if slot == b"B" else b"B")))

    denied = work / "not-ready.img"
    shutil.copyfile(baseline, denied)
    cold_trial(denied, REJECTED, "not-ready")
    if checksum(denied) != checksum(standard):
        raise RuntimeError("rejected promotion changed more than the trial flag")
    login(denied, b"A", PRIOR, "rollback")
    if checksum(denied) != checksum(standard):
        raise RuntimeError("rollback changed the disk")

    healthy = work / "ready.img"
    state_img = work / "state.ext4"
    shutil.copyfile(baseline, healthy)
    with healthy.open("r+b") as f:
        f.seek(state)
        state_img.write_bytes(f.read(STATE_BYTES))
        tool(tools / "sbin/debugfs", "-w", "-R", f"write {ready} settings.conf", state_img)
        f.seek(state)
        f.write(state_img.read_bytes())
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
    print(f"A/B HEALTH PROMOTION PASS ram={args.ram}MiB source={original.hex()}")


if __name__ == "__main__":
    main()
