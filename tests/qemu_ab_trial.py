#!/usr/bin/env python3
"""Prove one-shot rollback on a disposable copy of the Nasfloe A/B fixture."""
import argparse
import hashlib
import mmap
import os
import selectors
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from qemu_ab_fixture import ESP, slot_offsets
from qemu_raid1 import IMAGE_DIR, ROOT

ESP_BYTES = 40 * 1024**2
ENV_SIZE = 1024       # grub-editenv create
LOGIN = b"nasfloe login:"
PANIC = b"Kernel panic - not syncing: Attempted to kill init!"
CONSUMED = b"NASFLOE_TRIAL_CONSUMED"
PRIOR = b"NASFLOE_PRIOR_SLOT"


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def boot(command: list[str], log_path: Path, *, trial: bool = False) -> None:
    final_marker = PANIC if trial else LOGIN
    print(f"{log_path.stem}: {shlex.join(command)}", flush=True)
    trace = bytearray()
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as vm:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(vm.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + 55
                while time.monotonic() < deadline and len(trace) < (4 << 20):
                    if not selector.select(timeout=1):
                        continue
                    chunk = os.read(vm.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    trace.extend(chunk)
                    if final_marker in trace or b"UEFI Interactive Shell" in trace:
                        break
        finally:
            running = vm.poll() is None
            if running:
                vm.kill()
            code = vm.wait(timeout=5)
            log_path.write_bytes(trace)

    cmdline = b"/bzImage console=ttyS0,115200n8 nasfloe_boot=uefi-disk nasfloe_slot="
    slot_a = b"Kernel command line: BOOT_IMAGE=(hd0,gpt2)" + cmdline + b"A"
    slot_b = b"Kernel command line: BOOT_IMAGE=(hd0,gpt3)" + cmdline + b"B"
    required = ((CONSUMED, slot_b + b" rdinit=/bin/false panic=0",
                 b"Run /bin/false as init process", PANIC) if trial else
                (PRIOR, slot_a, b"Run /init as init process", LOGIN))
    forbidden = (PRIOR, slot_a, LOGIN) if trial else (CONSUMED, slot_b, PANIC)
    cursor = 0
    for marker in required:
        index = trace.find(marker, cursor)
        if index < 0:
            raise RuntimeError(f"missing or out of order {marker!r} in {log_path}")
        cursor = index + len(marker)
    if any(marker in trace for marker in forbidden):
        raise RuntimeError(f"unexpected boot path in {log_path}")
    if not running or code != -signal.SIGKILL:
        raise RuntimeError(f"QEMU did not stay running until the test cut it off: {log_path}")
    print(f"{log_path.stem}: {'B panicked as PID 1 before login' if trial else 'A reached login'}",
          flush=True)


def run(args: argparse.Namespace, source: Path, work: Path) -> None:
    disk = work / "trial.img"
    variables = work / "vars.fd"
    env = work / "grubenv"
    observed = work / "observed-grubenv"
    efi = work / "BOOTX64.EFI"
    shutil.copyfile(source, disk)
    shutil.copyfile(args.ovmf_vars, variables)

    host = IMAGE_DIR.parent / "host/bin"
    grub_modules = IMAGE_DIR.parent / "build/grub2-2.12/build-x86_64-efi/grub-core"
    config = ROOT / "buildroot-external/board/qemu-x86_64/grub-ab-trial.cfg"
    esp_offset = slot_offsets(disk)[ESP]
    esp = f"{disk}@@{esp_offset}"

    def tool(*command: str | Path) -> None:
        print(shlex.join(map(str, command)), flush=True)
        subprocess.run(command, check=True, timeout=15)

    tool(host / "grub-script-check", config)
    tool(host / "grub-mkimage", "-d", grub_modules, "-O", "x86_64-efi",
         "-o", efi, "-p", "/EFI/BOOT", "boot", "linux", "fat", "part_gpt",
         "normal", "serial", "test", "echo", "loadenv")
    for payload, name in ((efi, "BOOTX64.EFI"), (config, "grub.cfg")):
        tool(host / "mcopy", "-o", "-i", esp, payload, f"::/EFI/BOOT/{name}")

    command = [
        str(args.qemu), "-machine", "q35,accel=tcg", "-m", str(args.ram), "-smp", "2",
        "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
        "-nic", "none", "-no-reboot",
        "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={args.ovmf_code}",
        "-drive", f"if=pflash,format=raw,unit=1,file={variables}",
        "-device", "ich9-ahci,id=sata",
        "-drive", f"if=none,id=bootdisk,format=raw,cache=writethrough,file={disk}",
        "-device", "ide-hd,drive=bootdisk,bus=sata.0,bootindex=1",
    ]

    baseline = checksum(disk)
    missing_env = args.logs / "01-missing-env.log"
    boot(command, missing_env)
    if b"error: file `/EFI/BOOT/grubenv' not found." not in missing_env.read_bytes():
        raise RuntimeError("expected GRUB to report the missing environment block")
    if checksum(disk) != baseline:
        raise RuntimeError("missing-env boot changed the disk")

    tool(host / "grub-editenv", env, "create")
    tool(host / "grub-editenv", env, "set", "nasfloe_trial=0")
    consumed = env.read_bytes()
    if len(consumed) != ENV_SIZE or consumed.count(b"nasfloe_trial=0\n") != 1:
        raise RuntimeError("unexpected grub-editenv format")
    tool(host / "mcopy", "-o", "-i", esp, env, "::/EFI/BOOT/grubenv")
    baseline = checksum(disk)
    boot(command, args.logs / "02-unarmed.log")
    if checksum(disk) != baseline:
        raise RuntimeError("unarmed boot changed the disk")

    tool(host / "grub-editenv", env, "set", "nasfloe_trial=1")
    armed = env.read_bytes()
    if armed != consumed.replace(b"nasfloe_trial=0\n", b"nasfloe_trial=1\n"):
        raise RuntimeError("arming should change exactly the trial flag")
    tool(host / "mcopy", "-o", "-i", esp, env, "::/EFI/BOOT/grubenv")
    with disk.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        offset = data.find(armed)
        if (offset < esp_offset or offset + ENV_SIZE > esp_offset + ESP_BYTES
                or data.find(armed, offset + 1) != -1):
            raise RuntimeError("expected one contiguous armed environment block")
        digest = hashlib.sha256()
        with memoryview(data) as view:
            digest.update(view[:offset])
            digest.update(consumed)
            digest.update(view[offset + ENV_SIZE:])
        expected = digest.hexdigest()

    boot(command, args.logs / "03-trial-panic.log", trial=True)
    tool(host / "mcopy", "-o", "-i", esp, "::/EFI/BOOT/grubenv", observed)
    tool(host / "grub-editenv", observed, "list")
    if observed.read_bytes() != consumed or checksum(disk) != expected:
        raise RuntimeError("trial boot must persist just the consumed flag")
    flag_offset = offset + armed.index(b"nasfloe_trial=1\n") + len(b"nasfloe_trial=")
    print(f"Disk SHA-256 verifies just one changed byte at offset {flag_offset}: 1 -> 0",
          flush=True)

    for name in ("04-rollback", "05-repeat-rollback"):
        boot(command, args.logs / f"{name}.log")
        if checksum(disk) != expected:
            raise RuntimeError(f"{name} changed the consumed trial disk")


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ovmf-code", required=True, type=Path)
    cli.add_argument("--ovmf-vars", required=True, type=Path)
    cli.add_argument("--ram", type=int, choices=(256, 512), default=256)
    args = cli.parse_args()
    args.ovmf_code = args.ovmf_code.resolve()
    args.qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    source = IMAGE_DIR / "nasfloe-x86_64-ab-fixture.img"
    if not args.qemu or "," in str(args.ovmf_code) or not all(p.is_file() for p in (
            source, args.ovmf_code, args.ovmf_vars)):
        cli.error("need a built A/B fixture, QEMU and matching OVMF code and variables")
    args.logs = IMAGE_DIR.parent / "test-logs" / f"ab-trial-{args.ram}MiB"
    original = checksum(source)
    args.logs.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="nasfloe-ab-trial-", dir="/tmp") as temp:
            run(args, source, Path(temp))
    finally:
        if checksum(source) != original:
            raise RuntimeError("original A/B fixture changed")
        print(f"Source fixture SHA-256 unchanged: {original}", flush=True)
    print(f"A/B TRIAL ROLLBACK PASS ram={args.ram}MiB")


if __name__ == "__main__":
    main()
