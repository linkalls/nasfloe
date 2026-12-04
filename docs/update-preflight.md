# Update preflight experiment

Nasfloe does not currently install updates from inside the OS. The
development host verifier, `tools/update_preflight.py`, demonstrates
rejecting invalid, mis-targeted, stale, or altered image inputs **before
any disk write**. It uses the host Python `cryptography` Ed25519 API; this is
not a new runtime dependency of the Nasfloe image.

The host supplies a trusted board identifier, the current release counter
and a trusted 32-byte raw Ed25519 public key. The 64-byte detached signature
covers the exact ASCII manifest, including the final newline:

```text
nasfloe-update-v1
board=qemu-x86_64
release=10
size=<decimal byte length>
sha256=<64 lowercase hex digits>
```

The release must strictly increase; an equal release is rejected too. The
verifier rejects unexpected fields and noncanonical numbers, then checks the
image length and streams its digest. The program opens only regular files
read-only and does not follow the final path component if it is a symlink.
Use this only in a trusted host directory. A successful check is not a
durable approval: it says nothing about a different or later-opened file.
The production installer must consume the same immutable verified bytes
and use a trusted key, board identity, and persistent release policy.

```sh
# Host only. Requires Python 3.11+ and cryptography.
python3 -B -c "from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey"
python3 -B -m unittest discover -s tests -p 'test_update_preflight.py' -v
```

