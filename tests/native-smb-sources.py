#!/usr/bin/env python3
"""Resolve the native SMB profile and verify its complete remote source cache offline."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def digest(path, algorithm):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, algorithm).hexdigest()


def resolve(source, output):
    make = ["make", "-s", "--no-print-directory", "-C", str(source),
            f"O={output}", f"BR2_EXTERNAL={ROOT / 'buildroot-external'}"]
    subprocess.run([*make, "native-smb_defconfig"], check=True)
    packages = json.loads(subprocess.check_output([*make, "show-info"]))
    if packages["samba4"]["version"] != "4.22.11":
        raise ValueError("unexpected Samba version")
    config = set((output / ".config").read_text().splitlines())
    required = {"BR2_TOOLCHAIN_EXTERNAL_BOOTLIN_X86_64_GLIBC_STABLE=y",
                "BR2_PACKAGE_NASFLOECTL=y", "BR2_DOWNLOAD_FORCE_CHECK_HASHES=y"}
    if not required <= config:
        raise ValueError("native profile settings missing")
    manifest = {}
    for name, package in packages.items():
        for download in package.get("downloads", []):
            if name == "nasfloectl" and download["uris"][0].startswith("local+"):
                continue
            filename = download["source"]
            archive = Path(package["dl_dir"]) / filename
            checks = manifest.setdefault(archive, set())
            for hash_file in package["hashes"]:
                for line in (source / hash_file).read_text().splitlines():
                    fields = line.partition("#")[0].split()
                    if (len(fields) == 3 and fields[2] == filename
                            and fields[0] in {"sha256", "sha384", "sha512"}):
                        checks.add((fields[0], fields[1]))
            if not checks:
                raise ValueError(f"missing strong digest for {archive}")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path, help="pinned Buildroot release tar.xz")
    parser.add_argument("downloads", type=Path, help="Buildroot download cache")
    args = parser.parse_args()
    pins = dict(line.split("=", 1) for line in
                (ROOT / "scripts/versions.env").read_text().splitlines() if line and not line.startswith("#"))
    if digest(args.release, "sha256") != pins["BUILDROOT_SHA256"]:
        parser.exit(1, "Buildroot archive digest mismatch\n")
    with tempfile.TemporaryDirectory(prefix="native-smb-") as tmp:
        subprocess.run(["tar", "-xf", args.release, "-C", tmp], check=True)
        source = Path(tmp) / ("buildroot-" + pins["BUILDROOT_VERSION"])
        manifest = resolve(source, Path(tmp) / "out")
    verified = 0
    for relative, checks in sorted(manifest.items()):
        path = args.downloads / relative
        if not path.is_file():
            print(f"MISSING {relative}")
        elif any(digest(path, algo) != expected for algo, expected in checks):
            print(f"MISMATCH {relative}")
        else:
            verified += 1
    print(f"Verified {verified}/{len(manifest)} remote source archives")
    return int(verified != len(manifest))


if __name__ == "__main__":
    raise SystemExit(main())
