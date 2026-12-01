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
GPT image read-only. Separate installer runs cover these cases:

1. **Cancel:** No changes to the proposed destination.
2. **Occupied:** A destination with no partition table but with data near
   the end is rejected. The whole device must match the zero-filled
   fixture checksum, not merely report no filesystem.
3. **Native 4 KiB sectors:** Reject a blank target whose logical sector size
   differs from the 512-byte fixture payload. All disks remain unchanged.
4. **Approve:** Copy the image to a blank, same-size virtual disk and verify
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

### Boot the installer from virtual USB

After building the normal UEFI image, run:

```sh
python3 tests/qemu_install.py --usb --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

This opt-in fixture builds a private GPT USB image with two partitions.
OVMF boots the GRUB fallback loader from the first partition through QEMU
XHCI. GRUB loads the test initramfs. The second partition contains the
complete stock GPT installation payload. Both travel on the same read-only
virtual USB stick. The installer VM has networking disabled.

The harness generates a target serial for each run. The console displays
the destination node and requests `INSTALL <serial> <major>:<minor>@<diskseq> <sectors>`.
The operator must enter that exact line. The harness checks that the prompt
names its intended serial and capacity before answering. Cancel, empty input,
the sentinel's serial, or a stale disk sequence leave the disks unchanged.
Two writable candidates with the same target serial must cause refusal before
the prompt, even when one is blank and the other holds data.

After confirmation, the guest opens the target and read-only payload and
rechecks their identities, the sentinel, and target protection checks. It
copies through those open descriptors only after the entire target matches
the expected blank hash. The host compares whole-device SHA-256 hashes of
both target fixtures, the independent writable sentinel, and the USB image
after each stage, including a guest or prompt failure. With the USB
detached and fresh OVMF variables, it boots a byte-for-byte copy of the
installed target alone and checks for the stock serial login. Per-stage
logs are written under `out/test-logs/install-usb-*`. Add `--larger` to
use the pre-sized 128 MiB payload described below.

The serials and expected hashes describe a host-controlled QEMU topology.
They do not authenticate physical devices. This test-only initramfs has
no supported physical installation path.

### Native SMB payload in the virtual USB installer

Build both the stock installer media and the optional
[native SMB UEFI image](native-smb.md#normal-disk-boot-through-uefi), then
run the same guarded fixture with the optional image as the payload:

```sh
python3 tests/qemu_install.py --usb --ram 256 \
  --native-smb-image /path/to/out/images/nasfloe-native-smb-x86_64-uefi.img \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

The installer still boots the stock RAM-only test environment from a
read-only virtual USB drive. It writes only to a same-size blank QEMU
fixture after the console confirmation. Both GPT copies, partition UUIDs,
and the SHA-256 of the EFI and ext4 partitions are checked against the
supplied native image. Unplugging the USB and starting with fresh firmware
variables must boot the installed system by the ext4 partition UUID through
OVMF. The system must reach the stock serial login without remounting it
writable or changing the installed image. This is not an installer for
physical PCs, and does not configure persistent shares, provision accounts,
or add OS updates.

### Larger 512-byte-sector target

Add `--larger` to the fixture command to test a 128 MiB virtual target.
The host uses the pinned genimage tool to stage a new GPT for that exact
capacity, with the original ESP bytes and identifiers. It rejects a naive
file extension, which leaves the backup GPT at the old end and the
protective MBR size stale. It also rejects the same copy after fixing only
the MBR size. The test checks both header and partition-array
CRCs, agreement between both copies, the backup at the last LBA, and an
unchanged ESP checksum. It repeats these checks on the resulting virtual
disk and then boots it independently through OVMF.

