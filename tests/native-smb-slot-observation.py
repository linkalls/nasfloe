#!/usr/bin/env python3
"""Check the read-only slot observer against temporary metadata fixtures."""

import argparse
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{data}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shell", nargs="+", default=["sh"])
    shell = parser.parse_args().shell
    # Redirect a copy to a disposable view of kernel metadata. There is
    # deliberately no path override in the shipped entry point.
    repo = Path(__file__).resolve().parents[1]
    src = (repo / "buildroot-external/board/native-smb/update-status").read_text()
    with TemporaryDirectory() as temp:
        root = Path(temp)
        for path in ("sys", "proc", "etc", "usr"):
            src = src.replace(f"/{path}/", f"{root / path}/")
        script = root / "status"
        script.write_text(src)
        disk = root / "sys/devices/virtual/block/mock"
        write(disk / "dev", "8:0")
        write(disk / "size", "1000")
        write(disk / "ro", "0")
        disk_link = root / "sys/dev/block/8:0"
        disk_link.parent.mkdir(parents=True)
        disk_link.symlink_to(disk)
        diskseq = disk / "diskseq"
        write(diskseq, "42")
        write(root / "proc/cmdline", "nasfloe_slot=A")
        write(root / "etc/nasfloe-image-slot", "A")
        mounts = (
            "4 1 8:2 / / ro - ext4 /dev/mock2 ro\n"
            "5 4 8:3 / /run/nasfloe-state ro - ext4 /dev/mock3 ro"
        )
        mountinfo = root / "proc/self/mountinfo"
        write(mountinfo, mounts)
        for i, start, size in ((1, 50, 50), (2, 100, 200), (3, 300, 100), (4, 400, 200), (5, 600, 100)):
            part = disk / f"mock{i}"
            for name, value in {"partition": i, "start": start, "size": size, "dev": f"8:{i}", "ro": 0}.items():
                write(part / name, value)
            (part / "holders").mkdir()
            link = root / f"sys/dev/block/8:{i}"
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(part)

        start = disk / "mock4/start"
        # The stub supplies verifier output, not a signed input. The real
        # cryptographic integration is exercised separately in QEMU.
        verifier = root / "usr/bin/nasfloe-update-verify"
        verifier.parent.mkdir(parents=True, exist_ok=True)
        verifier.write_text(f"""#!/bin/sh
case "$1" in
    --installed-policy-status) exit 1 ;;
    --observe-swap) [ "$2:$3" = "8:4:8:0" ]; exit $? ;;
    --installed) ;;
    *) exit 2 ;;
esac
case "$2" in
    invalid) exit 1 ;;
    malformed) size=010 ;;
    race) printf '401\\n' > "{start}"; printf '601\\n' > "{disk / 'mock5/start'}"; size=102400 ;;
    disk-replaced) printf '43\\n' > "{diskseq}"; size=102400 ;;
    root-remounted) sed 's/^4 1 /40 1 /' "{mountinfo}" > "{mountinfo}.next"; mv "{mountinfo}.next" "{mountinfo}"; size=102400 ;;
    state-remounted) sed 's/^5 4 /50 4 /' "{mountinfo}" > "{mountinfo}.next"; mv "{mountinfo}.next" "{mountinfo}"; size=102400 ;;
    *) size=$2 ;;
esac
printf 'candidate_bytes=verified\\nrelease=2\\nsize=%s\\nupdate_apply=unavailable\\n' "$size"
""")
        verifier.chmod(0o755)

        def check(label, visible):
            status = subprocess.check_output([*shell, script], text=True, timeout=10).splitlines()
            expected = ["inactive_slot_observation=B", "inactive_slot_capacity_bytes=102400"]
            if not visible:
                expected = ["inactive_slot_observation=unverified"]
            if status.count("settings_compatibility=unknown") != 1 or "update_apply=unavailable" not in status or [
                line for line in status if line.startswith("inactive_slot_")
            ] != expected:
                raise RuntimeError(f"{label}: unexpected status {status!r}")
            print(f"{label}: OK")

        check("adjacent sibling extents", True)
        diskseq.unlink()
        check("missing disk sequence", False)
        write(diskseq, "042")
        check("noncanonical disk sequence", False)
        write(diskseq, "18446744073709551615")
        check("disk sequence reaches unsigned 64-bit range", True)
        write(diskseq, "42")
        start = disk / "mock4/start"
        for value, label in (
            ("399", "one sector overlap on left"),
            ("401", "one sector overlap on right"),
            ("801", "past disk end"),
            ("0400", "noncanonical decimal"),
        ):
            write(start, value)
            check(label, False)
        write(start, "400")
        check("restored extent", True)
        write(mountinfo, mounts + "\n6 4 8:4 / /fixture ro - ext4 /dev/mock4 ro")
        check("alternate mounted", False)
        write(mountinfo, mounts)
        check("alternate unmounted", True)
        holder = disk / "mock4/holders/mockdm"
        holder.symlink_to(disk / "mock5")
        check("kernel holder", False)
        holder.unlink()
        check("holder removed", True)

        def fit(label, size, code, result):
            proc = subprocess.run([*shell, script, "--candidate", size, "sig", "payload"],
                                  capture_output=True, text=True, timeout=10)
            fields = proc.stdout.splitlines()
            if (proc.returncode != code or
                [line for line in fields if line.startswith("candidate_fit=")] != [f"candidate_fit={result}"] or
                "update_apply=unavailable" not in fields or
                fields.count("settings_compatibility=unknown") != 1 or
                (result == "unverified" and any(x.startswith("verified_candidate_size_bytes=") for x in fields))):
                raise RuntimeError(f"{label}: {proc.returncode}: {fields}, {proc.stderr}")
            print(f"{label}: OK")

        fit("exact capacity", "102400", 0, "within_observed_capacity")
        fit("one byte over capacity", "102401", 1, "too_large")
        fit("malformed verifier output", "malformed", 1, "unverified")
        fit("verifier rejects candidate", "invalid", 1, "unverified")
        fit("disk sequence changes with identical extents", "disk-replaced", 1, "unverified")
        write(diskseq, "42")
        fit("root mount replaced with same device", "root-remounted", 1, "unverified")
        write(mountinfo, mounts)
        fit("state mount replaced with same device", "state-remounted", 1, "unverified")
        write(mountinfo, mounts)
        fit("extent changes while verifying", "race", 1, "unverified")
        write(start, "400")
        write(mountinfo, mounts + "\n6 4 8:4 / /fixture ro - ext4 /dev/mock4 ro")
        fit("mounted target blocks comparison", "102400", 1, "unverified")


if __name__ == "__main__":
    main()
