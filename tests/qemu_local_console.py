#!/usr/bin/env python3
"""Boot the unmodified preview image and exercise a virtual USB keyboard and VGA."""
import argparse
import json
import os
import re
import shutil
import selectors
import subprocess
import tempfile
import time
from pathlib import Path

from qemu_raid1 import IMAGE_DIR
from qemu_uefi import checksum


def wait_for(predicate, message, timeout=45):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise RuntimeError(message)
        time.sleep(0.1)


def exercise(child, scratch, logs, stem, trace, duplicate):
    with selectors.DefaultSelector() as sel:
        sel.register(child.stdout, selectors.EVENT_READ)
        pending = bytearray()

        def response():
            limit = time.monotonic() + 5
            while b"\n" not in pending:
                if not sel.select(max(0, limit - time.monotonic())):
                    raise RuntimeError("QMP response timeout")
                data = os.read(child.stdout.fileno(), 65536)
                if not data:
                    raise RuntimeError("QMP closed")
                pending.extend(data)
                if len(pending) > 1024 * 1024:
                    raise RuntimeError("oversize QMP response")
            newline = pending.index(b"\n")
            packet = json.loads(pending[:newline])
            del pending[:newline + 1]
            return packet

        assert "QMP" in response()

        def qmp(command, **arguments):
            child.stdin.write(json.dumps({"execute": command, "arguments": arguments}).encode() + b"\r\n")
            child.stdin.flush()
            while True:
                data = response()
                if "event" in data:
                    continue
                if "return" not in data:
                    raise RuntimeError(f"{command}: {data}")
                return data["return"]

        def key(code):
            qmp("send-key", keys=[{"type": "qcode", "data": code}], **{"hold-time": 100})
            time.sleep(0.2)

        def pixels(stage):
            path = scratch / f"{stage}.ppm"
            qmp("screendump", filename=str(path))
            data = path.read_bytes()
            header = re.match(rb"P6\s+(\d+)\s+(\d+)\s+255\n", data)
            assert header, "invalid VGA capture"
            width, height = map(int, header.groups())
            buffer = data[header.end():]
            assert len(buffer) == width * height * 3
            # The preview banner includes cyan; reject black/dummy/serial-only screens.
            cyan = sum(r < 100 and g >= 100 and b >= 100
                       for r, g, b in zip(buffer[::3], buffer[1::3], buffer[2::3]))
            assert cyan > 40, f"no colored preview banner in {stage}"
            shutil.copyfile(path, logs / f"{stem}-{stage}.ppm")
            return width, height, buffer

        qmp("qmp_capabilities")
        ready = b"NASFLOE_LOCAL_PREVIEW_READY"
        scanned = b"NASFLOE_LOCAL_PREVIEW_SCANNED"
        wait_for(lambda: ready in trace(), "preview did not initialize")
        before = pixels("ready")
        assert scanned not in trace()
        key("a")
        key("ret")
        time.sleep(0.5)
        assert scanned not in trace(), "nonempty line triggered scan"
        assert pixels("ignored-key") == before
        loader = "Loader partition ID: 39175c7f-ba95-448f-af96-45ab79699f11"
        unverified = "Boot disk not verified. Partition IDs can be duplicated."
        retry = "Disk protection scan unavailable or changed. Press Enter to retry."
        source = r"^sda +65  Protected: partitions$"
        companion = r"^vda +65  Protected: partitions$" if duplicate else r"^vda +32  Unassessed$"

        def scan():
            before_count = trace().count(scanned)
            key("ret")
            wait_for(lambda: trace().count(scanned) == before_count + 1,
                     "USB Enter did not trigger scan", 5)
            report = trace().split(ready, 1)[1].split(scanned)[-2]
            return report.decode(errors="replace").replace("\r", "")

        def complete_scan():
            # Kernel USB/storage discovery may race the first Enter. A scan
            # must fail closed or give a read-only snapshot, never clearance.
            for _ in range(12):
                report = scan()
                if retry in report:
                    assert "Observed status" not in report
                else:
                    assert loader in report and unverified in report, report
                    assert "Unassessed does not mean empty or safe to erase." in report
                    if re.search(source, report, re.M) and re.search(companion, report, re.M):
                        return
                time.sleep(0.5)
            raise RuntimeError("disk scan did not stabilize")

        complete_scan()
        after = pixels("scanned")
        assert before[:2] == after[:2]
        assert before[2] != after[2], "scan did not change the graphical output"
        complete_scan()
        assert b"nasfloe login:" not in trace()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ovmf-code", required=True, type=Path)
    cli.add_argument("--ovmf-vars", required=True, type=Path)
    cli.add_argument("--ram", default=256, type=int, choices=(128, 256, 512))
    cli.add_argument("--duplicate", action="store_true", help="attach a second image with the same GPT IDs")
    args = cli.parse_args()
    image = IMAGE_DIR / "nasfloe-x86_64-uefi-local-console.img"
    qemu = shutil.which(os.environ.get("QEMU", "qemu-system-x86_64"))
    if not qemu or not all(p.is_file() for p in (image, args.ovmf_code, args.ovmf_vars)):
        cli.error("need QEMU, built --local-console image, and OVMF code and vars")
    if "," in str(args.ovmf_code.resolve()):
        cli.error("OVMF code path cannot contain a comma")
    logs = IMAGE_DIR.parent / "test-logs"
    logs.mkdir(exist_ok=True)
    stem = f"local-console-{args.ram}MiB" + ("-duplicate" if args.duplicate else "")
    with tempfile.TemporaryDirectory(prefix="nasfloe-local-console-", dir="/tmp") as scratch:
        tmp = Path(scratch)
        boot, data, vars_fd = (tmp / name for name in ("boot.img", "data.img", "vars.fd"))
        shutil.copyfile(image, boot)
        shutil.copyfile(args.ovmf_vars, vars_fd)
        if args.duplicate:
            shutil.copyfile(image, data)
        else:
            with data.open("xb") as sentinel:
                sentinel.write(b"nasfloe unrelated virtual data")
                sentinel.truncate(32 * 1024 * 1024)
        before = {disk: checksum(disk) for disk in (boot, data)}
        serial = logs / f"{stem}.serial.log"
        serial.unlink(missing_ok=True)
        command = [
            qemu, "-machine", "q35,accel=tcg,i8042=off", "-m", str(args.ram),
            "-nodefaults", "-display", "none", "-device", "VGA,romfile=",
            "-monitor", "none", "-qmp", "stdio",
            "-nic", "none", "-no-reboot", "-serial", f"file:{serial}",
            "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={args.ovmf_code.resolve()}",
            "-drive", f"if=pflash,format=raw,unit=1,file={vars_fd}",
            "-device", "qemu-xhci,id=xhci", "-device", "usb-kbd,bus=xhci.0",
            "-drive", f"if=none,id=boot,format=raw,file={boot}",
            "-device", "usb-storage,bus=xhci.0,drive=boot,bootindex=1",
            "-drive", f"if=none,id=data,format=raw,file={data}",
            "-device", "virtio-blk-pci,drive=data",
        ]
        with (logs / f"{stem}.qemu.log").open("wb") as log:
            child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)
            try:
                exercise(child, tmp, logs, stem, lambda: serial.read_bytes() if serial.exists() else b"", args.duplicate)
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                child.stdin.close()
                child.stdout.close()
                assert all(checksum(disk) == digest for disk, digest in before.items()), "virtual disk changed"
    print(f"LOCAL CONSOLE PASS: {args.ram} MiB, VGA + USB Enter, both disk images unchanged")


if __name__ == "__main__":
    main()
