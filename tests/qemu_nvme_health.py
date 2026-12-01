#!/usr/bin/env python3
"""Check the CLI against a disposable QEMU NVMe controller."""
import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from qemu_raid1 import IMAGE_DIR, ROOT, newc_entry

SERIAL = "nasfloe-nvme-fixture"


def check_report(trace: str) -> None:
    def value(prefix: str) -> str:
        values = [line.removeprefix(prefix) for line in trace.splitlines() if line.startswith(prefix)]
        if len(values) != 1:
            raise RuntimeError(f"expected exactly one {prefix.strip()} record")
        return values[0]

    report = json.loads(value("NASFLOE_NVME_JSON "))
    major, minor = map(int, value("NASFLOE_NVME_DEV ").split(":"))
    if (report["schema"] != 1 or report["read_only_api"] is not True
            or report["mutations_authorized"] is not False
            or report["scope"] != "nvm_subsystem"
            or report["controller"] != {"name": "nvme0", "serial": SERIAL, "major": major, "minor": minor}):
        raise RuntimeError(f"unexpected controller report: {report}")
    smart = report["smart"]
    if (smart["critical_warning"] != 0 or smart["percentage_used"] != 0
            or not 0 < smart["composite_temperature_kelvin"] <= 65535
            or not 0 <= smart["available_spare_threshold_percent"] <= smart["available_spare_percent"] <= 100
            or smart["media_errors"] != "0"):
        raise RuntimeError(f"unexpected QEMU SMART values: {smart}")
    for key in ("power_on_hours", "unsafe_shutdowns", "media_errors", "error_log_entries"):
        if not re.fullmatch(r"[0-9]+", smart[key]):
            raise RuntimeError(f"invalid counter for {key}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", type=Path, default=IMAGE_DIR / "bzImage")
    parser.add_argument("--initrd", type=Path, default=IMAGE_DIR / "rootfs.cpio.gz")
    args = parser.parse_args()
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    if not qemu:
        parser.error("QEMU not found")
    for artifact in (args.kernel, args.initrd):
        if not artifact.exists() or not stat.S_ISREG(artifact.lstat().st_mode):
            parser.error(f"expected a regular boot artifact at {artifact}")

    hook = b"".join((
        newc_entry("nasfloe-test", b"", 0o40755, 1),
        newc_entry("nasfloe-test/nvme-health", (ROOT / "tests/guest-nvme-health.sh").read_bytes(), 0o100755, 2),
        newc_entry("TRAILER!!!", b"", 0, 3),
    ))
    with tempfile.TemporaryDirectory(prefix="nasfloe-nvme-") as scratch:
        tmp = Path(scratch)
        initrd = tmp / "rootfs.cpio.gz"
        with initrd.open("xb") as dst, args.initrd.open("rb") as src:
            shutil.copyfileobj(src, dst)
            dst.write(gzip.compress(hook, mtime=0))
        fixture = tmp / "namespace.img"
        with fixture.open("xb") as disk:
            disk.truncate(8 * 1024 * 1024)
        expected_digest = hashlib.sha256(fixture.read_bytes()).digest()
        backend = json.dumps({
            "driver": "raw", "node-name": "fixture",
            "file": {"driver": "file", "filename": str(fixture)},
        })
        result = subprocess.run([
            qemu, "-machine", "q35,accel=tcg", "-m", "256",
            "-nodefaults", "-display", "none", "-serial", "stdio", "-monitor", "none",
            "-nic", "none", "-no-reboot", "-kernel", str(args.kernel), "-initrd", str(initrd),
            "-append", "console=ttyS0 rdinit=/nasfloe-test/nvme-health panic=-1",
            "-blockdev", backend, "-device", f"nvme,drive=fixture,serial={SERIAL}",
        ], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        if hashlib.sha256(fixture.read_bytes()).digest() != expected_digest:
            raise RuntimeError("the emulated namespace contents changed")
    logs = IMAGE_DIR.parent / "test-logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / "nvme-health-256MiB.log"
    trace = result.stdout.decode("utf-8", errors="replace")
    log.write_text(trace)
    if result.returncode or trace.splitlines().count("NASFLOE_NVME_OK") != 1 or "NASFLOE_NVME_FAILED" in trace:
        raise RuntimeError(f"NVMe fixture did not complete: {log}")
    check_report(trace)
    print(f"QEMU NVMe SMART report and rejection checks passed: {log}")


if __name__ == "__main__":
    main()
