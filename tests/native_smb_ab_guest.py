"""Native durable guest acknowledgement on a disposable virtual disk only."""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing

from fixture_gpt import inspect_native_ab
from native_smb_ab_ready import PROMOTED, READONLY, SLOT_B, STOCK, check_health, promoted_entry
from native_smb_ab_trial import LOGIN, PANIC, PRIOR, TRIAL, digest

ACK = b"NASFLOE_NATIVE_GUEST_ACK_DURABLE"
TEMP_SYNCED = b"NASFLOE_NATIVE_GUEST_ACK_TEMP_SYNCED"
WATCHDOG = b"NASFLOE_NATIVE_GUEST_ACK_WATCHDOG_ARMED"
PUBLISHED_SYNCED = b"NASFLOE_NATIVE_GUEST_ACK_PUBLISHED_SYNCED"
REJECTED = b"NASFLOE_NATIVE_GUEST_ACK_REJECTED"
SETTINGS = b"schema=1\nname=native-guest-ack-test\n"
COPY_SYNCED = b"NASFLOE_NATIVE_SETTINGS_COPY_SYNCED"
V2_SYNCED = b"NASFLOE_NATIVE_SETTINGS_V2_SYNCED"
READ_V1 = b"NASFLOE_NATIVE_SETTINGS_V1_READABLE"
READ_V2 = b"NASFLOE_NATIVE_SETTINGS_V2_READABLE"
READ_EDITED = b"NASFLOE_NATIVE_SETTINGS_V2_EDIT_READABLE"
EDIT_SYNCED = b"NASFLOE_NATIVE_SETTINGS_V2_EDIT_SYNCED"



def env_block(release):
    prefix = f"# GRUB Environment Block\nnasfloe_good={release}\n".encode()
    return prefix + b"#" * (1024 - len(prefix))


def previous_confirmation(confirmation):
    release, _, attempt = confirmation.rpartition("--")
    if not re.fullmatch(r"[0-9a-f]{32}", attempt):
        raise ValueError("expected a test attempt identifier")
    return release + "--" + (("1" if attempt == "0" * 32 else "0") * 32)


def install_guest(root, stage, candidate, debugfs, confirmation, state_uuid):
    code = root / "tests/native-smb-guest-ack.sh"
    expected = stage / "guest-expected-uuid"
    expected.write_text(state_uuid + "\n")
    good = stage / "guest-expected-env"
    good.write_bytes(env_block(confirmation))
    entry = "/etc/init.d/S99zzguestack"
    for source, target in (
        (code, entry),
        (expected, "/etc/nasfloe-native-test-state-uuid"),
        (good, "/etc/nasfloe-native-test-good-env"),
    ):
        subprocess.run([debugfs, "-w", "-R", f"write {source} {target}", candidate],
                       check=True, timeout=20)
        if subprocess.check_output([debugfs, "-R", f"cat {target}", candidate],
                                   timeout=20) != source.read_bytes():
            raise RuntimeError("guest acknowledgement fixture readback failed")
    subprocess.run([debugfs, "-w", "-R", f"set_inode_field {entry} mode 0100755", candidate],
                   check=True, timeout=20)
    inode = subprocess.check_output([debugfs, "-R", f"stat {entry}", candidate], timeout=20)
    if b"Mode:  0755" not in inode:
        raise RuntimeError("guest acknowledgement fixture not executable")