This manifest is a development test format, not a promise of production
format compatibility. The product path should integrate an established
updater such as [RAUC](https://rauc.readthedocs.io/en/latest/basic.html).
An A/B install must verify the bundle before staging, write only the inactive
slot, limit trial boots, and mark a boot good only after real health checks.
User data and settings need separate treatment. Tests for lost power, failed
boot, repeated rollback, and settings compatibility remain prerequisites
for shipping updates. There are no shipped certificates, signed release
bundles, update partitions, boot counters, or OS update commands today.

## Signed staging in a disposable QEMU image

```sh
sh scripts/build-ab-fixture.sh
python3 -B tests/qemu_ab_signed_stage.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

This integration test makes a 16 MiB replacement slot carrying a distinct
boot marker and signs a development manifest with an ephemeral test key.
An untrusted signer, different board, replayed release or altered payload
must leave the complete temporary disk unchanged. A verified update writes
only B, using the same immutable byte string verified in the host process.
A checksum across the whole modified image proves that A, the EFI system
partition, GPT and state volume were not changed. QEMU first boots A, then
boots the staged B after the harness makes A unreadable in the temporary copy.

This test has no device-write path and does not stage updates from Nasfloe
itself. It does not persist release counters, confirm a healthy new boot,
verify authenticity at boot time, or integrate RAUC. The trial-crash test
is separate and forces a reset from the host. Do not use the test manifest
or test keys as a production update format.

## Read-only slot observation in the A/B guest

Run the standalone utility inside the booted development fixture with
`sh /path/to/guest_slot_preflight.sh`. It reads `/proc/cmdline` and
`/sys/block` using the guest's shell, cat, and awk. It takes a second
snapshot before reporting the result and does not open a block device.

A result with status `observed` and exit code 0 reports the guest's A/B
boot marker, the corresponding partition number and kernel major:minor,
and the other slot's identity on the same visible disk. The utility expects
one visible partitioned disk with the fixture's four partition names,
numbers, and sector extents. An unpartitioned disk does not participate.
The report includes the parent disk's major:minor and kernel disk sequence
to identify the observed disk instance.

Missing, duplicate, or unsupported boot markers, layout mismatches,
multiple partitioned disks, incomplete reads, and changed snapshots yield
exit code 1 and null slot identities. The boot marker and partition metadata
are development fixture observations. The utility does not establish boot
provenance, validate slot contents, or say whether a slot is safe to modify.
`mutations_authorized` is always false. This utility takes no update bundle
or release policy and does not extend the host signature check or install
an update command in the image.

```sh
python3 -B -m unittest discover -s tests -p 'test_guest_slot_preflight.py' -v
```

The deterministic tests run the same entry point with `--fixture-root` and
supply synthetic procfs and sysfs inputs. These reports carry
`source=fixture_input`. The default entry point uses the live guest paths
and reports `source=guest`.

```sh
sh scripts/build-image.sh
sh scripts/build-ab-fixture.sh
python3 -B tests/qemu_ab_slot_preflight.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

The QEMU harness adds the utility to the initramfs in a disposable copy of
both slots. It runs the default entry point at guest startup and checks the
serial report on the A boot and again after the harness breaks A's FAT boot
sector to force B fallback. The boot helper compares the whole disposable
disk before and after each boot. The harness checks that the source image
is unchanged.

## Offline signed bundle check inside the development guest

The guest entry point is `sh /path/to/guest_update_preflight.sh BUNDLE_DIR`.
Place `guest_slot_preflight.sh` and the compiled `guest_update_verify` beside
it. The QEMU test injects all three into the initramfs. On x86_64 Linux,
the test builds the verifier using a C compiler and the static OpenSSL libcrypto
link flags reported by pkg-config.
The normal Nasfloe image build does not install these tools.

The fixture supplies a pinned 32-byte raw Ed25519 public key in
`/etc/nasfloe/update.pub` and mounts the observed state partition at
`/nasfloe-state` with ext4 options `ro,noload`. The gateway checks the mount's
device number, filesystem type, root, read-only flags and nested mounts.
It compares the slot and mount observations again after verification.
The committed record `/nasfloe-state/update-policy` contains these exact
ASCII lines with a final LF:

```text
nasfloe-state-v1
slot=A
release=9
```

The bundle directory contains `manifest`, its 64-byte detached Ed25519
`signature` and a 16 MiB `slot.img`. Sign these exact ASCII bytes, with a final
LF, replacing the digest with the 64 lowercase hexadecimal SHA-256 digits:

```text
nasfloe-guest-update-v1
board=qemu-x86_64
target=B
release=10
size=16777216
sha256=<payload digest>
```

The target must match the observed inactive slot. The committed slot must match
the running marker. Release counters use one to nine canonical decimal digits
and the signed release must increase. Each input file is read from a single
read-only regular-file descriptor. Success reports `mutations_authorized=false`.
The check assumes trusted guest code, kernel observations, committed state,
and stable local directory ancestry. It establishes neither firmware
provenance nor protection against restoring an older state partition.
The report describes the bytes checked during this invocation.

```sh
python3 -B -m unittest discover -s tests -p 'test_guest*preflight.py' -v
# With a built out/images A/B fixture, kernel, initramfs and out/host/sbin/debugfs:
python3 -B tests/qemu_guest_update_preflight.py
```

The QEMU harness uses direct kernel boot, supplies the A marker, and reads
the actual guest sysfs layout and read-only ext4 state. It signs test manifests
with ephemeral keys and exercises a valid bundle, wrong signer, signed active
target, truncated slot and incorrect digest. After each invocation it compares
the SHA-256 of the complete disposable disk with the starting hash, then checks
the same hash from the host and rechecks the original fixture. The earlier
UEFI slot-observation test covers marker selection through firmware.

## Applying a checked candidate to the disposable B slot

```sh
python3 -B -m unittest discover -s tests -p 'test_ab_preflight_stage.py' -v
```

This host test uses the guest shell entry point with synthetic procfs, sysfs,
mount and committed-state inputs. Each rejected bundle goes through the same
preflight-to-stage call as the valid bundle. The test compares the entire GPT
image hash after a wrong signature, signed active target, incomplete payload,
digest mismatch or replay. It also checks that swapping the A/B partition UUIDs
blocks the host write even if the guest observations pass. A successful run
reads back all 16 MiB of B and checks every byte before and after B by SHA-256.

With the A/B Buildroot fixture, QEMU and matching OVMF files available, run:

```sh
python3 -B tests/qemu_ab_promote.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

Before staging each bootable candidate, this harness seeds the release-9 A
policy in the temporary disk's ext4 state partition and runs the signed
guest checks against that disk. The direct-boot preflight supplies an A
kernel marker. The host retains the same immutable payload used to build
the guest bundle, checks the complete image hash after preflight, and
binds the host writer's partition UUIDs to the guest fixture geometry.
It applies the existing host signature check for the test-only write to B.
Subsequent OVMF boots exercise the unarmed A boot, B trial, health rejection
and rollback to A, and healthy B promotion. Add `--watchdog` to include the
hung-trial recovery case. The promotion fixture owns its ephemeral signer and
disk copies. Its seeded policy models the starting release only.

### Inspect the running slot against a signed pending image

On a native A/B boot, an administrator can explicitly run:

```sh
nasfloe-update-status --booted-proof
```

The read-only check requires the full, read-only ext4 root and its
read-only sibling state partition. It reads `update-pending`,
`update-pending.manifest` and `update-pending.sig` from that state mount.
The signature is checked with the running image's installed policy key,
not a key from persistent state. The record, signed manifest and installed
policy must agree on the release, and the running slot must be the slot
named in the record. The signed size must equal the entire booted
partition; its SHA-256 is streamed from the matching block device, not
from a payload file. The observer checks device and mount identity again
before returning a positive result. Normal status does not read the
entire partition.

`booted_payload=verified_under_running_policy` means only those bytes
match that signed manifest under the already-running policy. Missing
files or a mismatch give `booted_payload=unverified` and exit 1.
Both outcomes report `boot_attempt=unverified` and
`update_apply=unavailable`. The verifier pins the state directory and
rechecks the three proof records after reading the slot; this detects
visible changes, not a race-free or authenticated filesystem snapshot.
For local administration, `nasfloectl recovery --booted-proof --json`
returns the same three verdict fields and `schema: 1`, as one JSON
object. Exit 0 means a report was returned, not a successful proof.
Without the native observer the JSON reports both observations as
unverified. The command is foreground only, has no `--local` socket
mode, and never supplies update authorization. Normal recovery status
does not hash either slot.

This is for the native
v1 manifest format (not a verifier for RAUC bundle signatures). It neither
creates the records nor authorizes a write. The pending attempt ID and slot
field are not signed, so this check does not prove a fresh update attempt,
an authenticated boot chain, GRUB's consumed flag, or a rollback floor.

The disposable OVMF test seeds state on temporary image files only:

```sh
python3 tests/native-smb-ab-uefi.py BUILD OVMF_CODE OVMF_VARS \
  --signed-stage --candidate-verify --booted-proof
```

It boots the signed B image with two different pending attempt IDs using
the same signature and asserts that neither attests a trial. It also
checks old-slot, missing manifest,
invalid signature, mismatched pending digest, and mismatched running
payload cases. The test runner compares the complete disks before and
after the read-only guest boot.

The native GRUB rollback fixture can also run with `--trial --ready`:
each host-side arming of the disposable virtual disk gets a new ID. The
fixture loader passes that ID to Linux only after saving and rereading
the consumed flag. The harness checks the actual kernel command line,
then verifies that the automatic prior-slot reboot has no trial ID.
Missing, zero, truncated, and noncanonical trial IDs keep the prior slot
and do not change the image. The exact disk comparison still requires
GRUB to change only the single consumed-flag byte. This is test
instrumentation, not replay protection: the ID lives in unsigned GRUB
state and does not authorize promotion. Stock boot and the RAUC fixture
do not use this ID.
