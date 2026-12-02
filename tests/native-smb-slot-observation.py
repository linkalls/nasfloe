#!/usr/bin/env python3
"""Check the read-only slot observer against temporary metadata fixtures."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{data}\n")


def main():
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
            for name, value in {"partition": i, "start": start, "size": size, "dev": f"8:{i}"}.items():
                write(part / name, value)
            (part / "holders").mkdir()
            link = root / f"sys/dev/block/8:{i}"
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(part)

        def check(label, visible):
            status = subprocess.check_output(["sh", script], text=True, timeout=10).splitlines()
            expected = ["inactive_slot_observation=B", "inactive_slot_capacity_bytes=102400"]
            if not visible:
                expected = ["inactive_slot_observation=unverified"]
            if "update_apply=unavailable" not in status or [
                line for line in status if line.startswith("inactive_slot_")
            ] != expected:
                raise RuntimeError(f"{label}: unexpected status {status!r}")
            print(f"{label}: OK")

        check("adjacent sibling extents", True)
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


if __name__ == "__main__":
    main()
