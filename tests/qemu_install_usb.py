"""Private USB boot fixture used by qemu_install.py --usb."""
import gzip
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import stat
import subprocess
import tempfile
import time

from fixture_gpt import expand_fixture, inspect, inspect_native
from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import checksum, verify_disk_boot


def build_usb(tmp, stock, rootfs, payload, blank_sha, target_serial):
    host = IMAGE_DIR.parent / "host/bin"
    offset, length, *_ = inspect(stock)
    esp = tmp / "esp.vfat"
    with stock.open("rb") as src, esp.open("xb") as dst:
        src.seek(offset)
        for i in range(0, length, 1024 * 1024):
            dst.write(src.read(min(length - i, 1024 * 1024)))
    overlay = b"".join((
        newc_entry("nasfloe-test", b"", 0o40755, 1),
        newc_entry("nasfloe-test/init", (ROOT / "tests/guest-install.sh").read_bytes(), 0o100755, 2),
        newc_entry("TRAILER!!!", b"", 0, 3),
    ))
    initrd = tmp / "rootfs.cpio.gz"
    shutil.copyfile(rootfs, initrd)
    with initrd.open("ab") as dst:
        dst.write(gzip.compress(overlay, mtime=0))
    grub = tmp / "grub.cfg"
    grub.write_text(
        "serial --unit=0 --speed=115200\nterminal_input serial\nterminal_output serial\n"
        "set default=0\nset timeout=0\nmenuentry 'Nasfloe QEMU USB installer' {\n"
        " linux /bzImage console=ttyS0,115200n8 rdinit=/nasfloe-test/init nf_install=usb"
        f" nf_target={target_serial} nf_media={checksum(payload).hex()} nf_zero={blank_sha.hex()}"
        f" nf_sectors={payload.stat().st_size // 512}\n initrd /rootfs.cpio.gz\n}}\n"
    )
    subprocess.run([host / "grub-script-check", grub], check=True)
    for src, dest in ((grub, "::/EFI/BOOT/grub.cfg"), (initrd, "::/rootfs.cpio.gz")):
        subprocess.run([host / "mcopy", "-o", "-i", esp, src, dest], check=True)
    config = tmp / "usb.cfg"
    config.write_text("""
image usb.img {
    hdimage { partition-table-type = "gpt" }
    partition esp {
        image = "esp.vfat"
        partition-type-uuid = U
        offset = 1M
    }
    partition payload {
        image = "payload.img"
        partition-type-uuid = L
    }
}
""")
    (tmp / "root").mkdir()
    (tmp / "output").mkdir()
    subprocess.run([host / "genimage", "--config", config, "--inputpath", tmp,
                    "--outputpath", tmp / "output", "--tmppath", tmp / "stage",
                    "--rootpath", tmp / "root"], check=True)
    return tmp / "output/usb.img"


def confirmation_reply(line, mode, serial, sectors):
    match = re.fullmatch(
        rb"NASFLOE_USB_CONFIRM INSTALL (nf-t-[0-9a-f]{12}) "
        rb"([0-9]+:[0-9]+)@([1-9][0-9]*) ([1-9][0-9]*)", line,
    )
    if not match or match[1].decode() != serial or int(match[4]) != sectors:
        raise ValueError("USB prompt does not describe the expected fixture target")
    device, seq = match[2].decode(), int(match[3])
    if mode == "wrong-serial":
        serial = "nf-install-preserve"
    elif mode == "stale":
        seq += 1
    elif mode == "cancel":
        return b"CANCEL"
    elif mode == "cancel-occupied":
        return b""
    elif mode not in ("approve", "occupied"):
        raise ValueError("unexpected USB confirmation prompt")
    return f"INSTALL {serial} {device}@{seq} {sectors}".encode()


