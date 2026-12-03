#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Test offline RAUC bundle creation and verification using ordinary files."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rauc", default="rauc", help="RAUC host executable")
    parser.add_argument("--openssl", default="openssl", help="OpenSSL host executable")
    args = parser.parse_args()
    binaries = [shutil.which(name) for name in (args.rauc, args.openssl)]
    if not all(binaries):
        parser.error("RAUC and OpenSSL executables are required")
    rauc, openssl = (str(Path(binary).resolve()) for binary in binaries)
    with tempfile.TemporaryDirectory(prefix="nasfloe-rauc-") as tmp:
        work = Path(tmp)
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "LD_LIBRARY_PATH")}
        env.update(HOME=tmp, LC_ALL="C")

        def run(*cmd, reject=None):
            result = subprocess.run(cmd, env=env, cwd=work, text=True, timeout=50,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if reject is None:
                if result.returncode != 0:
                    raise RuntimeError(f"{cmd!r}\n{result.stdout}")
            elif result.returncode <= 0 or reject not in result.stdout.lower():
                raise RuntimeError(f"Unexpected rejection result: {cmd!r}\n{result.stdout}")
            return result.stdout

        print(run(rauc, "--version").strip(), flush=True)
        for label in ("trusted", "unrelated"):
            run(openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-days", "2", "-subj", f"/CN=Nasfloe temporary {label}",
                "-keyout", f"{label}.key", "-out", f"{label}.pem")
        contents = work / "contents"
        contents.mkdir()
        payload = hashlib.shake_256(b"Nasfloe RAUC lab test payload").digest(128 * 1024)
        (contents / "payload.img").write_bytes(payload)
        (contents / "manifest.raucm").write_text(
            "[update]\ncompatible=nasfloe-qemu-rauc-lab\nversion=1\n"
            "[bundle]\nformat=verity\n[image.rootfs]\nfilename=payload.img\n",
            encoding="ascii")
        run(rauc, "bundle", "--cert", "trusted.pem", "--key", "trusted.key",
            "contents", "good.raucb")
        run(rauc, "--keyring", "trusted.pem", "extract", "good.raucb", "good")
        if (work / "good/payload.img").read_bytes() != payload:
            raise RuntimeError("Verified payload changed")
        print("Trust and exact payload: passed", flush=True)
        run(rauc, "--keyring", "unrelated.pem", "extract", "good.raucb", "wrong",
            reject="signature verification failed")
        bundle = bytearray((work / "good.raucb").read_bytes())
        if bundle[:4] != b"hsqs" or len(bundle) <= 8192:
            raise RuntimeError("Expected SquashFS-backed test bundle")
        bundle[4096] ^= 1
        (work / "tampered.raucb").write_bytes(bundle)
        run(rauc, "--keyring", "trusted.pem", "extract", "tampered.raucb", "tampered",
            reject="bundle payload is corrupted")
        for label in ("wrong", "tampered"):
            if (work / label / "payload.img").exists():
                raise RuntimeError(f"Rejected bundle exposed a payload: {label}")
        print("Untrusted key and changed payload: rejected", flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    main()
