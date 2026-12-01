#!/usr/bin/env python3
"""Exercise the native server and client on a connected Unix socketpair."""
import argparse
import gzip
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile

from qemu_raid1 import ROOT, newc_entry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", type=Path, help="native profile Buildroot images directory")
    parser.add_argument("--ram", type=int, choices=(128, 256, 512), default=512,
                        help="RAM per guest in MiB")
    args = parser.parse_args()
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    kernel = args.images / "bzImage"
    rootfs = args.images / "rootfs.cpio.gz"
    if not qemu or not kernel.is_file() or not rootfs.is_file():
        parser.error("need QEMU and native bzImage/rootfs.cpio.gz")
    hook = (ROOT / "tests/native-smb-guest.sh").read_bytes()
    auth = f"username = nasfsmb\npassword = {secrets.token_hex(32)}\n".encode()
    overlay = (newc_entry("etc/init.d/S99native-smb-test", hook, 0o100755, 1)
               + newc_entry("native-smb.auth", auth, 0o100600, 2)
               + newc_entry("TRAILER!!!", b"", 0, 3))
    logs = args.images.parent / "test-logs" / f"native-smb-{args.ram}MiB"
    logs.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="native-smb-", dir=args.images.parent) as tmp:
        initrd = Path(tmp) / "initrd.gz"
        with initrd.open("xb") as out, rootfs.open("rb") as base:
            shutil.copyfileobj(base, out)
            out.write(gzip.compress(overlay, mtime=0))

        def command(role, fd, mac):
            return [qemu, "-machine", "q35,accel=tcg", "-m", str(args.ram), "-smp", "2",
                    "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
                    "-no-reboot", "-device", "virtio-rng-pci", "-kernel", str(kernel), "-initrd", str(initrd), "-append",
                    f"console=ttyS0 panic=1 native_smb_role={role}", "-netdev",
                    f"stream,id=fixture,addr.type=fd,addr.str={fd}", "-device",
                    f"virtio-net-pci,netdev=fixture,mac=52:54:00:aa:00:{mac}"]

        a, b = socket.socketpair()
        server_log, client_log = (logs / f"native-smb-{name}.log" for name in ("server", "client"))
        with a, b, server_log.open("wb") as so, client_log.open("wb") as co:
            server = subprocess.Popen(command("server", a.fileno(), "01"), stdin=subprocess.DEVNULL,
                                      stdout=so, stderr=subprocess.STDOUT, pass_fds=(a.fileno(),))
            a.close()
            try:
                client = subprocess.run(command("client", b.fileno(), "02"), stdin=subprocess.DEVNULL,
                                        stdout=co, stderr=subprocess.STDOUT, timeout=240,
                                        pass_fds=(b.fileno(),))
                if client.returncode or server.poll() is not None:
                    raise SystemExit(f"QEMU exited unexpectedly; inspect {logs}")
            finally:
                server.terminate()
                server.wait(timeout=15)
        for path, marker in [(server_log, "NATIVE_SMB_LOOPBACK_OK"), (client_log, "NATIVE_SMB_CLIENT_OK")]:
            serial = path.read_text(errors="replace").splitlines()
            if serial.count(marker) != 1 or any("NATIVE_SMB_FAILED" in line for line in serial):
                raise SystemExit(f"guest checks failed; inspect {path}")
    print(f"Native SMB loopback and isolated client checks passed, {args.ram} MiB per guest")


if __name__ == "__main__":
    main()
