# Clean installation smoke test

This test exercises the storage write and the resulting boot with disposable
QEMU disk files. It is not a physical installer. Do not run the guest fixture
on a real machine.

```sh
./scripts/build-image.sh
./scripts/build-uefi.sh
python3 tests/qemu_install.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

The fixture boots its own Linux kernel/initramfs and attaches the Nasfloe
GPT image read-only. Three separate installer runs cover these cases:

1. **Cancel:** No changes to the proposed destination.
2. **Occupied:** A destination with no partition table but with data near
   the end is rejected. The whole device must match the zero-filled
   fixture checksum, not merely report no filesystem.
3. **Approve:** Copy the image to a blank, same-size virtual disk and verify
   the whole resulting disk. The source and an unrelated writable sentinel
   disk must remain byte-identical in every case.

The resulting disk then boots on its own through OVMF, with neither the
installer media nor direct kernel/initramfs injection. Linux must reach the
stock serial login, and the disk must still be byte-identical after boot.

The GPT payload is still the RAM-only development image. The test does not
cover an interactive USB installer, arbitrary drive sizes, real hardware,
partition preservation, trusted discovery of the disk used to boot,
persistent settings, administrator enrollment, or in-OS updates.
Real devices require those checks before exposing a write path. Never use a
missing partition table or device name alone as permission to erase.

## Read-only target preview

`nasfloectl disks --json` shows each device's `major`, `minor` and
`diskseq`. Use the three values from that same boot to preview one whole
disk, for example:

```sh
nasfloectl install-preview --json 252:16 3
```

The preview reports identity, capacity and observed protection reasons.
It rejects partition nodes, an absent device or stale disk sequence
number. A kernel-visible partition adds the `existing_partition`
protection reason to its backing disk even if nothing is mounted.
The guest preview test checks a GPT source and a blank target, rejects
stale identities and partition nodes, and verifies every virtual disk is
unchanged before continuing to the separate test-only write cases.

This command cannot start an installation and is not served remotely.
It does not establish firmware boot provenance, detect on-disk signatures
or establish exclusive ownership. `install_allowed` is always false.
An empty reason list is not evidence that a disk is blank or safe to erase.
