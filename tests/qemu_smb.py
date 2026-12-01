#!/usr/bin/env python3
"""Check Debian Samba SMB3 permissions across two isolated QEMU boots."""

import argparse
import gzip
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import tempfile
from pathlib import Path

from qemu_raid1 import ROOT, newc_entry


def extract_packages(packages: Path, root: Path) -> Path:
    archives = sorted(packages.glob("*.deb"))
    if not archives:
        raise RuntimeError(f"no Debian packages in {packages}; see docs/smb-validation.md")
    root.mkdir()
    for archive in archives:
        subprocess.run(["dpkg-deb", "-x", archive, root], check=True)
    kernels = list((root / "boot").glob("vmlinuz-*"))
    if len(kernels) != 1:
        raise RuntimeError("expected exactly one Debian kernel")
    for name in ("bin", "sbin", "lib", "lib64"):
        (root / name).symlink_to(f"usr/{name}")
    return kernels[0]


def host_command(root: Path, executable: str) -> list[str]:
    lib = root / "usr/lib/x86_64-linux-gnu"
    return [str(lib / "ld-linux-x86-64.so.2"), "--library-path", str(lib),
            str(root / executable)]


def select_modules(root: Path, version: str, remote: bool) -> None:
    subprocess.run([*host_command(root, "usr/sbin/depmod"),
                    "-b", root, version], check=True)
    base = root / "usr/lib/modules" / version
    dependencies = dict(line.split(":", 1)
                        for line in (base / "modules.dep").read_text().splitlines())
    required = {"virtio_pci", "virtio_blk", "crc32c_generic", "ext4"}
    if remote:
        required.add("virtio_net")
    pending = [path for path in dependencies
               if Path(path).name.split(".ko", 1)[0] in required]
    builtins = {Path(path).stem for path in (base / "modules.builtin").read_text().splitlines()}
    loadable = {Path(path).name.split(".ko", 1)[0] for path in pending}
    if required - (loadable | builtins):
        raise RuntimeError("Debian kernel is missing fixture modules")
    keep = set()
    while pending:
        path = pending.pop()
        if path not in keep:
            keep.add(path)
            pending.extend(dependencies[path].split())
    for path in (base / "kernel").rglob("*.ko*"):
        if path.relative_to(base).as_posix() not in keep:
            path.unlink()


def make_initrd(root: Path, initrd: Path) -> None:
    hook = root / "nasfloe-test"
    hook.mkdir()
    for name in ("guest-smb.sh", "smb-fixture.conf"):
        shutil.copyfile(ROOT / "tests" / name, hook / name)
    (hook / "guest-smb.sh").chmod(0o755)
    for role in ("reader", "writer"):
        auth = hook / f"{role}.auth"
        auth.touch(mode=0o600)
        auth.write_text(f"username = {role}\npassword = {secrets.token_hex(24)}\n")

    # Keep the guest independent of the host-side emulator and firmware.
    entries = {
        "bin", "lib", "lib64", "sbin", "etc", "etc/mke2fs.conf",
        "nasfloe-test", "usr", "usr/bin", "usr/sbin", "usr/lib",
        "usr/lib64", "usr/lib/modules", "usr/lib/x86_64-linux-gnu",
        "usr/bin/busybox", "usr/bin/kmod", "usr/bin/smbclient", "usr/bin/smbpasswd",
        "usr/sbin/mke2fs", "usr/sbin/modprobe", "usr/sbin/smbd",
    }
    trees = ("nasfloe-test/", "usr/lib64/", "usr/lib/modules/", "usr/lib/x86_64-linux-gnu/")
    with gzip.open(initrd, "wb", compresslevel=1) as output:
        for inode, path in enumerate(sorted(root.rglob("*")), 1):
            name = path.relative_to(root).as_posix()
            if name not in entries and not name.startswith(trees):
                continue
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                data = os.fsencode(os.readlink(path))
            elif stat.S_ISREG(mode):
                data = path.read_bytes()
            elif stat.S_ISDIR(mode):
                data = b""
            else:
                raise RuntimeError(f"unexpected file type in package: {name}")
            output.write(newc_entry(name, data, mode & ~0o7000, inode))
        output.write(newc_entry("TRAILER!!!", b"", 0, 0))