def watchdog_reboot(command, work, sequence):
    """Require a device-triggered reset in one VM, rather than a host restart."""
    serial, events, err = (work / f"native-watchdog.{ext}" for ext in ("serial", "qmp", "err"))
    cmd = [arg for arg in command if arg != "-no-reboot"]
    serial.write_bytes(b"")
    cmd[cmd.index("-serial") + 1] = f"file:{serial}"
    cmd += ["-device", "i6300esb", "-watchdog-action", "reset", "-qmp", "stdio"]
    with events.open("wb") as monitor, err.open("wb") as errors:
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=monitor, stderr=errors) as vm:
            try:
                vm.stdin.write(b'{"execute":"qmp_capabilities","id":"enable"}\n')
                vm.stdin.flush()
                deadline = time.monotonic() + 100
                while time.monotonic() < deadline and vm.poll() is None:
                    if LOGIN in serial.read_bytes():
                        vm.stdin.write(b'{"execute":"quit","id":"done"}\n')
                        vm.stdin.flush()
                        if vm.wait(timeout=5) != 0:
                            raise RuntimeError("watchdog VM did not exit cleanly")
                        break
                    time.sleep(0.2)
                else:
                    raise RuntimeError(f"watchdog VM did not reach login: {err.read_text()}")
            finally:
                if vm.poll() is None:
                    vm.kill()
                    vm.wait(timeout=5)
    trace = serial.read_bytes()
    cursor = 0
    for marker in sequence:
        pos = trace.find(marker, cursor)
        if pos < 0:
            raise RuntimeError(f"missing watchdog marker {marker!r}:\n"
                               f"{trace[-12000:].decode(errors='replace')}")
        cursor = pos + len(marker)
    if (any(trace.count(m) != 1 for m in (TRIAL, WATCHDOG, PRIOR, LOGIN)) or
            any(m in trace for m in (ACK, TEMP_SYNCED, PUBLISHED_SYNCED, REJECTED, PANIC, PROMOTED))):
        raise RuntimeError(f"unexpected serial watchdog path:\n{trace[-12000:].decode(errors='replace')}")
    log = [json.loads(line) for line in events.read_text().splitlines() if line]
    reset = [item for item in log if item.get("event") in ("WATCHDOG", "RESET")]
    if ([item["event"] for item in reset] != ["WATCHDOG", "RESET"] or
            reset[0].get("data", {}).get("action") != "reset" or
            not any(item.get("id") == "done" and "return" in item for item in log)):
        raise RuntimeError(f"expected one device-caused reset: {log!r}")



