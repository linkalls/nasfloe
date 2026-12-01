"""Private USB boot fixture used by qemu_install.py --usb."""
import gzip
import os
from pathlib import Path
import selectors
import shutil
import stat
import subprocess
import tempfile
import time

from fixture_gpt import expand_fixture, inspect
from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry
from qemu_uefi import checksum, verify_disk_boot


def build_usb(tmp, stock, rootfs, payload, blank_sha):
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
        f" nf_media={checksum(payload).hex()} nf_zero={blank_sha.hex()}"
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


def console_run(cmd, answer, marker, logpath):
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
                if not sent and (b"\nNASFLOE_USB_CONFIRM\r\n" in log or
                                 b"\nNASFLOE_USB_CONFIRM\n" in log):
                    proc.stdin.write(answer + b"\n")
                    proc.stdin.flush()
                    sent = True
        if proc.wait(timeout=2) or not sent:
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


def check_usb(qemu, ram, stock, rootfs, code, vars_template, larger):
    for path in (stock, rootfs, code, vars_template.resolve()):
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("USB fixture inputs must be regular files")
    logdir = IMAGE_DIR.parent / "test-logs"
    logdir.mkdir(exist_ok=True)
    label = f"install-usb-{'larger-' if larger else ''}{ram}MiB"
    with tempfile.TemporaryDirectory(prefix="nasfloe-install-usb-", dir="/tmp") as scratch:
        tmp = Path(scratch)
        source_sha = checksum(stock)
        payload = tmp / "payload.img"
        source = expand_fixture(stock, tmp / "gpt", IMAGE_DIR.parent / "host/bin/genimage") if larger else stock
        shutil.copyfile(source, payload)
        target, guard, occupied = (tmp / name for name in ("target.img", "guard.img", "occupied.img"))
        for path, tail in ((target, b""), (guard, b"preserve me"), (occupied, b"retain me")):
            with path.open("xb") as dst:
                dst.truncate(payload.stat().st_size)
                dst.seek(payload.stat().st_size - len(tail))
                dst.write(tail)
        blank_sha, guard_sha, occupied_sha, installed_sha = map(checksum, (target, guard, occupied, payload))
        usb = build_usb(tmp, stock, rootfs, payload, blank_sha)
        usb_sha = checksum(usb)
        for mode, disk, answer, marker, expected in (
            ("cancel", target, b"CANCEL", b"NASFLOE_INSTALL_CANCELLED", blank_sha),
            ("cancel-occupied", occupied, b"", b"NASFLOE_INSTALL_CANCELLED", occupied_sha),
            ("occupied", occupied, b"INSTALL nf-install-target", b"NASFLOE_INSTALL_OCCUPIED_REJECTED", occupied_sha),
            ("approve", target, b"INSTALL nf-install-target", b"NASFLOE_INSTALL_COPIED", installed_sha),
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
            for role, path in (("preserve", guard), ("target", disk)):
                cmd += ["-drive", f"if=none,id={role},format=raw,cache=directsync,file={path}",
                        "-device", f"virtio-blk-pci,drive={role},serial=nf-install-{role}"]
            console_run(cmd, answer, marker, logdir / f"{label}-{mode}.log")
            if checksum(disk) != expected or checksum(guard) != guard_sha or checksum(usb) != usb_sha:
                raise RuntimeError(f"unexpected USB fixture disk writes during {mode}")
        if checksum(stock) != source_sha or inspect(target) != inspect(payload):
            raise RuntimeError("source or installed GPT/ESP changed")
        verify_disk_boot(qemu, ram, target, code, vars_template, label=label + "-target")
        print(f"USB INSTALL FIXTURE PASS ram={ram}MiB target_sha256={installed_sha.hex()}")