def command_for(root: Path, kernel: Path, initrd: Path, disk: Path | None,
                phase: str, role: str, link: socket.socket | None = None) -> list[str]:
    command = [
        *host_command(root, "usr/bin/qemu-system-x86_64"),
        "-machine", "q35,accel=tcg", "-m", "512", "-smp", "2",
        "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
        "-no-reboot", "-L", str(root / "usr/share/qemu"),
        "-bios", str(root / "usr/share/seabios/bios-256k.bin"),
        "-kernel", str(kernel), "-initrd", str(initrd), "-append",
        f"console=ttyS0 rdinit=/nasfloe-test/guest-smb.sh nasfloe_smb_phase={phase} "
        f"nasfloe_smb_role={role}",
    ]
    if link is None:
        command.extend(["-nic", "none"])
    else:
        mac = "52:54:00:aa:00:01" if role == "server" else "52:54:00:aa:00:02"
        command.extend(["-netdev", f"stream,id=fixture-net,addr.type=fd,addr.str={link.fileno()}",
                        "-device", f"virtio-net-pci,netdev=fixture-net,mac={mac}"])
    if disk is not None:
        command.extend(["-blockdev", json.dumps({
            "driver": "raw", "node-name": "fixture",
            "file": {"driver": "file", "filename": str(disk)},
        }), "-device", "virtio-blk-pci,drive=fixture,serial=nasfloe-smb-fixture"])
    return command


def check_log(log: Path, phase: str, returncode: int) -> str:
    serial = log.read_text(errors="replace")
    matches = re.findall(rf"^NASFLOE_SMB_OK {phase} ([a-f0-9]{{64}})$",
                         serial, re.MULTILINE)
    if returncode or len(matches) != 1 or "NASFLOE_SMB_FAILED" in serial:
        raise RuntimeError(f"SMB fixture {phase} failed (QEMU exit {returncode}); see {log}")
    return matches[0]


def boot(root: Path, kernel: Path, initrd: Path, disk: Path, phase: str,
         logs: Path, remote: bool) -> str:
    if not remote:
        log = logs / f"smb-{phase}.log"
        with log.open("wb") as output:
            qemu = subprocess.run(command_for(root, kernel, initrd, disk, phase, "loopback"),
                                  stdout=output, stderr=subprocess.STDOUT, timeout=180)
        return check_log(log, phase, qemu.returncode)

    # Connected AF_UNIX stream descriptors, not TCP sockets or a bridge.
    # No host IP, listener, port-forward, tap device, DHCP or internet route.
    server_log = logs / f"smb-remote-{phase}-server.log"
    client_log = logs / f"smb-remote-{phase}-client.log"
    server_link, client_link = socket.socketpair()
    with server_link, client_link, server_log.open("wb") as so, client_log.open("wb") as co:
        with subprocess.Popen(command_for(root, kernel, initrd, disk, phase, "server", server_link),
                              stdin=subprocess.PIPE, stdout=so, stderr=subprocess.STDOUT,
                              pass_fds=(server_link.fileno(),)) as server:
            server_link.close()
            try:
                client = subprocess.run(
                    command_for(root, kernel, initrd, None, phase, "client", client_link),
                    stdin=subprocess.DEVNULL, stdout=co, stderr=subprocess.STDOUT,
                    pass_fds=(client_link.fileno(),), timeout=150,
                )
                client_link.close()
                client_sha = check_log(client_log, phase, client.returncode)
                server.communicate(b"fixture-finished\n", timeout=30)
                server_sha = check_log(server_log, phase, server.returncode)
                if client_sha != server_sha:
                    raise RuntimeError(f"remote SMB checksum mismatch in {phase}")
                return server_sha
            finally:
                if server.poll() is None:
                    server.kill()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", type=Path,
                        default=ROOT / ".cache/smb-fixture/archives",
                        help="directory of authenticated Debian fixture packages")
    parser.add_argument("--remote-client", action="store_true",
                        help="connect two QEMU guests through a private socket pair")
    args = parser.parse_args()
    out = ROOT / "out"
    logs = out / "test-logs"
    logs.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="smb-", dir=out) as scratch:
        tmp = Path(scratch)
        root = tmp / "root"
        kernel = extract_packages(args.packages, root)
        select_modules(root, kernel.name.removeprefix("vmlinuz-"), args.remote_client)
        initrd = tmp / "initramfs.gz"
        make_initrd(root, initrd)
        disk = tmp / "state.img"
        with disk.open("xb") as image:
            image.truncate(64 * 1024 * 1024)
        initial = boot(root, kernel, initrd, disk, "seed", logs, args.remote_client)
        reboot = boot(root, kernel, initrd, disk, "verify", logs, args.remote_client)
        if initial != reboot:
            raise RuntimeError("SMB payload checksum changed after reboot")
    mode = "remote" if args.remote_client else "loopback"
    print(f"SMB3.1.1 FIXTURE PASS mode={mode} payload_sha256={reboot}")


if __name__ == "__main__":
    main()
