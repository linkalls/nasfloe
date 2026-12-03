"""Native signed-stage rollback test; never opens a device or production disk."""
import hashlib
import mmap
import os
import selectors
import shutil
import stat
import subprocess
import time
from pathlib import Path

from fixture_gpt import inspect_native_ab

PANIC = b"Kernel panic - not syncing: Attempted to kill init!"
LOGIN = b"nasfloe login:"
PRIOR = b"NASFLOE_NATIVE_TRIAL_PRIOR"
TRIAL = b"NASFLOE_NATIVE_TRIAL_CONSUMED"
ENV_PATH = "::EFI/BOOT/grubenv"


def digest(path):
    with path.open("rb") as raw:
        return hashlib.file_digest(raw, "sha256").hexdigest()


def boot(command, required, forbidden, final, once=()):
    log = bytearray()
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as vm:
        try:
            deadline = time.monotonic() + 65
            with selectors.DefaultSelector() as selector:
                selector.register(vm.stdout, selectors.EVENT_READ)
                while time.monotonic() < deadline and len(log) < 4 * 1024**2:
                    if not selector.select(timeout=1):
                        continue
                    chunk = os.read(vm.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    log.extend(chunk)
                    if final in log:
                        break
        finally:
            if vm.poll() is None:
                # Cut power after the observed failure or successful login.
                vm.kill()
            vm.wait(timeout=5)

    cursor = 0
    for marker in required:
        found = log.find(marker, cursor)
        if found < 0:
            raise RuntimeError(f"Missing ordered marker {marker!r}:\n{log.decode(errors='replace')}")
        cursor = found + len(marker)
    if any(marker in log for marker in forbidden) or any(log.count(marker) != 1 for marker in once):
        raise RuntimeError(f"Unexpected boot path:\n{log.decode(errors='replace')}")
    return log


def exercise_trial(root, stage, source, build, ovmf_code, ovmf_vars, state_uuid, ready_release=None, *, guest_ready=False, verify_counter=False, confirmation=None, once_only=False, bus="sata", memory=256, retry_ack=None, settings_migration=False,
                   fixture_media=None, prior_markers=(), qemu_binary=None, prior_slot="A", host_rauc=None):
    rauc_flags = host_rauc is not None
    if (bus not in ("sata", "virtio") or memory not in (128, 144, 160, 192, 256)
            or (once_only and (ready_release is None or guest_ready))
            or (retry_ack is not None and (not once_only or verify_counter))
            or (settings_migration and retry_ack is None)
            or (rauc_flags and (ready_release is not None or guest_ready or verify_counter
                               or confirmation is not None or once_only or retry_ack is not None
                               or settings_migration))
            or prior_slot not in ("A", "B")
            or (prior_slot == "B" and (ready_release is not None or guest_ready or verify_counter
                                      or confirmation is not None or once_only or retry_ack is not None
                                      or settings_migration))):
        raise ValueError("invalid disposable trial profile")
    # The harness constructs and owns every writable input.
    if not all(p.is_file() for p in (source, ovmf_code, ovmf_vars)):
        raise ValueError("expected regular disk image and firmware files")
    qemu = shutil.which(qemu_binary or os.environ.get("QEMU", "qemu-system-x86_64"))
    if qemu is None:
        raise RuntimeError("QEMU executable unavailable")
    if any("," in str(p) for p in (stage, ovmf_code, ovmf_vars)):
        raise ValueError("QEMU path arguments cannot contain commas")
    work = stage / "trial"
    work.mkdir()
    disk, variables = work / "disk.img", work / "vars.fd"
    shutil.copyfile(source, disk)
    shutil.copyfile(ovmf_vars, variables)
    baseline = digest(source)
    _, parts = inspect_native_ab(disk)
    esp_start, esp_length, _, _ = parts[0]
    a_uuid, b_uuid = (str(parts[i][2]) for i in (1, 3))
    esp = f"{disk}@@{esp_start}"
    host = build / "host/bin"
    modules, = build.glob("build/grub2-*/build-x86_64-efi/grub-core")
    config, efi = work / "grub.cfg", work / "BOOTX64.EFI"
    name = "native-smb-ab-rauc-trial.cfg" if rauc_flags else "native-smb-ab-trial.cfg"
    original = (root / "tests" / name).read_text()
    trial_slot = "B" if prior_slot == "A" else "A"
    geometry = {"A": ("2", a_uuid), "B": ("4", b_uuid)}
    template = original.replace("@STATE@", state_uuid)
    for label, selected in (("PRIOR", prior_slot), ("TRIAL", trial_slot)):
        part, uuid = geometry[selected]
        template = (template.replace(f"@{label}_PART@", part)
                    .replace(f"@{label}_UUID@", uuid).replace(f"@{label}_SLOT@", selected))

    def tool(*args):
        subprocess.run(args, check=True, timeout=20, env={**os.environ, "MTOOLS_SKIP_CHECK": "1"})

    def install_config(panic_seconds, *, init="init=/bin/false", trial_state=state_uuid,
                       promotion=""):
        config.write_text(template.replace("@PANIC@", str(panic_seconds))
                          .replace("@TRIAL_INIT@", init).replace("@TRIAL_STATE@", trial_state)
                          .replace("@PROMOTION@", promotion))
        tool(host / "grub-script-check", config)
        tool(host / "mcopy", "-o", "-i", esp, config, f"::EFI/BOOT/{config.name}")

    tool(host / "grub-mkimage", "-d", modules, "-O", "x86_64-efi", "-o", efi,
         "-p", "/EFI/BOOT", "boot", "linux", "fat", "part_gpt", "normal", "serial",
         "regexp", "ext2", "echo", "test", "loadenv")
    tool(host / "mcopy", "-o", "-i", esp, efi, f"::EFI/BOOT/{efi.name}")
    install_config(0)

    command = [
        qemu, "-machine", "q35,accel=tcg", "-m", str(memory), "-nodefaults",
        "-display", "none", "-serial", "stdio", "-monitor", "none", "-nic", "none",
        "-no-reboot", "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={ovmf_code}",
        "-drive", f"if=pflash,format=raw,unit=1,file={variables}",
        "-drive", f"if=none,id=system,format=raw,cache=writethrough,file={disk}",
    ]
    if bus == "sata":
        command += ["-device", "ich9-ahci,id=sata", "-device",
                    "ide-hd,drive=system,bus=sata.0,bootindex=1"]
    else:
        command += ["-device", "virtio-blk-pci,drive=system,bootindex=1"]
    if fixture_media is not None:
        if not fixture_media.is_file():
            raise ValueError("expected regular read-only trial fixture media")
        medium = work / "fixture-media.img"
        medium_hash = digest(fixture_media)
        shutil.copyfile(fixture_media, medium)
        command += [
            "-device", "virtio-rng-pci",
            "-drive", f"if=none,id=observer,format=raw,readonly=on,file={medium}",
            "-device", "virtio-blk-pci,drive=observer,serial=NASFLOE_TEST_PAYLOAD",
        ]
    a = f"nasfloe_slot=A root=PARTUUID={a_uuid}".encode()
    b = f"nasfloe_slot=B root=PARTUUID={b_uuid}".encode()
    prior, trial = (a, b) if prior_slot == "A" else (b, a)
    ro_root = b"Mounted root (ext4 filesystem) readonly"
    same_state = f"NASFLOE_NATIVE_STATE_UUID={state_uuid}".encode()

    a_counter = (b"NASFLOE_NATIVE_POLICY_COUNTER=1",) if verify_counter else ()

    def good_boot(label, floor=None, extra=()):
        markers = a_counter + prior_markers
        if floor is not None:
            if not verify_counter or floor not in (1, 2):
                raise ValueError("invalid fixture floor assertion")
            markers = (f"NASFLOE_NATIVE_TEST_FLOOR={floor} effective={floor}".encode(),) + markers
        forbidden = (TRIAL, trial, PANIC, b"NASFLOE_NATIVE_POLICY_COUNTER=2")
        if once_only:
            markers += (b"NASFLOE_NATIVE_SIGNED_GUEST_RECOVERY_NO_MEDIA",)
            forbidden += (b"NASFLOE_NATIVE_AB_FAILED", b"NASFLOE_STOCK_FAILED",
                          b"NASFLOE_STATE_FAILED")
        before = digest(disk)
        boot(command, (PRIOR, prior, ro_root, same_state) + extra + markers + (LOGIN,), forbidden, LOGIN)
        if digest(disk) != before:
            raise RuntimeError(f"{label} changed the disk")
        print(f"NASFLOE_NATIVE_TRIAL_{prior_slot}_OK {label}", flush=True)

    env = work / "grubenv"
    flag_name = f"{trial_slot}_TRY" if rauc_flags else "nasfloe_trial"
    consumed_value, armed_value = ("1", "0") if rauc_flags else ("0", "1")

    def no_safe_boot(label):
        marker = b"NASFLOE_NATIVE_RAUC_NO_SAFE_SLOT"
        before = digest(disk)
        boot(command, (marker,), (PRIOR, TRIAL, LOGIN, a, b), marker)
        if digest(disk) != before:
            raise RuntimeError(f"{label} changed the disk")
        print(f"NASFLOE_NATIVE_RAUC_NO_SAFE_SLOT_OK {label}", flush=True)

    def seed_env(*entries):
        tool(host / "grub-editenv", env, "set", *entries)
        tool(host / "mcopy", "-o", "-i", esp, env, ENV_PATH)

    def expect_flags(order, target_ok, target_try):
        lines = subprocess.check_output([host / "grub-editenv", env, "list"],
                                        text=True, timeout=20).splitlines()
        expected = [f"ORDER={order}", f"{prior_slot}_OK=1", f"{prior_slot}_TRY=0",
                    f"{trial_slot}_OK={target_ok}", f"{trial_slot}_TRY={target_try}"]
        if sorted(lines) != sorted(expected):
            raise RuntimeError(f"unexpected GRUB flags: {lines!r}")

    def unique_env_offset(mm, old):
        offset = mm.find(old)
        if (len(old) != 1024 or not esp_start <= offset <= esp_start + esp_length - len(old)
                or mm.find(old, offset + 1) != -1):
            raise RuntimeError("no unique contiguous environment block inside the ESP")
        return offset

    def expected_env_change(mm, offset, new):
        expected = hashlib.sha256()
        with memoryview(mm) as view:
            expected.update(view[:offset])
            expected.update(new)
            expected.update(view[offset + len(new):])
        return expected.hexdigest()

    def activate_rauc():
        # The staged bytes and prior boot were checked by the caller. RAUC sees
        # only fresh regular files here, never the VM image or host devices.
        before_order = f"{prior_slot} {trial_slot}"
        seed_env(f"ORDER={before_order}", f"{trial_slot}_OK=0", f"{trial_slot}_TRY=1")
        expect_flags(before_order, 0, 1)
        good_boot("before-rauc-activation")
        old = env.read_bytes()
        config_file = work / "system.conf"
        slots = {name: work / f"rootfs-{name}.raw" for name in ("A", "B")}
        for path in slots.values():
            path.touch(exist_ok=True)
        config_file.write_text(
            "[system]\ncompatible=nasfloe-host-grub-activation-test\nbootloader=grub\n"
            f"grubenv={env}\nstatusfile={work / 'slot-status.ini'}\n"
            + "".join(f"\n[slot.rootfs.{i}]\ndevice={path}\n"
                      f"type=raw\nbootname={name}\n"
                      for i, (name, path) in enumerate(slots.items())),
            encoding="utf-8",
        )
        before = digest(disk)
        command_env = {**os.environ, "PATH": f"{host}:{os.environ.get('PATH', '')}"}
        subprocess.run([host_rauc, "--conf", config_file, "status",
                        f"--override-boot-slot={prior_slot}", "mark-active", "other"],
                       check=True, timeout=20, env=command_env)
        expect_flags(f"{trial_slot} {prior_slot}", 1, 0)
        armed = env.read_bytes()
        if (len(armed) != 1024 or digest(disk) != before or any(p.stat().st_size for p in slots.values())):
            raise RuntimeError("RAUC activation changed something outside its fixture metadata")

        # In place on the harness-owned, unmounted regular-file clone only.
        # Keep FAT metadata, both root filesystems, GPT and shared state intact.
        fd = os.open(disk, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r+b", buffering=0) as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RuntimeError("expected a private regular-file disk clone")
            with mmap.mmap(fd, 0, access=mmap.ACCESS_READ) as mm:
                offset = unique_env_offset(mm, old)
                expected = expected_env_change(mm, offset, armed)
            stream.seek(offset)
            if stream.write(armed) != len(armed):
                raise RuntimeError("short fixture environment write")
            os.fsync(fd)
        tool(host / "mcopy", "-o", "-i", esp, ENV_PATH, work / "activated-env")
        if digest(disk) != expected or (work / "activated-env").read_bytes() != armed:
            raise RuntimeError("activated disk does not match exact RAUC output")
        print(f"NASFLOE_RAUC_MARK_ACTIVE_OK prior={prior_slot} trial={trial_slot}", flush=True)

    if rauc_flags:
        no_safe_boot("missing")
        tool(host / "grub-editenv", env, "create")
        seed_env("ORDER=invalid", f"{prior_slot}_OK=1", f"{prior_slot}_TRY=0",
                 f"{trial_slot}_OK=1", f"{trial_slot}_TRY=0")
        no_safe_boot("invalid-order")
        seed_env(f"ORDER={trial_slot} {prior_slot}", f"{trial_slot}_TRY=2")
        no_safe_boot("invalid-try-counter")
        seed_env(f"{prior_slot}_OK=0", f"{trial_slot}_OK=0", f"{trial_slot}_TRY=0")
        no_safe_boot("both-slots-bad")
        seed_env(f"{prior_slot}_OK=1", f"{trial_slot}_OK=0")
        good_boot("candidate-not-good")
        seed_env(f"ORDER={prior_slot} {trial_slot}", f"{trial_slot}_OK=1")
        good_boot("prior-first")
        seed_env(f"ORDER={trial_slot} {prior_slot}", f"{flag_name}={consumed_value}")
    else:
        good_boot("missing")
        tool(host / "grub-editenv", env, "create")
        seed_env("nasfloe_trial=invalid")
        good_boot("invalid")
        seed_env(f"{flag_name}={consumed_value}")
    consumed = env.read_bytes()
    good_boot("unarmed")

    def arm():
        if rauc_flags:
            activate_rauc()
        else:
            tool(host / "grub-editenv", env, "set", f"{flag_name}={armed_value}")
        armed = env.read_bytes()
        flag = f"{flag_name}={armed_value}\n".encode()
        after_try = armed.replace(flag, f"{flag_name}={consumed_value}\n".encode())
        if len(armed) != 1024 or armed.count(flag) != 1 or (not rauc_flags and consumed != after_try):
            raise RuntimeError("unexpected GRUB environment encoding")
        if not rauc_flags:
            tool(host / "mcopy", "-o", "-i", esp, env, ENV_PATH)
        with disk.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            return expected_env_change(mm, unique_env_offset(mm, armed), after_try), after_try

    def verify_consumed(expectation):
        expected, after_try = expectation
        observed = work / "after-env"
        tool(host / "mcopy", "-o", "-i", esp, ENV_PATH, observed)
        if observed.read_bytes() != after_try or digest(disk) != expected:
            raise RuntimeError("trial must change only its single ESP flag byte")

    expected = arm()
    if rauc_flags:
        before = digest(disk)
        read_only_command = [
            argument.replace("id=system,format=raw,", "id=system,format=raw,readonly=on,")
            for argument in command
        ]
        boot(read_only_command, (PRIOR, prior, ro_root, same_state, LOGIN),
             (TRIAL, trial, PANIC), LOGIN)
        if digest(disk) != before:
            raise RuntimeError("read-only ESP changed during failed try write")
        print("NASFLOE_NATIVE_RAUC_READONLY_FALLBACK_OK", flush=True)

    failing_boot = (TRIAL, trial, ro_root, b"Run /bin/false as init process", PANIC)
    boot(command, failing_boot, (PRIOR, prior, LOGIN), PANIC)
    verify_consumed(expected)
    print(f"NASFLOE_NATIVE_TRIAL_{trial_slot}_PANIC_OK esp_flag_bytes_changed=1", flush=True)
    good_boot("rollback")
    good_boot("repeat")

    # No host reset or second QEMU process between the panic and prior login.
    # Only the trial kernel has a nonzero panic timer.
    install_config(2)
    expected = arm()
    restartable = [argument for argument in command if argument != "-no-reboot"]
    boot(restartable, failing_boot + (b"Rebooting in 2 seconds", PRIOR, prior, ro_root, same_state) + a_counter + prior_markers + (LOGIN,),
         (), LOGIN, once=(TRIAL, PANIC, PRIOR))
    verify_consumed(expected)
    print("NASFLOE_NATIVE_TRIAL_AUTO_REBOOT_OK esp_flag_bytes_changed=1", flush=True)
    good_boot("after-auto-reboot")
    def outside_esp():
        with disk.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            outside = hashlib.sha256()
            with memoryview(mm) as view:
                outside.update(view[:esp_start])
                outside.update(view[esp_start + esp_length:])
            return len(mm), outside.hexdigest()

    if ready_release is not None:
        import re

        from native_smb_ab_ready import check_health, check_missing_state, promoted_entry

        if not re.fullmatch(r"[a-z0-9-]{1,64}", ready_release):
            raise ValueError("expected a bounded fixture release token")
        promotion = promoted_entry(b_uuid, state_uuid, ready_release)
        # Invalid trial state proves the staged system cannot be promoted just
        # because it reached login. No promotion write occurs on this path.
        install_config(0, init="", trial_state="00000000-0000-0000-0000-000000000001",
                       promotion=promotion)
        expected = arm()
        check_missing_state(boot, command, b, ro_root)
        verify_consumed(expected)
        good_boot("after-missing-state")

        install_config(0, init="", promotion="" if once_only else promotion)
        expected = arm()
        log = check_health(boot, command, b, ro_root, same_state, ready_release,
                           extra=(b"NASFLOE_NATIVE_TRIAL_SETTINGS_OK",) if once_only else ())
        verify_consumed(expected)
        if once_only:
            available = re.findall(rb"^MemAvailable:\s+([0-9]+) kB", log, re.M)
            if len(available) != 1:
                raise RuntimeError("expected one measured trial B memory observation")
            good_boot("after-healthy-one-shot")
            good_boot("healthy-one-shot-repeat")

            # The exact guest-written payload first sees the preserved
            # settings in B, then deliberately stops serving a real
            # virtual watchdog. Require QMP proof of a device reset and
            # a return to A inside that same VM, without host rearming.
            from native_smb_ab_guest import WATCHDOG, watchdog_reboot

            install_config(0, init="nasfloe_retry_watchdog=1")
            expected = arm()
            watchdog_reboot(command, work, (
                TRIAL, b, ro_root, same_state,
                b"NASFLOE_NATIVE_TRIAL_SETTINGS_OK", WATCHDOG,
                PRIOR, a, ro_root, same_state,
                b"NASFLOE_NATIVE_SIGNED_GUEST_RECOVERY_NO_MEDIA", LOGIN,
            ))
            verify_consumed(expected)
            good_boot("after-retry-watchdog")
            print(f"NASFLOE_NATIVE_RETRIED_B_WATCHDOG_OK bus={bus} ram_mib={memory} "
                  "rollback=A esp_flag_bytes_changed=1", flush=True)
            if retry_ack is not None:
                from native_smb_ab_guest import exercise_guest

                exercise_guest(disk, work, parts, build, tool, boot, command, install_config,
                               arm, verify_consumed, good_boot, b, b_uuid, ro_root,
                               same_state, state_uuid, ready_release, retry_ack,
                               preserve_retry_settings=True,
                               settings_migration=settings_migration)
                print(f"NASFLOE_NATIVE_RETRIED_B_ACK_OK bus={bus} ram_mib={memory}", flush=True)
            if digest(source) != baseline:
                raise RuntimeError("one-shot trial changed its staged input")
            print(f"NASFLOE_NATIVE_RETRIED_B_ONCE_OK bus={bus} "
                  f"ram_mib={memory} mem_available_kib={int(available[0])} esp_flag_bytes_changed=1", flush=True)
            return
        outside_before = outside_esp()
        # The host harness records the checked result on this throwaway ESP.
        # The guest neither writes the ESP nor authenticates the observation.
        tool(host / "grub-editenv", env, "set", "nasfloe_trial=0",
             f"nasfloe_good={ready_release}")
        tool(host / "mcopy", "-o", "-i", esp, env, ENV_PATH)
        if outside_esp() != outside_before:
            raise RuntimeError("promotion touched something outside the fixture ESP")
        promoted = digest(disk)
        for _ in range(2):
            check_health(boot, command, b, ro_root, same_state, ready_release, promoted=True)
            if digest(disk) != promoted:
                raise RuntimeError("promoted reboot wrote to the disk")
        print("NASFLOE_NATIVE_HEALTH_PROMOTION_OK cold_boots=2", flush=True)
    if guest_ready:
        from native_smb_ab_guest import exercise_guest
        exercise_guest(disk, work, parts, build, tool, boot, command, install_config,
                       arm, verify_consumed, good_boot, b, b_uuid, ro_root,
                       same_state, state_uuid, ready_release, confirmation, verify_counter=verify_counter)
    if fixture_media is not None and (digest(fixture_media) != medium_hash or digest(medium) != medium_hash):
        raise RuntimeError("rollback test changed its read-only fixture media")
    if digest(source) != baseline:
        raise RuntimeError("rollback test changed the staged input")