This is host-side preparation of disposable image files, not on-device
GPT relocation or a production installer. The guest still copies a
pre-sized fixture and refuses native 4 KiB logical sectors. It does not
resize a filesystem or allocate the remaining capacity to user data.
See the [UEFI GPT specification](https://uefi.org/sites/default/files/resources/UEFI_Spec_Final_2.11.pdf#page=202).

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

## Firmware boot-option diagnostics

`nasfloectl firmware-boot --json` reads UEFI `BootCurrent` and the selected
`Boot####` from Linux efivarfs. It does not mount efivarfs, change a
variable, open any block device, or expose a network endpoint. If access
is unavailable, it reports that explicitly. A single GPT Hard Drive node
in a single path can yield a partition GUID and LBA geometry as a **hint**.
Duplicate nodes, alternate paths, non-GPT entries and malformed data do not
produce a hint.

This is **not** boot-media verification: a firmware entry may only identify
a controller/device or chainload another disk. Cloned images may share
partition GUIDs. No hint is resolved to a Linux disk or fed into installer
authorization; `boot_media_verified` and `mutations_authorized` remain
false. EFI variables should not be trusted as an authenticated disk
identity. See the [UEFI boot manager specification](https://uefi.org/specs/UEFI/2.10/03_Boot_Manager.html),
[device path specification](https://uefi.org/specs/UEFI/2.10/10_Protocols_Device_Path_Protocol.html),
and [Linux efivarfs format](https://kernel.org/doc/html/v6.14/filesystems/efivarfs.html).

```sh
python3 tests/qemu_firmware.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

With fresh OVMF variables, the disposable image boots through SATA and
reports `Boot0001`, but that entry does not identify a unique GPT
partition. The test checks the unavailable state before a read-only
efivarfs mount, checks the observed entry afterward, and verifies the
virtual disk is unchanged. The GPT decoding path is covered by Rust test
vectors, not verified on physical firmware.

### GRUB handoff and virtual USB

The optional `--loader sata`, `--loader usb`, and
`--loader usb-duplicate` test modes embed GRUB 2.12's
[`bli` module](https://www.gnu.org/software/grub/manual/grub/html_node/bli_005fmodule.html)
in a private fixture image only. The stock EFI image is unchanged.
The fixture reads `LoaderDevicePartUUID` from a read-only efivarfs mount
and compares the UTF-16LE value with the GPT entry on the intended EFI
system partition. USB mode boots through a virtual XHCI mass-storage
device; there is no QEMU kernel injection. The duplicate mode attaches
a second copy through VirtIO. Both parents have the same partition GUID:
the fixture deliberately reports no unique match. Both image hashes must
remain unchanged.

### Read-only loader ESP correlation

`nasfloectl loader-esp --json` is a separate opt-in diagnostic. It
correlates the [GRUB loader handoff][bli] with the GPT partition type and
UUID on disks with kernel-visible partitions. It opens whole block nodes
read-only, verifies major/minor and Linux disk sequence on the opened
descriptor, and uses the existing [libblkid][blkid] partition parser.
The partition numbers and geometry must agree with sysfs in 512-byte
units. It rechecks the match set, kernel inventory, and hint before
reporting a candidate. The CLI does not mount efivarfs for you.

A single visible match with EFI System Partition type returns
`unique_visible_esp` and the whole disk major/minor, disk sequence and
partition number as a **candidate to protect**. An absent hint, missing
node, unreadable or non-GPT partitioned disk, inconsistent snapshot,
duplicate UUID (even on a non-ESP), or matching non-ESP returns no
candidate. This result is never clearance to write to any disk.

Only disk objects and partitions seen by the running kernel are in
scope. Invisible, not-yet-enumerated, or stale media metadata is not
excluded by this diagnostic. It does not authenticate the handoff,
prove both GPT copies agree, or prove which kernel or OS was booted.
It does not change the installer target preview or authorize storage
operations. Both `boot_media_verified` and `mutations_authorized`
remain false. Physical USB installation remains open.

The OVMF fixture separately checks the raw expected GPT entry and the
CLI's candidate on virtual SATA and USB, refusal to pick either copy
with a USB/VirtIO duplicate, and no candidate if a partitioned device
has no visible device node. Both disposable images remain unchanged.

[bli]: https://www.gnu.org/software/grub/manual/grub/html_node/bli_005fmodule.html
[blkid]: https://www.kernel.org/pub/linux/utils/util-linux/v2.40/libblkid-docs/libblkid-Partitions-probing.html

```sh
python3 tests/qemu_firmware.py --ram 256 --loader usb-duplicate \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

## Read-only local console preview

The opt-in x86-64 UEFI preview makes the first boot usable with a display
and keyboard rather than a serial terminal. It starts a dedicated RAM-only
session. Press **Enter** to list up to ten observed whole devices, their
capacities and protection status; press it again to refresh. Devices used
by mounts, swap or holders, devices with partitions, and kernel read-only
devices are marked protected. An unassessed device is not a safe target.
If topology, mounts or swap change during the scan, the console asks for a
retry instead of displaying a partial report. The preview uses the same
observations as `nasfloectl protection --json`.

The preview embeds GRUB BLI and reads the volatile loader partition ID
from a read-only efivarfs mount. It displays the syntactically valid ID as
a separate, unbound hint, never attaching a boot label to a disk or granting
write permission. Both drives stay protected in the duplicate-GPT fixture
(`--duplicate`), without picking either as the boot disk. The preview does
not identify a safe install target, activate RAID, mount a data filesystem,
start a network
service, accept commands or provide a login. A device name and capacity
are hints only. The development GRUB menu is editable and the image is
not Secure Boot media; this is not a security boundary against someone
controlling the firmware or boot media.

```sh
./scripts/build-image.sh
./scripts/build-uefi.sh --local-console
python3 tests/qemu_local_console.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

The output is `out/images/nasfloe-x86_64-uefi-local-console.img`; it does
not overwrite the normal serial image. The test boots from disposable
USB storage via OVMF, captures VGA frames, sends Enter through a USB
keyboard with PS/2 disabled, and hashes the boot media and a separate
writable virtual data disk before and after. It does not use direct
kernel injection or depend on an interactive serial terminal. The
[QEMU monitor](https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html)
connects to a private stdio pipe and is not exposed on the network.
This covers simulated hardware only and does not install to any disk.

Observed with the local OVMF 4 MiB firmware: VGA and keyboard pass at
256 and 512 MiB RAM. At 128 MiB the firmware loader reported
`EFI_OUT_OF_RESOURCES` before Linux started. This result does not
measure the separate direct-kernel image's minimum RAM.
