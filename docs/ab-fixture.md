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
