# A/B boot fallback fixture

This separate GPT development image contains a shared EFI System Partition
and two independent FAT16 payload partitions. Each payload has a matching
kernel and initramfs. A fourth partition is reserved for fixture settings
and formatted ext4. The normal development image is unchanged. This
fixture is a step toward A/B updates, not an OS updater or a release image.

```sh
./scripts/build-image.sh
sh scripts/build-ab-fixture.sh
python3 tests/qemu_ab_fixture.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

In the first OVMF boot, GRUB loads A and Linux reaches stock serial login
with `nasfloe_slot=A`. The test then erases only A's FAT boot sector in a
disposable copy. When GRUB cannot read A, it loads B and Linux reaches the
same login with `nasfloe_slot=B`. The test checks the original image hash
and that the booted disk copy was not rewritten in either case. Neither
boot supplies the kernel or initramfs on the QEMU command line.

This first test proves fallback **while the bootloader can still observe a
load failure**. It does not test trial limits, boot-good acknowledgement,
in-guest updates, production persistence, software authenticity in the boot
path, or recovery from a kernel that later hangs. See the separate one-shot
trial fixture below for an early-kernel-panic recovery check. The
single-disk GRUB indices and cloned partition identifiers are test
fixtures, not acceptable disk provenance or identifiers for a production
installer. The two payloads are currently built from the same kernel and
rootfs; the test does not claim an upgrade between different releases.


## State survives a slot change

```sh
python3 tests/qemu_ab_state.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

A boots through UEFI, writes a small schema-marked fixture configuration to
the separate ext4 state partition, and shuts down. The harness verifies that
only the state partition changed. It then makes A unreadable and boots B,
which reads the exact same settings from a read-only mount without changing
the disk. Both use a temporary guest hook injected into a copy, not a stock
mount at startup. This does not demonstrate migration compatibility between
different OS releases or persistence after an unclean shutdown.

## One-shot trial boot after an early kernel failure

```sh
python3 tests/qemu_ab_trial.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

This test uses a disposable copy with a dedicated GRUB build and a trial
configuration. Missing or disabled trial state boots slot A. When the trial
flag is armed, GRUB consumes the flag on disk and checks its readback before
starting B. The harness deliberately causes B's PID 1 to exit and verifies a
kernel panic before a login appears. On the next two boots, the disk reaches
stock login from A. The test confirms that exactly one byte in the EFI
partition's GRUB environment changed when B started and that neither slot
nor the settings volume changed.

The harness provides the two restarts. It does not detect a hang, reset a
machine automatically, promote a successful trial, or install a signed
image. It uses an emulated write-through disk and does not prove durability
under physical power loss. The GRUB trial configuration and modules are not
installed or activated in the normal A/B build.

## Accept the trial only after guest readiness

```sh
python3 tests/qemu_ab_promote.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

This harness requires Python's `cryptography` package on the host. It builds
two distinct slot B images, signs their manifests with an ephemeral key, and
stages the exact verified bytes only into B on disposable host files. A modified
payload is rejected without changing the disk. No key is persisted or shipped.
The promotion fixture starts with the trial flag off. It models an interrupted
stage by persisting half the signed payload, checks that activation rejects the
result without writes, and cold-boots A. It also cold-boots A after staging the
complete verified payload but before arming, and compares the whole disk before
and after both boots. Only after staging, syncing and readback verification does
the host change the EFI trial flag. This does not model a cut during the EFI
flag write or guarantee atomic activation on physical hardware.

Each trial consumes the armed EFI flag before loading B. One trial with missing
settings and one trial with a signed payload whose embedded release disagrees
with the expected trial release both decline promotion. The next boot reaches A;
only the EFI flag changes. For the matching release and settings, B runs the
read-only disk inventory and writes its acknowledgement to ext4 using sync and
rename. GRUB selects B on two cold restarts without more writes, and uses A if
B subsequently becomes unreadable.

The test checks ext4 with read-only e2fsck, compares settings and acknowledgement
byte for byte, and verifies no promotion writes reached A, B, or any disk area
outside state and the trial flag. The original fixture stays unchanged. The
release identifiers are fixed to this test. Comparing an embedded release label
to the fixture's expected value catches a packaging mismatch; it does not
authenticate the kernel, settings, boot acknowledgement or subsequent boots.

The interruption case uses the same signed B payload with an extra marker
on the isolated state partition. The guest syncs the temporary
acknowledgement, then pauses before renaming it. The host waits for the
serial marker, kills only that QEMU process, and cold-boots with fresh OVMF
variables. GRUB selects A; neither image slot nor any byte outside the
state partition and the already-consumed trial flag may change. The test
recovers ext4 on a separately extracted copy and verifies the settings and
temporary file against their originals, with no published acknowledgement.
This covers a cut at that one boundary, not arbitrary power loss, recovery
from a damaged EFI partition, or automatic retries. The stock image has
no in-OS updater.

### Watchdog-triggered rollback

Pass `--watchdog` to `tests/qemu_ab_promote.py` after rebuilding the kernel,
UEFI image, and A/B fixture. This adds a disposable QEMU i6300esb device
configured to reset the VM on timeout. The normal image includes the optional
driver module but does not start a watchdog.

The signed trial in B validates the test settings, unmounts them without
writes, opens the watchdog, confirms it is active and deliberately stops
feeding it before acknowledging the boot. The harness requires QEMU's QMP
`WATCHDOG` (action `reset`) followed by `RESET` and then A reaching its login
prompt in the same QEMU process. It does not send a reboot command. A cold
boot also selects A. Whole-image SHA-256 checks require that the trial flag
is the only disk change, including no change to settings or either slot.

This models an unresponsive readiness path **after** watchdog activation.
It cannot prove recovery if the kernel hangs before the driver is armed,
physical watchdog compatibility or a production watchdog policy. For the
underlying interfaces see [QEMU's watchdog options][qemu-watchdog] and the
[Linux watchdog API][linux-watchdog].

[qemu-watchdog]: https://www.qemu.org/docs/master/system/qemu-manpage.html
[linux-watchdog]: https://docs.kernel.org/watchdog/watchdog-api.html
