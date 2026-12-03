#!/usr/bin/env python3
"""Check normal, locked, readonly UEFI boots in isolated guests."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import tempfile
import time


def digest(path):
    with path.open("rb") as blob:
        return hashlib.file_digest(blob, "sha256").hexdigest()


class StageQMP:
    """Request only QMP negotiation and statistics over the child VM's stdio."""
    def __init__(self, proc):
        self.proc = proc
        self.buffer = bytearray()
        if "QMP" not in self.read():
            raise RuntimeError("missing QMP greeting")
        self.request("qmp_capabilities")

    def read(self):
        deadline = time.monotonic() + 5
        with selectors.DefaultSelector() as sel:
            sel.register(self.proc.stdout, selectors.EVENT_READ)
            while (end := self.buffer.find(b"\n")) < 0:
                if not sel.select(timeout=max(0, deadline - time.monotonic())):
                    raise RuntimeError("timed out reading QMP")
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if not chunk:
                    raise RuntimeError("QMP closed before reply")
                self.buffer.extend(chunk)
                if len(self.buffer) > 1024**2:
                    raise RuntimeError("QMP response too large")
        result = json.loads(self.buffer[:end])
        del self.buffer[:end+1]
        return result

    def request(self, command):
        self.proc.stdin.write(json.dumps({"execute": command, "id": command}).encode() + b"\n")
        self.proc.stdin.flush()
        for _ in range(128):
            response = self.read()
            if response.get("id") == command:
                return response["return"]
        raise RuntimeError(f"missing QMP response: {command}")

    def write_stats(self):
        result = self.request("query-blockstats")
        drive = [entry for entry in result if entry.get("device") == "system"]
        if len(drive) != 1:
            raise RuntimeError("ambiguous QMP system drive")
        stats = drive[0]["stats"]
        if stats["failed_wr_operations"] != 0:
            raise RuntimeError("QEMU reported a failed block write")
        return stats["wr_bytes"], stats["wr_highest_offset"]


def interrupt_raw_stage(proc, serial, log, start, offset, payload_bytes):
    qmp = StageQMP(proc)
    if qmp.write_stats() != (0, 0):
        raise RuntimeError("write stats not zero at startup")
    deadline = time.monotonic() + 150
    with serial.open("rb") as stream:
        while time.monotonic() < deadline and proc.poll() is None:
            log.extend(stream.read(65536))
            if len(log) > 4 * 1024**2 or b"nasfloe login:" in log:
                raise RuntimeError("did not interrupt the trusted stage before login")
            if start + b"\r\n" in log:
                written, highest = qmp.write_stats()
                if written and not offset < highest < offset + payload_bytes // 2:
                    raise RuntimeError("block writes escaped the intended first-half window")
                if written >= payload_bytes // 2:
                    raise RuntimeError("missed the intended mid-write window")
                if written >= 8 * 1024**2:
                    proc.kill()
                    proc.wait(timeout=5)
                    log.extend(stream.read(65536))
                    return written, highest
            time.sleep(0.1)
    raise RuntimeError("never reached the intended stage write window")


def verify_partial_stage(image, disk, offset, payload):
    """Distinguish a real incomplete stage from a no-op or a complete stage."""
    if (offset < 0 or offset % 512 or not payload or len(payload) % 512
            or offset + len(payload) > image.stat().st_size
            or image.stat().st_size != disk.stat().st_size):
        raise RuntimeError("invalid partial-stage fixture extent")
    old_sectors = new_sectors = 0
    cursor = 0
    with image.open("rb") as original, disk.open("rb") as actual:
        while old := original.read(1024 * 1024):
            found = actual.read(len(old))
            i = max(0, min(len(old), offset - cursor))
            j = max(0, min(len(old), offset + len(payload) - cursor))
            if old[:i] != found[:i] or old[j:] != found[j:]:
                raise RuntimeError("interruption changed bytes outside the inactive slot")
            if i < j:
                expected = payload[cursor + i - offset:cursor + j - offset]
                for k in range(i, j, 512):
                    before, after = old[k:k+512], found[k:k+512]
                    new = expected[k-i:k-i+512]
                    if after == before == new:
                        continue
                    if after == new:
                        new_sectors += 1
                    elif after == before:
                        old_sectors += 1
                    else:
                        raise RuntimeError("unexpected sector data inside inactive slot")
            cursor += len(old)
    if not old_sectors or not new_sectors:
        raise RuntimeError("inactive slot did not contain both old and new differing sectors")
    return old_sectors, new_sectors


