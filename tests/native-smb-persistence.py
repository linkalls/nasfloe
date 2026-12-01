#!/usr/bin/env python3
"""Verify data and Samba account persistence between clean boots of native guests."""
import argparse
import gzip
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile

from qemu_raid1 import ROOT, newc_entry


def run_pair(qemu, kernel, initrd, disk, logs, phase, expected_hash, ram, system=None):
    def command(role, fd, mac):
        cmd = [qemu, "-machine", "q35,accel=tcg", "-m", str(ram), "-smp", "2",
               "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
               "-no-reboot", "-device", "virtio-rng-pci", "-kernel", str(kernel),
               "-append", f"console=ttyS0 panic=1 nasfsmb_test={role}-{phase}" + (
                   " root=/dev/vda ro rootfstype=ext4 init=/boot-test nasfsmb_disk_root=1" if system else ""
               ),
               "-netdev", f"stream,id=fixture,addr.type=fd,addr.str={fd}",
               "-device", f"virtio-net-pci,netdev=fixture,mac=52:54:00:ab:00:{mac}"]
        if system:
            cmd += ["-drive", f"if=none,id=system,readonly=on,format=raw,file={system}",
                    "-device", "virtio-blk-pci,drive=system"]
        else:
            cmd += ["-initrd", str(initrd)]
        if role == "server":
            cmd += ["-drive", f"if=none,id=volume,format=raw,file={disk}",
                    "-device", "virtio-blk-pci,drive=volume,serial=nasfloe-smb-test"]
        return cmd

    log = {role: logs / f"native-smb-persistence-{phase}-{role}.log"
           for role in ("server", "client")}
    a, b = socket.socketpair()
    with a, b, log["server"].open("wb") as so, log["client"].open("wb") as co:
        with subprocess.Popen(command("server", a.fileno(), "01"), stdin=subprocess.DEVNULL,
                              stdout=so, stderr=subprocess.STDOUT,
                              pass_fds=(a.fileno(),)) as server:
            a.close()
            try:
                c = subprocess.run(command("client", b.fileno(), "02"), stdin=subprocess.DEVNULL,
                                   stdout=co, stderr=subprocess.STDOUT,
                                   timeout=210, pass_fds=(b.fileno(),))
                if c.returncode or server.wait(timeout=45):
                    raise SystemExit(f"QEMU failed; inspect {logs}")
            finally:
                if server.poll() is None:
                    server.kill()
                    server.wait(timeout=15)
    for role, path in log.items():
        lines = path.read_text(errors="replace").splitlines()
        checksums = [line.split()[1] for line in lines if line.startswith("NASFSMB_PERSIST_SHA ")]
        if checksums != [expected_hash] or lines.count(f"NASFSMB_PERSIST_OK {role} {phase}") != 1 or any(
                "NASFSMB_PERSIST_FAILED" in line for line in lines):
            raise SystemExit(f"guest check failed; inspect {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", type=Path)
    parser.add_argument("--ram", type=int, choices=(128, 256, 512), default=512,
                        help="RAM per guest in MiB")
    parser.add_argument("--disk-root", action="store_true",
                        help="boot disposable copy of the generated ext4 system without initramfs")
    args = parser.parse_args()
    images = args.images.resolve()
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    mkfs = shutil.which("mkfs.ext4")
    kernel, rootfs = images / "bzImage", images / "rootfs.cpio.gz"
    if args.disk_root:
        rootfs = images / "rootfs.ext4"
        debugfs = shutil.which("debugfs")
        if not debugfs:
            parser.error("disk-root test needs debugfs")
    if not (qemu and mkfs and kernel.is_file() and rootfs.is_file()):
        parser.error("need native kernel, selected root filesystem, mkfs.ext4 and QEMU")
    hook = (ROOT / "tests/native-smb-persistence.sh").read_bytes()
    files = [("etc/init.d/S99nasfsmb-persistence", hook, 0o100755, 1)]
    for number, user in enumerate(("nasfsmb", "nasfwriter"), 2):
        auth = f"username = {user}\npassword = {secrets.token_hex(32)}\n".encode()
        files.append((f"nasfsmb-{user}.auth", auth, 0o100600, number))
    payload = secrets.token_bytes(65536)
    expected_hash = hashlib.sha256(payload).hexdigest()
    files.append(("nasfsmb-data", payload, 0o100644, 4))
    overlay = b"".join(newc_entry(*row) for row in files) + newc_entry("TRAILER!!!", b"", 0, 5)
    profile = "native-smb-disk" if args.disk_root else "native-smb"
    logs = images.parent / "test-logs" / f"{profile}-{args.ram}MiB"
    logs.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nasfsmb-persist-", dir=images.parent) as path:
        initrd, disk = Path(path) / "initrd.gz", Path(path) / "data.ext4"
        system = None
        if args.disk_root:
            system = Path(path) / "system.ext4"
            shutil.copyfile(rootfs, system)
            helper = (ROOT / "tests/native-smb-disk-test-init.sh").read_bytes()
            entries = files + [("boot-test", helper, 0o100755, 5)]
            commands = ["mkdir /data", "set_inode_field /data mode 040755"]
            for name, content, mode, number in entries:
                source = f"fixture-{number}"
                (Path(path) / source).write_bytes(content)
                commands.extend([f"write {source} /{name}", f"set_inode_field /{name} mode 0{mode:o}"])
            (Path(path) / "debugfs.cmd").write_text("\n".join(commands) + "\n")
            edit = subprocess.run([debugfs, "-w", "-f", "debugfs.cmd", "system.ext4"],
                                  cwd=path, check=True, capture_output=True, text=True)
            if any(term in edit.stderr.lower() for term in ("not found", "not a directory", "error")):
                raise SystemExit(edit.stderr)
            with system.open("rb") as source:
                system_hash = hashlib.file_digest(source, "sha256").hexdigest()
        else:
            with initrd.open("xb") as out, rootfs.open("rb") as base:
                shutil.copyfileobj(base, out)
                out.write(gzip.compress(overlay, mtime=0))
        with disk.open("xb") as out:
            out.truncate(96 * 1024 * 1024)
        subprocess.run([mkfs, "-Fq", "-L", "NASFSMBTEST", str(disk)], check=True)
        for phase in ("seed", "verify"):
            run_pair(qemu, kernel, initrd, disk, logs, phase, expected_hash, args.ram, system)
        if system:
            with system.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != system_hash:
                    raise SystemExit("read-only system disk was modified")
    print(f"Native SMB3 persistence passed through two isolated cold boots, "
          f"{args.ram} MiB per guest: {expected_hash}")


if __name__ == "__main__":
    main()