def console_run(cmd, mode, serial, sectors, marker, logpath):
    log = bytearray()
    sent = False
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(proc.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline and len(log) < 4 * 1024 * 1024:
                if not ready.select(1):
                    continue
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                log.extend(chunk)
                if not sent:
                    prompts = re.findall(rb"^NASFLOE_USB_CONFIRM[^\r\n]*\r?\n", log, re.M)
                    if prompts:
                        answer = confirmation_reply(prompts[0].rstrip(b"\r\n"), mode, serial, sectors)
                        proc.stdin.write(answer + b"\n")
                        proc.stdin.flush()
                        sent = True
        if proc.wait(timeout=2) or sent != (mode != "duplicate"):
            raise RuntimeError(f"USB installer did not complete: {logpath}")
        markers = [line for line in log.splitlines() if line.startswith(b"NASFLOE_INSTALL_")]
        if markers != [marker]:
            raise RuntimeError(f"unexpected USB installer result: {logpath}")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdin.close()
        proc.stdout.close()
        logpath.write_bytes(log)


def check_usb(qemu, ram, stock, rootfs, code, vars_template, larger, *, native=None):
    inputs = [stock, rootfs, code, vars_template.resolve()]
    if native is not None:
        if larger:
            raise ValueError("native SMB test requires a same-size target")
        inputs.append(native)
    for path in inputs:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("USB fixture inputs must be regular files")
    logdir = IMAGE_DIR.parent / "test-logs"
    logdir.mkdir(exist_ok=True)
    profile = "native-smb-" if native is not None else ("larger-" if larger else "")
    label = f"install-usb-{profile}{ram}MiB"
    with tempfile.TemporaryDirectory(prefix="nasfloe-install-usb-", dir="/tmp") as scratch:
        tmp = Path(scratch)
        source_sha = checksum(stock)
        payload = tmp / "payload.img"
        source = expand_fixture(stock, tmp / "gpt", IMAGE_DIR.parent / "host/bin/genimage") if larger else stock
        if native is not None:
            source = native
        image_sha = checksum(source)
        validate = inspect_native if native is not None else inspect
        layout = validate(source) if native is not None else None
        shutil.copyfile(source, payload)
        target, guard, occupied = (tmp / name for name in ("target.img", "guard.img", "occupied.img"))
        for path, tail in ((target, b""), (guard, b"preserve me"), (occupied, b"retain me")):
            with path.open("xb") as dst:
                dst.truncate(payload.stat().st_size)
                dst.seek(payload.stat().st_size - len(tail))
                dst.write(tail)
        blank_sha, guard_sha, occupied_sha, installed_sha = map(checksum, (target, guard, occupied, payload))
        target_serial = "nf-t-" + secrets.token_hex(6)
        sectors = payload.stat().st_size // 512
        usb = build_usb(tmp, stock, rootfs, payload, blank_sha, target_serial)
        usb_sha = checksum(usb)
        for mode, disk, marker, expected in (
            ("cancel", target, b"NASFLOE_INSTALL_CANCELLED", blank_sha),
            ("cancel-occupied", occupied, b"NASFLOE_INSTALL_CANCELLED", occupied_sha),
            ("wrong-serial", target, b"NASFLOE_INSTALL_CANCELLED", blank_sha),
            ("stale", target, b"NASFLOE_INSTALL_CANCELLED", blank_sha),
            ("duplicate", target, b"NASFLOE_INSTALL_AMBIGUOUS_TARGET", blank_sha),
            ("occupied", occupied, b"NASFLOE_INSTALL_OCCUPIED_REJECTED", occupied_sha),
            ("approve", target, b"NASFLOE_INSTALL_COPIED", installed_sha),
        ):
            variables = tmp / f"{mode}.fd"
            shutil.copyfile(vars_template, variables)
            cmd = [
                qemu, "-machine", "q35,accel=tcg", "-m", str(ram), "-smp", "2",
                "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
                "-nic", "none", "-no-reboot",
                "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
                "-drive", f"if=pflash,format=raw,unit=1,file={variables}",
                "-drive", f"if=none,id=usb,format=raw,readonly=on,file={usb}",
                "-device", "qemu-xhci,id=xhci",
                "-device", "usb-storage,bus=xhci.0,drive=usb,bootindex=1",
            ]
            drives = [("preserve", guard, "nf-install-preserve"), ("target", disk, target_serial)]
            if mode == "duplicate":
                drives.append(("duplicate", occupied, target_serial))
            for role, path, serial in drives:
                cmd += ["-drive", f"if=none,id={role},format=raw,cache=directsync,file={path}",
                        "-device", f"virtio-blk-pci,drive={role},serial={serial}"]
            try:
                console_run(cmd, mode, target_serial, sectors, marker, logdir / f"{label}-{mode}.log")
            finally:
                expected_hashes = {target: blank_sha, occupied: occupied_sha, guard: guard_sha,
                                   usb: usb_sha, disk: expected}
                for path, wanted in expected_hashes.items():
                    if checksum(path) != wanted:
                        raise RuntimeError(f"unexpected disk contents in {path.name} during {mode}")
        if (checksum(stock) != source_sha or checksum(source) != image_sha
                or checksum(payload) != image_sha or validate(target) != (layout or validate(payload))):
            raise RuntimeError("source or installed GPT/partition contents changed")
        if native is not None:
            part_uuid = layout[1][1][2]
            verify_disk_boot(
                qemu, ram, target, code, vars_template, label=label + "-target",
                expected=(f"root=PARTUUID={part_uuid}".encode(), b"rootflags=noload",
                          b"Mounted root (ext4 filesystem) readonly"),
                forbidden=(b" r/w.", b"Read-only file system"),
                init_marker=b"Run /sbin/init as init process",
                boot_marker=b"nasfloe_boot=native-disk",
            )
        else:
            verify_disk_boot(qemu, ram, target, code, vars_template, label=label + "-target")
        print(f"USB INSTALL FIXTURE PASS ram={ram}MiB target_sha256={installed_sha.hex()}")
