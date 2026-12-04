# Offline RAUC build lab

This is an opt-in configuration to test an updater in QEMU. No standard
Nasfloe profile enables it. It does not install anything on a host or guest,
start a service, or create a release or a trusted key.

The pinned Buildroot 2025.02.20 source packages RAUC 1.13. Its package
selects OpenSSL and GLib. The lab also requests libmount for GLib's mount
detection and GRUB target tools. A separate kernel fragment adds loop,
device-mapper verity, SquashFS with zlib, and SHA-256 without replacing
the normal native profile's kernel fragment. See [RAUC's integration
requirements](https://rauc.readthedocs.io/en/v1.13/integration.html).

Use the verified Buildroot source and a new output directory:

```sh
scripts/configure-rauc-lab.sh /path/to/buildroot-2025.02.20 "$PWD/out-rauc-lab"
make -C "$PWD/out-rauc-lab" rauc host-rauc linux
```

The host-side smoke test checks a trusted bundle, an unrelated signer and a
changed payload. It creates its own temporary certificates and files and
never runs an install. It needs OpenSSL, RAUC 1.13 and the matching SquashFS
commands on PATH. For the Buildroot host build:

```sh
PATH="$PWD/out-rauc-lab/host/bin:$PATH" python3 -B tests/rauc-bundle-lab.py
```

The build targets produce tools and a kernel, not an installer or a NAS
image. Passing the host test does not verify guest dm-verity or A/B recovery.
The diskless kernel probe is separate from the host bundle test. It uses the
same existing initramfs for a stock-kernel negative control and for a lab
kernel built with the fragment above:

```sh
python3 -B tests/rauc-kernel-probe.py \
  --stock-kernel /path/to/stock/bzImage --lab-kernel /path/to/lab/bzImage \
  --rootfs /path/to/stock/rootfs.cpio.gz --cc /path/to/target/x86_64-linux-gcc
```

It checks loop, SquashFS, SHA-256 and the registered kernel verity target via
a read-only device-mapper query. It attaches neither disks nor networking.
In the 256 MiB direct-boot regression on Linux 6.12.117, stock lacked loop
support and the lab exposed verity 1.10.0. The lab kernel was 6,775,808 bytes
versus 6,669,312 bytes stock. MemAvailable was 147,688 KiB in this specific
early initramfs probe, not a Nasfloe idle memory or installer measurement.
The probe does not mount a verity bundle, use an installed updater or
test any update state transition.

The on-target file verification fixture loads the actual Buildroot RAUC
binary, its dependent libraries and the target `unsquashfs` into a private
RAM-only test root. It needs a stock native initramfs built for the same
toolchain; no virtual disks, network interfaces or private signing keys are
attached to the guest. Build the host bundling tool and both target programs
before invoking the fixture:

```sh
make -C "$PWD/out-rauc-lab" host-rauc squashfs rauc
PATH="$PWD/out-rauc-lab/host/bin:$PATH" python3 -B tests/rauc-guest-bundle-lab.py \
  --kernel /path/to/stock/bzImage --rootfs /path/to/stock/rootfs.cpio.gz \
  --target "$PWD/out-rauc-lab/target"
```

This uses RAUC's file verification and extraction, not a kernel-backed bundle
mount or a call to `install`. In the 256 MiB direct-boot run, a trusted bundle
extracted to the expected SHA-256; an unrelated keyring and a changed
payload were both refused without creating a payload file. The unstripped
fixture added about 6.55 MiB compressed to stock initramfs. MemAvailable
after the checks was 132,108 KiB (not an installed system's idle RAM).
The successful isolated build used Buildroot 2025.02.20 with its existing
GCC 13.3/glibc toolchain as a preinstalled external toolchain; OpenMP is
available and native RPC is not. Neither default build configuration nor
on-device update behavior was changed.

Add `--verify-mount` and use the lab kernel rather than the stock one to
exercise RAUC's development-only `mount` command against the same bundle.
This mode allows only verity bundles and requests a complete dm-verity
precheck. It requires a read-only SquashFS mount backed by a device-mapper
device, checks the mounted payload's SHA-256 and unmounts it. It also checks
that a wrong signer or a corrupt data block leaves no bundle mounted. The
test has no update slots, physical disks, network or signing keys in the
guest and does not call `install`.

In the 256 MiB mount test, the stock kernel refused the authentic bundle at
`/dev/loop-control`; the lab kernel mounted it and reported 140,048 KiB
MemAvailable after the checks. This is a single measurement in the RAM-only
fixture, not an installed image's memory requirement.

The rebuilt lab kernel was also exercised separately in the native 256 MiB
OVMF A/B fixture, booting entirely from its GPT disk. The signed-stage and
trial harness checked the inactive-slot bytes, a B-only panic and automatic
reboot to A, and preservation of the existing state. That harness stages
with Nasfloe's test machinery, **not** with RAUC. These tests validate the
kernel and bundle path separately; they do not prove that RAUC can stage a
real Nasfloe update or safely change the boot choice.

### Slot mapping on a native disk

Run the read-only slot-status fixture from a current native Buildroot output
and the RAUC target build. It generates temporary GPT images and boots them
with OVMF, without injecting a kernel or attaching a network. It loads the
RAUC executable and dependencies from a second, read-only fixture image
instead of adding it to a shipped root filesystem:

```sh
python3 -B tests/rauc-native-slot-status.py \
  --native-build /path/to/native-buildroot-output \
  --rauc-target "$PWD/out-rauc-lab/target" \
  --ovmf-code /path/to/OVMF_CODE_4M.fd --ovmf-vars /path/to/OVMF_VARS_4M.fd
```

The fixture matches the mounted root, its sibling partition, and the GPT
extents and ext4 identities of the host-built image. It then checks RAUC's
reported booted and inactive slots against Nasfloe's read-only observation.
Without the booted partition's PARTUUID symlink, RAUC must refuse to report
slot status rather than assume that its first configured device is active.
The aliases here live in the VM's devtmpfs, and a second copied fixture
changes the loader order to observe B. Neither action is RAUC activation.
Both observed boots must leave the complete system disk and the separate
read-only image unchanged. This mode never calls `install`.

### Staging in a disposable guest

Add `--host-rauc "$PWD/out-rauc-lab/host/bin/rauc"` to the command above
and use a native build with the lab kernel to exercise RAUC's actual
`install` path. This test creates a verity bundle containing a test copy
of the 80 MiB B filesystem. The private signing keys stay on the host.
The system config uses `bootloader=noop`, `activate-installed=false`, a
RAM-only status directory, and requires the verity precheck. These
settings are specific to this fixture, not a bootloader integration.

The guest first verifies its mounted root and shared state, identifies the
inactive sibling, and checks that an inactive slot with a live read-only
mount is withheld by Nasfloe's preflight before RAUC is called. It then
requires an unrelated signing key and a corrupt payload to be rejected,
checking the entire guest system disk for changes after each attempt.
For a good bundle it checks the staged slot SHA-256. The host independently
requires a byte-for-byte match across the whole GPT image, substituting
only the B extent. The reboot must still choose A, and the shared state
marker must survive. A separate copy explicitly booted into B by the host
checks that the actual staged filesystem is bootable and contains the new
marker. That last boot is **not** an updater-driven activation.

Add `--exclusive-busy` to test a different case from the live mount:
Nasfloe's read-only observation still identifies B as inactive, but a
second process holds a read-only exclusive claim on the verified B
device. The claim checks its block device number, parent disk sequence
and capacity, and has a bounded lifetime. A trusted bundle must reach
RAUC's slot writer and fail with `Device or resource busy` for that exact
device. Both guest and host check the entire disposable disk for changes.
The normal staging boot then uses the same bundle without the contender.
This tests cooperating Linux exclusive opens; it does not block arbitrary
raw I/O or bind RAUC's future opens to the observer's device identity.

Add `--mid-write-cut` as well to test interruption of the actual staging
write. A throttled, write-through disposable system disk makes the cut window
observable. After the guest announces the trusted install, the host waits for
QEMU block statistics to report at least 8 MiB completed in the first half of
B, then kills its own QEMU process. The test must observe a mix of old and new
differing sectors and no changes anywhere outside B. A late marker in a
verified free ext4 block distinguishes an incomplete write even when most
of the old and new filesystems are identical. The next UEFI boot must still
choose A and read the original settings. A separate boot retries that same
signed bundle against the interrupted image, verifies all 80 MiB, and checks
that the completed B boots in the existing host-selected fixture.

In the 256 MiB VirtIO/OVMF run, QEMU reported 8,388,608 bytes written
when cut. The independent 252,727,296-byte disk comparison found seven
changed sectors matching the new image and three still matching the old
image among the sectors that differ, all within B. The cold A boot had
212,880 KiB MemAvailable at the read-only status check. The signed retry
matched the whole 80 MiB B extent, and a copied staged B then booted over
SATA with the existing settings.

Add `--trial-after-stage` to chain the existing disposable GRUB trial
fixture to the actual RAUC-written image. It arms one B boot, deliberately
fails B's init, and requires the same VM to restart into A and read the
original settings. The host verifies that consuming the trial changed only
its one flag byte. Missing, invalid, and previously consumed flags stay
on A; subsequent cold boots also stay on A. Run it together with
`--mid-write-cut` to cover interruption, retry, and failed trial in one test.

Run the baseline command with `--host-rauc` and `--reverse-stage` to
exercise the other direction: boot B, confirm A is the inactive sibling,
and stage a signed bundle onto A. The host permits a write only across
that full A extent, and verifies that the rest of the disk is unchanged.
The next boot must still choose B and the original settings must survive.
Only a separate host-selected copy boots the rewritten A to check its
release marker. Combine `--reverse-stage` and `--mid-write-cut` to
interrupt the real write to A, verify a mix of old and new sectors only
in A, cold-boot B without altering the disk, and retry the same signed
bundle. The completed A is again checked on a separate host-selected
copy. Adding `--trial-after-stage` forces the rewritten A's init to
fail, then checks that the same VM reboots to B with unchanged state
and that the sole trial write was one byte in the test EFI flag.
This is not a production A/B switch or in-guest boot acknowledgement.

The interruption test models loss of a QEMU process, not loss of a physical
drive's volatile cache. A test-only GRUB config and host-armed flag are not
RAUC-controlled activation or a production updater.

The harness has no live storage or network and exposes no install command
in standard Nasfloe. The read-only preflight is not a production exclusive
block claim or an anti-rollback policy. Production staging and activation
still need race-safe exclusion, signing policy, the reverse-direction and
trial failure scenarios, and a verified boot-state adapter.

Before considering a new update command:

1. Extend the disposable staging test with wrong-board and stale-release
   cases without weakening the signature/verity checks.
2. Exercise failed trials, interrupted staging, and interrupted
   acknowledgement in both directions in a disposable UEFI VM.
   The separate RAUC-format trial below exercises the boot variables;
   production activation and acknowledgement are not covered.
3. Bind the chosen target to the uniquely verified inactive slot on the
   actual boot disk. Reject busy or ambiguous devices and compare staged
   bytes. Keep the state and user-data partitions outside the update slots.
4. Confirm the real settings schema and service health before marking an
   update good; demonstrate that rollback preserves user data and settings.
   Measure image size and memory before modifying any default profile.

No physical-disk installation, production update or Secure Boot support is
provided by this lab.

### Observe the GRUB backend without selecting a slot

Use the lab kernel with VFAT support, a native Buildroot output containing
the matching host GRUB tools, and the target GRUB of the same architecture
and C library as the native root. Explicitly provide the target executable:

```sh
python3 -B tests/rauc-native-slot-status.py \
  --native-build /path/to/native-buildroot-output \
  --rauc-target "$PWD/out-rauc-lab/target" \
  --ovmf-code /path/to/OVMF_CODE_4M.fd --ovmf-vars /path/to/OVMF_VARS_4M.fd \
  --grub-status-target /path/to/target/grub-editenv
```

This separate mode cannot be combined with staging. The VM attaches the
entire system disk read-only and checks the sibling ESP's location, the
environment block's hash, and both slot identities. RAUC's actual GRUB
backend reports the primary independently of the mounted root. The cases
cover running A with B primary, running B with B primary, and running B
with B's try flag set and A primary. A missing environment cannot report
either slot as primary. The fixture mounts the ESP read-only and verifies
the full disk and the separate fixture media remain byte-identical across
each run.

The host seeds the environment files and chooses the booted slot. GRUB
does not yet consume these variables at boot in this test, and no RAUC
activation, trial counter write or mark-good is performed. This is not a
production updater or a recovery guarantee.

In the 256 MiB OVMF/VirtIO runs all three cases reported the expected
primary; removing the environment yielded no primary in every case.
MemAvailable after the checks was 212,508–212,660 KiB on these guests.
The GPT test disk was 252,727,296 bytes and the lab kernel 6,820,864 bytes.
These are test measurements, not minimum hardware or release image sizes.

### Exercise automatic GRUB rollback with RAUC-format flags

Add `--trial-after-stage --rauc-grub-trial` to the signed staging
command above. Run once with the default A→B direction and once with
`--reverse-stage` for B→A. This selects a test-only GRUB config using
`ORDER`, `A_OK`, `A_TRY`, `B_OK`, and `B_TRY`, the same variables
used by the [RAUC 1.13 GRUB example](https://github.com/rauc/rauc/blob/v1.13/contrib/grub.conf).
The known-good slot for each direction
is fixed by the fixture. This is not a generic GRUB config to install
on a NAS.

The fixture boots the verified RAUC-written image. In a separate
disposable clone it tests the previous boot before activation. The
pinned host RAUC then runs [`status mark-active other`](https://rauc.readthedocs.io/en/v1.13/using.html#manually-switch-to-a-different-slot)
against a private regular-file GRUB environment and two empty file
placeholders. The slot override comes from the prior guest boot already
verified by the harness. RAUC must move the staged slot to the front and
set `OK=1` and `TRY=0`, without changing the known-good slot. The
harness copies that exact environment back to its disposable clone and
checks that no bytes outside the environment block have changed.

GRUB must persist and reread the try flag before it starts the
candidate. A kernel panic automatically returns to the prior slot in the
same VM, then a fresh boot verifies the fallback persists. After arming,
the entire cloned disk must match the expected bytes with only the
single try-flag byte changed. The original staged image and auxiliary
media must remain unchanged.

The trial is not attempted on a read-only ESP; the known-good slot
boots instead. The fixture also rejects a missing or invalid
environment and a state with both slots marked bad, without writing
the disk or choosing a slot. With the prior slot first or the
candidate marked bad, the prior slot boots normally. RAUC does not run
from the booted NAS, and the fixture never marks a candidate good.
There is no production updater or automatic repair of a damaged
environment.

### Verify candidate health before confirming the disposable trial

In the same signed staging command, also pass `--rauc-grub-confirm`.
Run it in both directions (the second command adds `--reverse-stage`).
This opt-in fixture first proves automatic rollback as above. A candidate
that reaches login but reports a mismatch with the release expected by an
independent read-only observer disk is not confirmed. A fresh boot must
return to the previous slot.

Confirmation requires the exact candidate boot, the expected mounted
root and read-only shared state, the preserved settings sentinel, the
expected staged release and the late observer completion. The host then
runs pinned RAUC `status mark-good booted` against its private environment,
requiring the candidate's consumed try flag to be cleared and the old
slot's flags to stay unchanged. The host persists that result and a
fixture-only confirmation token identifying the slot, root PARTUUID and
release in one environment block. A second change to the block is not
needed to enter confirmed mode. Two independent OVMF cold boots must
boot the confirmed slot with no additional writes and recheck health.
The entire original staged disk, shared settings, and observer media
must remain byte-identical.

The confirmation token is not a cryptographic boot measurement. The test
does not demonstrate atomicity under a torn ESP write, healthy startup of
real services on a NAS, or guest-initiated promotion. The token and the
test GRUB configuration are not production artifacts.

In the disposable confirmation case, the booted guest also reads the
active slot's full SHA-256 and a read-only mount of the ESP on that root
disk. It compares the root digest, selected slot and ESP geometry with a
separate read-only test medium created from the same payload used for the
verity bundle. An incorrect expected root digest or ESP start must withhold
confirmation and fall back on the next boot. The observer distinguishes a
consumed try flag from an already-confirmed block with the exact fixture
token. It neither runs RAUC mark-good nor writes to either partition.
This binds the checks in the VM fixture, not a trust chain on a real NAS:
the independent expectations are supplied by the test harness, the ESP is
a same-disk GPT sibling rather than proof of firmware boot provenance, and
the host still performs the only confirmation write.