def boot(qemu, image, code, variables, memory, bus, observer, state_check=None, state_decoy=None, slot=None, partuuid=None, no_boot=False, *, fixture_change=None, fixture_media=None, fixture_log=None, after_power_cut=None, fixture_retry=None, after_verified=None, cut_block_write=False, readonly_system=False):
    with tempfile.TemporaryDirectory(prefix="nasfloe-stock-") as temp:
        disk = Path(temp) / "image.img"
        var = Path(temp) / "vars.fd"
        shutil.copyfile(image, disk)
        shutil.copyfile(variables, var)
        before = digest(disk)
        if fixture_media is not None and (
                not observer or slot not in ("A", "B") or state_check != "mounted"
                or no_boot or not fixture_log):
            raise ValueError("read-only fixture media requires an observed native boot and serial result")
        if fixture_change is not None and (
                not observer or slot not in ("A", "B") or state_check != "mounted"
                or no_boot or not fixture_log):
            raise ValueError("guest transaction requires an instrumented A/B boot and expected serial result")
        if fixture_change is not None and slot == "B":
            from fixture_gpt import inspect_native_ab

            _, parts = inspect_native_ab(image)
            if (not fixture_media or (after_power_cut is not None and not cut_block_write)
                    or partuuid != parts[3][2] or fixture_change[0] != parts[1][0]
                    or len(fixture_change[1]) != parts[1][1]):
                raise ValueError("reverse fixture must replace precisely the verified inactive A extent")
        if readonly_system and fixture_change is not None:
            raise ValueError("a read-only system disk cannot exercise staging")
        if after_power_cut is not None and (fixture_change is None or fixture_media is None):
            raise ValueError("power cut requires an expected write and read-only input")
        if cut_block_write and (after_power_cut is None or fixture_change is None
                or len(fixture_change[1]) < 16 * 1024**2):
            raise ValueError("partial block cut requires a large expected write and callback")
        if fixture_retry is not None and (fixture_retry not in ("valid", "invalid")
                or after_power_cut is not None or fixture_media is None):
            raise ValueError("retry requires a supported mode, read-only payload and no requested cut")
        if after_verified is not None and (after_power_cut is not None or no_boot
                or not observer or slot not in ("A", "B") or state_check != "mounted" or not fixture_log):
            raise ValueError("verified continuation requires a completed observed A/B boot")
        serial_log = Path(temp) / "stage-serial.log"
        system_drive = f"if=none,id=system,format=raw,file={disk}"
        if readonly_system:
            system_drive += ",readonly=on"
        if cut_block_write:
            system_drive += ",cache=writethrough,bps_wr=4194304,bps_wr_max=4194304"
        args = [
            qemu, "-machine", "q35,accel=tcg", "-m", str(memory),
            "-nodefaults", "-display", "none", "-serial",
            f"file:{serial_log}" if cut_block_write else "stdio",
            "-monitor", "none", "-nic", "none", "-no-reboot",
            "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
            "-drive", f"if=pflash,format=raw,unit=1,file={var}",
            "-drive", system_drive,
            "-device", "virtio-rng-pci",
        ]
        if cut_block_write:
            serial_log.touch()
            args += ["-qmp", "stdio"]
        if bus == "sata":
            args += ["-device", "ich9-ahci,id=sata", "-device",
                     "ide-hd,drive=system,bus=sata.0,bootindex=1"]
        else:
            args += ["-device", "virtio-blk-pci,drive=system,bootindex=1"]
        if state_decoy is not None:
            decoy = Path(temp) / "decoy.img"
            shutil.copyfile(state_decoy, decoy)
            decoy_before = digest(decoy)
            args += ["-drive", f"if=none,id=decoy,format=raw,file={decoy}",
                     "-device", "virtio-blk-pci,drive=decoy,bootindex=2"]
        if fixture_media is not None:
            media = Path(temp) / "payload.img"
            shutil.copyfile(fixture_media, media)
            media_hash = digest(media)
            serial = {None: "NASFLOE_TEST_PAYLOAD", "valid": "NASFLOE_TEST_RETRY",
                      "invalid": "NASFLOE_TEST_BAD"}[fixture_retry]
            args += ["-drive", f"if=none,id=payload,format=raw,readonly=on,file={media}",
                     "-device", f"virtio-blk-pci,drive=payload,serial={serial}"]
        log = bytearray()
        state = 0
        cut = False
        written = highest = None
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as proc:
            try:
                if cut_block_write:
                    try:
                        written, highest = interrupt_raw_stage(
                            proc, serial_log, log, fixture_log,
                            fixture_change[0], len(fixture_change[1]))
                        cut = True
                    except Exception:
                        print(log.decode("utf-8", errors="replace"))
                        raise
                else:
                    with selectors.DefaultSelector() as sel:
                        sel.register(proc.stdout, selectors.EVENT_READ)
                        until = time.monotonic() + (150 if fixture_change and len(fixture_change[1]) > 1024**2 else 75)
                        while time.monotonic() < until:
                            if not sel.select(timeout=1):
                                continue
                            chunk = os.read(proc.stdout.fileno(), 65536)
                            if not chunk:
                                break
                            log.extend(chunk)
                            if len(log) > 4 * 1024 * 1024 or b"Failed to boot both default and fallback entries" in log:
                                break
                            if no_boot and b"Nasfloe native A/B: no bootable kernel on the boot disk" in log:
                                break
                            if after_power_cut is not None and fixture_log + b"\r\n" in log:
                                proc.kill()
                                proc.wait(timeout=5)
                                cut = True
                                break
                            if state == 0 and b"nasfloe login:" in log:
                                proc.stdin.write(b"root\r")
                                proc.stdin.flush()
                                state = 1
                            if state == 1 and b"Password:" in log:
                                proc.stdin.write(b"nasfloe-invalid-fixture-password\r")
                                proc.stdin.flush()
                                state = 2
                            if state == 2 and log.count(b"nasfloe login:") >= 2:
                                state = 3
                                break
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
        print(log.decode("utf-8", errors="replace"))
        if no_boot:
            if (b"Nasfloe native A/B: no bootable kernel on the boot disk" not in log
                    or b"Linux version" in log or state != 0):
                raise SystemExit("Two unavailable slots did not fail closed in GRUB")
            if before != digest(disk) or before != digest(image):
                raise SystemExit("Loader changed a system image")
            if state_decoy is not None and (digest(decoy) != decoy_before or digest(state_decoy) != decoy_before):
                raise SystemExit("Loader changed an unrelated disk")
            print(f"UEFI_NATIVE_AB_NO_BOOT_OK sha256={before}")
            return
        expected = [b"nasfloe_boot=native-disk", b"root=PARTUUID=",
                    b"rootflags=noload", b"Mounted root (ext4 filesystem) readonly",
                    b"Run /sbin/init as init process"]
        if observer:
            expected += [b"NASFLOE_STOCK_OK", b"MemAvailable:"]
        if slot is not None:
            expected += [f"nasfloe_slot={slot} root=PARTUUID={partuuid}".encode(),
                         f"NASFLOE_NATIVE_AB_OK slot={slot}".encode()]
        if state_check == "mounted":
            expected += [b"Nasfloe state: mounted readonly", b"NASFLOE_STATE_READONLY_OK"]
        if state_check == "mounted-stock":
            expected += [b"Nasfloe state: mounted readonly"]
        rejection = {"mismatch": b"state UUID or type mismatch",
                     "missing": b"no sibling state partition",
                     "duplicate": b"ambiguous boot argument",
                     "slot-mismatch": b"unexpected root partition"}
        if state_check in rejection:
            expected += [b"Nasfloe state: unavailable (" + rejection[state_check] + b")",
                         b"NASFLOE_STATE_ABSENT_OK"]
        forbidden = [b"NASFLOE_NATIVE_AB_FAILED", b"NASFLOE_STATE_FAILED",b"NASFLOE_STOCK_FAILED", b" r/w.", b"Read-only file system",
                     b"Kernel panic", b"can't mount"]
        if state_check not in ("mounted", "mounted-stock"):
            forbidden.append(b"Nasfloe state: mounted readonly")
        if not observer:
            forbidden.append(b"NASFLOE_STOCK_OK")
        denied = b"login: bad salt" in log or b"Login incorrect" in log
        outcome = (cut and state == 0) if after_power_cut is not None else (state == 3 and denied)
        if not outcome or not all(item in log for item in expected) or any(
            item in log for item in forbidden
        ):
            raise SystemExit("Normal readonly boot check failed")
        if fixture_change is None:
            if before != digest(disk):
                raise SystemExit("Boot changed a system image")
        elif cut_block_write:
            offset, payload = fixture_change
            old_sectors, new_sectors = verify_partial_stage(image, disk, offset, payload)
            print(f"UEFI_NATIVE_PARTIAL_STAGE_OK qmp_bytes={written} qmp_highest_offset={highest} "
                  f"old_differing_sectors={old_sectors} new_differing_sectors={new_sectors}",
                  flush=True)
        else:
            offset, marker = fixture_change
            # Compare every byte after applying the expected write range to
            # the input copy; reject a no-op or any collateral modification.
            with image.open("rb") as original, disk.open("rb") as actual:
                cursor = 0
                chunk_size = 1024 * 1024
                while expected_bytes := original.read(chunk_size):
                    start = max(cursor, offset)
                    end = min(cursor + len(expected_bytes), offset + len(marker))
                    if start < end:
                        i, j = start - cursor, end - cursor
                        expected_bytes = expected_bytes[:i] + marker[start - offset:end - offset] + expected_bytes[j:]
                    if actual.read(len(expected_bytes)) != expected_bytes:
                        raise SystemExit(f"Unexpected fixture write in chunk at {cursor}")
                    cursor += len(expected_bytes)
                if actual.read(1) or offset < 0 or offset + len(marker) > cursor:
                    raise SystemExit("Fixture extent or disk size changed")
            if before == digest(disk):
                raise SystemExit("Expected guest write was not observed")
            print(f"UEFI_NATIVE_HELD_WRITE_OK offset={offset} bytes={len(marker)} sha256={digest(disk)}")
        if fixture_log is not None and fixture_log not in log:
            raise SystemExit("Missing expected test result from the guest")
        if fixture_media is not None and (digest(media) != media_hash or digest(fixture_media) != media_hash):
            raise SystemExit("Boot changed the read-only candidate medium")
        if before != digest(image):
            raise SystemExit("Boot changed the source image")
        if state_decoy is not None and (digest(decoy) != decoy_before or digest(state_decoy) != decoy_before):
            raise SystemExit("Boot changed an unrelated disk")
        if after_power_cut is not None:
            if any(done in log for done in (b"NASFLOE_NATIVE_SIGNED_GUEST_COPY_OK",
                                            b"NASFLOE_RAUC_NATIVE_STAGE_OK")):
                raise SystemExit("Writer reported completion before the power cut")
            after_power_cut(disk, var)
            print(f"UEFI_NATIVE_POWER_CUT_RECOVERED {bus} {memory}MiB sha256={digest(disk)}")
            return
        print(f"UEFI_STOCK_OK {bus} {memory}MiB observer={observer} sha256={before}")
        if after_verified is not None:
            after_verified(disk, var)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("--ovmf-code", required=True, type=Path)
    parser.add_argument("--ovmf-vars", required=True, type=Path)
    parser.add_argument("--ram", type=int, choices=(128, 256, 512), default=256)
    parser.add_argument("--bus", choices=("sata", "virtio"), default="sata")
    parser.add_argument("--observer", action="store_true")
    parser.add_argument("--state-check", choices=("mounted", "mismatch", "missing", "duplicate", "slot-mismatch"))
    parser.add_argument("--state-decoy", type=Path)
    parser.add_argument("--slot", choices=("A", "B"))
    parser.add_argument("--partuuid")
    parser.add_argument("--no-boot", action="store_true")
    cfg = parser.parse_args()
    if bool(cfg.slot) != bool(cfg.partuuid) or (cfg.slot and not cfg.observer):
        parser.error("--slot and --partuuid must be supplied with --observer")
    if cfg.no_boot and (cfg.observer or cfg.state_check):
        parser.error("--no-boot cannot be combined with interactive or state checks")
    boot(os.environ.get("QEMU", "qemu-system-x86_64"), cfg.image.resolve(),
         cfg.ovmf_code.resolve(), cfg.ovmf_vars.resolve(), cfg.ram, cfg.bus, cfg.observer, cfg.state_check,
         cfg.state_decoy.resolve() if cfg.state_decoy is not None else None,
         cfg.slot, cfg.partuuid, cfg.no_boot)


if __name__ == "__main__":
    main()