def exercise_guest(disk, work, parts, build, tool, boot, command, install_config,
                   arm, verify_consumed, good_boot, b, b_uuid, ro_root, same_state,
                   state_uuid, release, confirmation, *, verify_counter=False,
                   preserve_retry_settings=False, settings_migration=False):
    start, length = parts[2][:2]
    state = work / "guest-state.ext4"
    debugfs = build / "host/sbin/debugfs"
    e2fsck = debugfs.with_name("e2fsck")
    # Use the partition on this VM disk. Do not read an environment block on
    # another disk, source script text, or treat a missing block as healthy.
    if not re.fullmatch(re.escape(release) + r"--[0-9a-f]{32}", confirmation or ""):
        raise ValueError("expected a fresh fixture confirmation token")
    loader = promoted_entry(b_uuid, state_uuid, confirmation)
    loader = loader.replace('${env_file}', '($bootdisk,gpt3)/boot-good.env')
    tool(build / "host/bin/grub-editenv", work / "grubenv", "unset", "nasfloe_good")
    expected_release = int(release.rsplit("-", 1)[1])
    acknowledge = f"nasfloe_guest_ack=1 nasfloe_guest_ack_expected={expected_release}"
    install_config(0, init=acknowledge, promotion=loader)

    # A real trial with the right p3 UUID but a missing settings sentinel may
    # reach login, yet the guest must not write any acknowledgement.
    expected = arm()
    boot(command, (TRIAL, b, ro_root, READONLY, STOCK, same_state, SLOT_B,
                   REJECTED + b" settings", LOGIN), (ACK, PANIC, PROMOTED), LOGIN)
    verify_consumed(expected)
    good_boot("guest-denied-settings")
    print("NASFLOE_NATIVE_GUEST_ACK_DENIED_OK", flush=True)

    # Provision a known settings file on this fixture only.
    with disk.open("rb") as raw:
        raw.seek(start)
        state.write_bytes(raw.read(length))
    settings = work / "fixture-settings.conf"
    settings.write_bytes(SETTINGS)
    tool(debugfs, "-w", "-R", f"write {settings} /settings.conf", state)
    v1 = work / "settings-v1.db"
    if settings_migration:
        # The old OS reads an actual SQLite database with an incompatible
        # v1 table/column layout. Seed only the extracted lab state image.
        with closing(sqlite3.connect(v1)) as handle:
            handle.executescript("""
                CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO settings VALUES ('volume_label','keep-me'),('sharing_mode','read-only');
                PRAGMA user_version=1;
            """)
            handle.commit()
        tool(debugfs, "-w", "-R", f"write {v1} /settings-v1.db", state)
    tool(e2fsck, "-fn", state)
    before = state.read_bytes()
    if len(before) != length:
        raise RuntimeError("wrong state extent size")
    def restore_state_fixture():
        with disk.open("r+b") as out:
            out.seek(start)
            if out.write(before) != length:
                raise RuntimeError("short fixture state write")
            out.flush()
            os.fsync(out.fileno())

    def snapshot_state(expected_outside=None):
        # Substitute old state bytes only in the hash. Outside p3, the
        # single consumed trial-flag change must be the only difference.
        masked = hashlib.sha256()
        with disk.open("rb") as raw:
            remaining = start
            while remaining:
                block = raw.read(min(remaining, 1024**2))
                if not block:
                    raise RuntimeError("short disk prefix read")
                remaining -= len(block)
                masked.update(block)
            blob = raw.read(length)
            if len(blob) != length:
                raise RuntimeError("short state readback")
            masked.update(before)
            while block := raw.read(1024**2):
                masked.update(block)
        outside = masked.hexdigest()
        if expected_outside is not None and outside != expected_outside:
            raise RuntimeError("guest wrote outside its state extent")
        state.write_bytes(blob)
        return outside

    def read_file(name):
        return subprocess.check_output([debugfs, "-R", f"cat /{name}", state],
                                       timeout=20)

    def check_schema(expected, label="keep-me"):
        if not settings_migration:
            return
        if read_file("settings-v1.db") != v1.read_bytes():
            raise RuntimeError("original SQLite database bytes changed")
        published = read_file("settings-v2.db")
        temporary = read_file("settings-v2.tmp")
        if (bool(temporary), bool(published)) != (expected == "tmp", expected == "v2"):
            raise RuntimeError(f"unexpected migrated database state: {expected}")
        if expected == "none":
            return
        copy = work / "readback-v2.db"
        copy.write_bytes(temporary or published)
        with closing(sqlite3.connect(copy.as_uri() + "?immutable=1", uri=True)) as handle:
            if (handle.execute("PRAGMA user_version").fetchone() != (2,) or
                handle.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or
                handle.execute("SELECT id, setting_value FROM config ORDER BY id").fetchall() !=
                    [("sharing_mode", "read-only"), ("volume_label", label)]):
                raise RuntimeError("bad SQLite v2 migration")

    def check_retry_settings():
        if preserve_retry_settings and read_file("fixture-settings") != b"volume_label=keep-me\n":
            raise RuntimeError("acknowledgement lost the original retry settings")

    check_retry_settings()
    if settings_migration:
        # A rollback-mode database can still have a pending journal. Reject
        # the ambiguous snapshot before any writable mount or boot-good.
        pristine = before
        journal = work / "lab-settings-v1.db-journal"
        journal.write_bytes(b"unresolved rollback journal\n")
        tool(debugfs, "-w", "-R", f"write {journal} /settings-v1.db-journal", state)
        tool(e2fsck, "-fn", state)
        before = state.read_bytes()
        restore_state_fixture()
        install_config(0, init=f"{acknowledge} nasfloe_guest_ack_schema=1", promotion=loader)
        expected = arm()
        boot(command, (TRIAL, b, ro_root, READONLY, SLOT_B,
                       REJECTED + b" settings-v1-preflight", LOGIN),
             (ACK, PANIC, PROMOTED, TEMP_SYNCED, PUBLISHED_SYNCED), LOGIN)
        verify_consumed(expected)
        # verify_consumed hashes the entire disk except the consumed
        # flag. Restore both copies of the pristine fixture for A.
        before = pristine
        state.write_bytes(pristine)
        restore_state_fixture()
        good_boot("guest-denied-settings-journal", floor=1 if verify_counter else None)
        print("NASFLOE_NATIVE_SETTINGS_JOURNAL_REJECTED_OK", flush=True)

    # A stale acknowledgement for the same version from an earlier
    # attempt must not promote B after a new one-shot trial fails.
    stale = work / "previous-attempt"
    stale.write_bytes(env_block(previous_confirmation(confirmation)))
    tool(debugfs, "-w", "-R", f"write {stale} /boot-good.env", state)
    tool(e2fsck, "-fn", state)
    if read_file("boot-good.env") != stale.read_bytes():
        raise RuntimeError("previous attempt record did not round-trip")
    pristine = before
    before = state.read_bytes()
    install_config(0, promotion=loader)  # deliberately fail init before confirmation
    restore_state_fixture()
    expected = arm()
    boot(command, (TRIAL, b, ro_root, PANIC), (ACK, PROMOTED, PRIOR, LOGIN), PANIC)
    verify_consumed(expected)
    good_boot("guest-stale-same-release", floor=1 if verify_counter else None)
    print("NASFLOE_NATIVE_GUEST_ACK_STALE_ATTEMPT_OK rollback=A state_unchanged=true",
          flush=True)
    before = pristine

    # A valid signed candidate and known settings are not sufficient if
    # the pending release differs from the verified running-image policy.
    install_config(0, init=f"nasfloe_guest_ack=1 nasfloe_guest_ack_expected={expected_release + 1}",
                   promotion=loader)
    restore_state_fixture()
    expected = arm()
    boot(command, (TRIAL, b, ro_root, READONLY, STOCK, same_state, SLOT_B,
                   REJECTED + b" running-release", LOGIN),
         (ACK, PANIC, PROMOTED, TEMP_SYNCED, PUBLISHED_SYNCED), LOGIN)
    verify_consumed(expected)
    good_boot("guest-denied-release", floor=1 if verify_counter else None)
    print("NASFLOE_NATIVE_GUEST_ACK_RELEASE_MISMATCH_OK rollback=A state_unchanged=true",
          flush=True)

    # Healthy settings plus a deliberately unresponsive trial service:
    # expire the armed device before the first writable state mount.
    install_config(0, init=f"{acknowledge} nasfloe_guest_ack_watchdog=1",
                   promotion=loader)
    restore_state_fixture()
    expected = arm()
    watchdog_reboot(command, work, (TRIAL, b, ro_root, READONLY, SLOT_B, WATCHDOG,
                                   PRIOR, b"nasfloe_slot=A root=PARTUUID=", LOGIN))
    verify_consumed(expected)
    good_boot("guest-watchdog-cold")
    print("NASFLOE_NATIVE_GUEST_ACK_WATCHDOG_OK rollback=A esp_flag_only=true", flush=True)

    # First cut within the migration itself, before even naming the v2
    # database. A must actually query v1 and must not change the disk.
    schema_setup = " nasfloe_guest_ack_schema=1" if settings_migration else ""
    migrated = (V2_SYNCED,) if settings_migration else ()
    old_read = (READ_V1,) if settings_migration else ()
    new_read = (READ_V2,) if settings_migration else ()
    if settings_migration:
        install_config(0, init=f"{acknowledge}{schema_setup} nasfloe_guest_ack_schema_cut=temporary",
                       promotion=loader)
        restore_state_fixture()
        expected = arm()
        boot(command, (TRIAL, b, ro_root, same_state, SLOT_B, COPY_SYNCED),
             (V2_SYNCED, ACK, REJECTED, PANIC, PROMOTED, LOGIN), COPY_SYNCED,
             once=(TRIAL, COPY_SYNCED))
        snapshot_state(expected[0])
        check_schema("tmp")
        if read_file("boot-good.env") or read_file("boot-good.tmp"):
            raise RuntimeError("pre-publication cut wrote a boot acknowledgement")
        good_boot("guest-settings-copy-cut", extra=old_read)
        print("NASFLOE_NATIVE_SETTINGS_COPY_CUT_OK rollback=A v1_byte_identical=true",
              flush=True)

    # Deliberately cut power after the guest syncs the temporary file.
    # No host rearm, filesystem repair or promotion before the next boot.
    install_config(0, init=f"{acknowledge}{schema_setup} nasfloe_guest_ack_cut=before-rename",
                   promotion=loader)
    restore_state_fixture()
    expected = arm()
    boot(command, (TRIAL, b, ro_root, READONLY, STOCK, same_state, SLOT_B) + migrated + (TEMP_SYNCED,),
         (ACK, REJECTED, PANIC, PROMOTED, LOGIN), TEMP_SYNCED, once=(TRIAL, TEMP_SYNCED))
    snapshot_state(expected[0])
    check_retry_settings()
    cut_disk = digest(disk)
    check_schema("v2")
    good_boot("guest-cut-before-rename", floor=1 if verify_counter else None, extra=old_read)
    if digest(disk) != cut_disk:
        raise RuntimeError("rollback boot changed the interrupted disk")
    # Inspect the exact state A saw (ro,noload), then allow ext4 recovery
    # only on the extracted regular-file copy, never on the boot disk.
    if read_file("settings.conf") != SETTINGS or read_file("boot-good.env"):
        raise RuntimeError("interrupted state lost settings or published a record")
    if read_file("boot-good.tmp") != env_block(confirmation):
        raise RuntimeError("no durable temporary record at simulated power cut")
    recovery = subprocess.run([e2fsck, "-p", state], capture_output=True, timeout=20)
    if recovery.returncode not in (0, 1):
        raise RuntimeError(f"interrupted state copy cannot be recovered: {recovery.stdout!r} {recovery.stderr!r}")
    tool(e2fsck, "-fn", state)
    check_retry_settings()
    if read_file("settings.conf") != SETTINGS or read_file("boot-good.env"):
        raise RuntimeError("recovery of state copy lost settings or published a record")
    if digest(disk) != cut_disk:
        raise RuntimeError("state-copy recovery changed the interrupted disk")
    check_schema("v2")
    print("NASFLOE_NATIVE_GUEST_ACK_POWER_CUT_OK rollback=A state_only=true", flush=True)

    # Start the successful case from the exact pristine test state again,
    # not from the interrupted disk's journal or leftover temporary entry.
    install_config(0, init=acknowledge + schema_setup, promotion=loader)
    restore_state_fixture()
    expected = arm()
    boot(command, (TRIAL, b, ro_root, READONLY, STOCK, same_state, SLOT_B) + migrated + (ACK, LOGIN),
         (REJECTED, PANIC, PROMOTED, TEMP_SYNCED, PUBLISHED_SYNCED,
          b"NASFLOE_NATIVE_GUEST_ACK_UNMOUNT_FAILED"),
         LOGIN, once=(TRIAL, ACK))
    snapshot_state(expected[0])
    check_retry_settings()
    tool(e2fsck, "-fn", state)
    for file, data in (("settings.conf", SETTINGS), ("boot-good.env", env_block(confirmation))):
        if read_file(file) != data:
            raise RuntimeError(f"failed guest readback: {file}")
    if b"boot-good.tmp" in subprocess.check_output([debugfs, "-R", "ls -l /", state],
                                                 timeout=20):
        raise RuntimeError("temporary guest acknowledgement survived")
    check_schema("v2")
    promoted = digest(disk)
    # GRUB consumes the guest record on the next boot, no host edit. The
    # promoted B boot command has no writer token and must change no bytes.
    for _ in range(2):
        check_health(boot, command, b, ro_root, same_state, release, promoted=True, extra=new_read)
        if digest(disk) != promoted:
            raise RuntimeError("normal B reboot changed the fixture")
    print("NASFLOE_NATIVE_GUEST_ACK_OK state_only=true cold_boots=2", flush=True)


    # Contrast the earlier boundary with a fresh trial whose rename and
    # second sync have finished, but whose mount has not closed.
    install_config(0, init=f"{acknowledge}{schema_setup} nasfloe_guest_ack_cut=after-sync",
                   promotion=loader)
    restore_state_fixture()
    expected = arm()
    boot(command, (TRIAL, b, ro_root, READONLY, STOCK, same_state, SLOT_B) + migrated + (PUBLISHED_SYNCED,),
         (ACK, REJECTED, PANIC, PROMOTED, LOGIN, TEMP_SYNCED), PUBLISHED_SYNCED,
         once=(TRIAL, PUBLISHED_SYNCED))
    snapshot_state(expected[0])
    check_retry_settings()
    cut_disk = digest(disk)
    if read_file("settings.conf") != SETTINGS or read_file("boot-good.env") != env_block(confirmation):
        raise RuntimeError("interrupted committed state lost settings or acknowledgement")
    names = subprocess.check_output([debugfs, "-R", "ls -l /", state], timeout=20)
    if b"boot-good.tmp" in names:
        raise RuntimeError("temporary record survives in interrupted committed state")
    for _ in range(2):
        check_health(boot, command, b, ro_root, same_state, release, promoted=True, extra=new_read)
        if digest(disk) != cut_disk:
            raise RuntimeError("post-sync cold boot changed the interrupted disk")
    print("NASFLOE_NATIVE_GUEST_ACK_POST_SYNC_CUT_OK selected=B cold_boots=2 state_only=true",
          flush=True)

    check_schema("v2")
    if settings_migration:
        print("NASFLOE_NATIVE_SETTINGS_MIGRATION_OK rollback=A promoted=B v1_byte_identical=true",
              flush=True)

    if settings_migration:
        # Exercise a genuine post-commit edit in B, without rearming a
        # trial. The same acknowledged B is booted with a fixture-only flag.
        root_tail = "rootflags=noload ro rootwait "
        if loader.count(root_tail) != 1:
            raise RuntimeError("unexpected fixture promotion entry")
        edit_loader = loader.replace(root_tail,
                                     f"{root_tail}{acknowledge} nasfloe_guest_settings_edit=1 ")
        install_config(0, init="", promotion=edit_loader)
        outside = snapshot_state()
        pristine_v2 = read_file("settings-v2.db")
        boot(command, (PROMOTED, b, ro_root, READONLY, same_state, READ_V2, SLOT_B, EDIT_SYNCED, LOGIN),
             (TRIAL, PANIC, PRIOR, ACK, REJECTED, READ_EDITED), LOGIN, once=(PROMOTED, EDIT_SYNCED))
        snapshot_state(outside)
        check_schema("v2", label="edited-in-b")
        changed_v2 = read_file("settings-v2.db")
        if (changed_v2 == pristine_v2 or read_file("boot-good.env") != env_block(confirmation)):
            raise RuntimeError("normal settings edit did not preserve the acknowledged attempt")
        tool(e2fsck, "-fn", state)

        def choose(promotion):
            old_id, old_parts = inspect_native_ab(disk)
            install_config(0, init="", promotion=promotion)
            new_id, new_parts = inspect_native_ab(disk)
            if new_id != old_id or new_parts[1:] != old_parts[1:]:
                raise RuntimeError("manual slot choice changed bytes outside the ESP")

        # A reads the older v1 values, not a silently converted copy of v2.
        # Going back to B must return the newer, edited database unchanged.
        choose("")
        good_boot("manual-a-after-b-edit", extra=old_read)
        choose(loader)
        after = digest(disk)
        check_health(boot, command, b, ro_root, same_state, release, promoted=True, extra=(READ_EDITED,))
        if digest(disk) != after:
            raise RuntimeError("reboot to edited B changed the disk")
        snapshot_state()
        if read_file("settings-v2.db") != changed_v2:
            raise RuntimeError("recovering B lost the later settings edit")
        check_schema("v2", label="edited-in-b")
        print("NASFLOE_NATIVE_SETTINGS_DIVERGENCE_OK rollback=A_prior_values "
              "recovery=B_edited_values v1_byte_identical=true", flush=True)

    if verify_counter:
        # Select A with the already-taken test boot route; do not alter
        # either slot or any byte of the now-committed state partition.
        # The policy-counter assertion in good_boot independently verifies
        # A still identifies as release 1.
        prior_id, prior_parts = inspect_native_ab(disk)
        install_config(0, init="")
        selected_id, selected_parts = inspect_native_ab(disk)
        if selected_id != prior_id or selected_parts[1:] != prior_parts[1:]:
            raise RuntimeError("fixture boot selection changed data outside the ESP")
        good_boot("guest-committed-floor-on-A", floor=2)
        print("NASFLOE_NATIVE_GUEST_TEST_FLOOR_OK before_commit=1 after_commit=2", flush=True)
