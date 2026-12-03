# Native SMB development profile

`native-smb_defconfig` builds the Nasfloe x86-64 QEMU image with Buildroot's
Bootlin glibc toolchain and Samba 4.22.11. The stock image uses musl.
The additional profile has one read-only share, `fixture`, containing a marker
under `/srv/native-smb`. It accepts the explicitly enrolled `nasfsmb` account
over SMB3 with encryption and signing required. The packaged configuration
binds to IPv4 loopback on port 445. The post-build hook removes the upstream
SysV script that would start smbd and nmbd at boot.

## Build and check the sources

Run from the Nasfloe repository root on a Linux x86-64 Buildroot host.
Use a separate output directory. Place the release tarball named by
`scripts/versions.env` in `.cache/`.

```sh
. scripts/versions.env
archive="$PWD/.cache/buildroot-$BUILDROOT_VERSION.tar.xz"
work="$PWD/.cache/native-smb"
mkdir -p "$work"
printf '%s  %s\n' "$BUILDROOT_SHA256" "$archive" | sha256sum -c - &&
    tar -xf "$archive" -C "$work"
src="$work/buildroot-$BUILDROOT_VERSION"
make -C "$src" O="$work/out" BR2_EXTERNAL="$PWD/buildroot-external" native-smb_defconfig
make -C "$work/out" BR2_DL_DIR="$work/dl" source
python3 tests/native-smb-sources.py "$archive" "$work/dl"
make -C "$work/out" BR2_DL_DIR="$work/dl"
```

The Python 3.11+ checker can run offline against a read-only cache. It verifies
the release, unpacks it into a temporary directory, resolves the profile with
Buildroot's `show-info`, and checks each unique remote input against the release
hash files. It reports missing or mismatched archives and exits nonzero on
either condition. The local `nasfloectl` source comes from this checkout.
The glibc Rust standard library and the glibc cross-toolchain are separate
downloads from their stock musl equivalents.

## Enroll and serve inside a disposable guest

For a manual test, boot the native kernel and initramfs with serial access,
no disks, and no NIC. The development shell requires explicit `rdinit` because
the normal image locks the root account.

```sh
qemu-system-x86_64 -machine q35,accel=tcg -m 512 -nodefaults \
    -display none -serial stdio -monitor none -nic none -no-reboot \
    -kernel "$work/out/images/bzImage" -initrd "$work/out/images/rootfs.cpio.gz" \
    -append 'console=ttyS0 rdinit=/bin/sh'
```

In that guest shell, initialize the volatile filesystems and loopback, enroll
the reader at the password prompts, and explicitly start the foreground
service in the background for the client test.

```sh
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mount -t tmpfs tmpfs /run
ip addr replace 127.0.0.1/8 dev lo
ip link set lo up
native-smb enroll
native-smb serve &
smbclient //127.0.0.1/fixture -U nasfsmb --client-protection=encrypt \
    -c 'get marker.txt /tmp/marker.txt'
cat /tmp/marker.txt
poweroff -f
```

Enrollment lives in `/run/native-smb` for the current boot. It leaves the
daemon stopped. The Unix identity has a locked password and a disabled login
shell. This profile exercises a packaged test share. Persistent accounts,
managed data-volume shares and LAN interface selection require further
integration.

## Test two guests

```sh
python3 tests/native-smb-qemu.py "$work/out/images"
```

Set `QEMU` to an x86-64 QEMU executable if needed. The test boots two copies
of the profile with distinct serial logs in
`$work/out/test-logs/native-smb-512MiB`. Optional `--ram 128` and `--ram 256`
change the allocation per guest and write to separate log directories. An
inherited Unix socketpair connects their virtio NICs. The server checks
boot and enrollment for unexpected daemons, then checks authenticated reads
and the actual listener address using the shipped loopback configuration.
For the remote phase the guest changes its own temporary interface binding
to 192.0.2.1. The client checks a marker read, a denied write, anonymous
access denial, and rejection of SMB2. The credential is generated for that
run and both guests and their credential overlay are disposable.

## Verify a data volume across cold boots

```sh
python3 tests/native-smb-persistence.py "$work/out/images"
```

This regression also needs host `mkfs.ext4`. It creates a temporary regular
file and formats it as ext4; it does not accept a host device as an input.
The same `--ram` option controls the allocation per server and client guest.
Two distinct server processes boot from the same clean kernel/initramfs and
attach that same virtual data disk. The first server enrolls two Samba
accounts and allows the writer to upload a generated 64 KiB file. The second
server uses the persisted Samba databases, without re-enrolling either
account. In each boot a separate client on a private socketpair reads
the file with the reader account, compares the bytes and prints its SHA-256.
It also checks that the reader cannot write and that the writer can. The
server verifies the file and share directory owner, then unmounts cleanly.

The persistence configuration is injected only into this regression. It
proves the native Samba backend can retain the test accounts and real files
on an ext4 data volume. It does not turn on persistent enrollment, filesystem
ACL editing, managed shares, or LAN listeners in the shipped profile.

### Native profile RAM check

The x86-64 QEMU q35/TCG test uses two vCPUs per guest and a private
two-guest link. For the tested kernel 6.12.117 and Samba 4.22.11 build
(21,673,011-byte compressed initramfs), the following is reproducible:

| RAM per guest | Authenticated loopback and isolated client | Ext4 permissions and two cold boots |
| --- | --- | --- |
| 512 MiB | Pass | Pass |
| 256 MiB | Pass | Pass |
| 128 MiB | Initramfs fails to unpack | Initramfs fails to unpack |

At 128 MiB the serial log reports `Initramfs unpacking failed: write error`
and init cannot load `libtirpc.so.3`. The 128 MiB test therefore fails
before Samba starts; it is not evidence of Samba's steady-state RAM usage.
At 256 MiB, the server reported 145,056 and 149,544 KiB of `MemAvailable`
during the two persistence boots in one run. These are Linux samples, not
RSS or peak consumption. This result describes the optional native profile,
not the minimal core, and is not a minimum-RAM guarantee on real hardware.

### Disk-backed system at 128 MiB

The optional native defconfig also generates an 80 MiB `rootfs.ext4`.
Use it for the disposable no-initramfs regression:

```sh
python3 tests/native-smb-persistence.py "$work/out/images" --ram 128 --disk-root
```

This variant needs host `debugfs` as well. The runner copies the generated
ext4 image into a private temporary directory and adds a test-only init
and credentials. It attaches that copy read-only to both guests and keeps
the writable data disk separate on the server. It verifies the system
disk's SHA-256 before and after the tests. Guest init places temporary
configuration and logs on tmpfs, and the guest serial logs are separate
from the initramfs tests in `test-logs/native-smb-disk-128MiB`.

Both cold boots passed at 128 MiB per guest, including authenticated SMB3
reads, writing with the writer account, denied writes with the reader
account, and unchanged payload SHA-256. The server had about 79 MiB of
`MemAvailable` during both persistence boots. Unlike the initramfs path,
the disk-backed path doesn't unpack the full userland into RAM at boot.
This is a QEMU regression using direct kernel boot and test-only init;
it is not a minimum-memory claim for real hardware.

### Normal disk boot through UEFI

After building the optional profile, build a **development disk image**
and validate it with QEMU and OVMF (not Secure Boot):

```sh
./scripts/build-native-smb-uefi.sh "$work/out"
./tests/native-smb-stock-uefi.sh "$work/out" /path/to/OVMF_CODE_4M.fd /path/to/OVMF_VARS_4M.fd
```

The builder creates a regular file in the Buildroot output directory. It
includes a FAT32 EFI partition and the readonly ext4 system, with independent
GPT IDs for each build; the raw disk image is not byte-reproducible. GRUB
selects the system by partition UUID and disables ext4 journal replay.
BusyBox starts its normal init and keeps runtime state in RAM. The SMB service
is not started, and root remains locked. This is not a USB installer and
does not support persistent account setup, OS updates, or Secure Boot.

The test boots the unmodified image on QEMU SATA and a separate throwaway
copy on QEMU VirtIO with a late observer (no alternate PID 1). Both have
no network adapter, reject a console root login, and keep the disk hash
unchanged. The observer checks that the root rejects writes, `/run` and
`/tmp` are writable tmpfs, and Samba processes and listeners are absent.

At 256 MiB, both boots passed (observer: 215,652 KiB of `MemAvailable`
in one sample). The same firmware path at 128 MiB failed in the EFI
stub before Linux booted, even though the direct-kernel SMB regression
above runs at 128 MiB. This is a property of the tested QEMU/OVMF and
kernel setup, not a real-hardware memory guarantee.

## Inspect an explicitly mounted data volume

Inside the optional profile, run the following command after mounting the
development data disk at `/data`.

```sh
native-smb preflight /data
```

Exit status zero records a point-in-time observation of the layout used in
the persistence regression. The command reads mount information and filesystem
metadata. Enrollment and service startup remain separate administrator actions.

The supported volume is an ext4 filesystem labeled `NASFSMBTEST`, occupying a
direct, unpartitioned disk. Its filesystem root must appear exactly once in
the current mount namespace, at `/data`, with `nodev,nosuid,noexec`. Both
read-only and read-write mounts can be inspected. Nested mounts, bind aliases
(including an alias of `/nasfloe-state`), stacked devices, partitioned system
media and the `NASFLOE_STATE` label fail the check.

| Directory | Numeric owner and group | Mode |
| --- | --- | --- |
| `/data` | 0:0 | 0755 |
| `/data/private` | 0:0 | 0700 |
| `/data/share` | 1200:1200 | 0755 |

The helper opens each directory without following symlinks and checks its
mount ID. It rejects extended attributes (including stored POSIX ACLs) and
filesystem flags other than extents and directory indexing. It does not
inspect share contents. A successful observation grants no authority to
modify the disk or start a listener.

To run the regression on a rebuilt native image, use a Linux host with QEMU,
Python 3.11+, `mkfs.ext4` and a temporary directory supporting user xattrs.

```sh
python3 tests/native-smb-preflight.py "$work/out/images"
```

The test boots one guest with networking disabled and two temporary regular
files as snapshot-backed disks. It checks both accepted mount modes, checks
that each rejected layout fails for the expected reason, and verifies the
backing-file digests after shutdown.

### Opt-in read-only state layout

`./scripts/build-native-smb-uefi.sh "$work/out" --with-state` creates a
separate `nasfloe-native-smb-x86_64-uefi-state.img` with a blank 16 MiB
ext4 partition. The default two-partition image and USB fixture remain
unchanged. Adding a state partition is not a migration path for an existing
disk; the builder formats only a newly created local image file.

Early boot derives the system device from the **actually mounted** read-only
ext4 root, then considers only its own third sibling partition. It checks
geometry, device numbers, and the ext4 filesystem UUID pinned in the loader
before mounting at `/run/nasfloe-state`. It does not scan other disks or fall
back to a label. An absent option is a no-op; a missing or mismatched state
partition leaves the system booting without state.

The mount uses `ro,noload,nosuid,nodev,noexec`. The
[Linux ext4 documentation](https://docs.kernel.org/admin-guide/ext4.html)
explains why `ro` alone would still allow journal writes. The setup does
not read configuration from state, trust user files, replay a dirty journal,
or persist anything yet. UUIDs identify provisioned media; they are not
proof of authenticity. This is neither A/B integration nor a physical installer.

Run `tests/native-smb-state-uefi.sh "$work/out" CODE VARS` with OVMF
to exercise the normal boot path. A late observer is inserted only in the
throwaway test copy. The test checks restricted mounts, no writes to the
state partition, rejection of wrong or ambiguous boot UUIDs and absent
partitions, and the unchanged whole-disk hash on every boot.

### Native ext4 A/B loader fixture

```sh
./scripts/build-native-smb-ab.sh "$work/out"
python3 tests/native-smb-ab-uefi.py "$work/out" /path/to/OVMF_CODE_4M.fd /path/to/OVMF_VARS_4M.fd
```

The separate `nasfloe-native-smb-x86_64-uefi-ab.img` is a development
image only. It has a 64 MiB ESP, two independent 80 MiB ext4 systems
(partitions 2 and 4), and a shared 16 MiB ext4 state partition (3).
Each system contains its own kernel and has distinct GPT and ext4
UUIDs. The builder modifies temporary filesystem copies, verifies the
kernel bytes it inserted, and checks both copies with `e2fsck -fn`.
The usual single-system and opt-in state images are unchanged.

GRUB loads A's kernel from A itself, then B's kernel from B itself if
A's cannot load. Both are found on the disk containing the active
ESP, not by scanning other disks or assuming `hd0`. The selected
system is passed by PARTUUID; Linux mounts it read-only with journal
replay disabled. Both boot entries pin the same state filesystem UUID. Startup checks
the running slot against the actual read-only root partition and its
image marker, then checks that the 16 MiB state device sits between
the two 80 MiB systems on that same disk. Only that device may be
mounted, read-only with journal replay disabled. Neither slot reads
or writes settings yet. The root account remains locked and SMB
remains stopped.

The OVMF test boots A normally and boots B from a disposable copy with
only A's ext4 header cleared. It checks that both boots read the same filesystem UUID from partition 3,
without changing either slot or state. A mismatched slot argument
refuses state while allowing normal boot. It also checks that clearing both slot
headers reports no bootable slot without starting Linux, even with an intact
decoy disk attached. It checks
both GPT copies, individual partition hashes across the injected
failure, and whole-disk hashes before and after boot. This proves
pre-kernel loader fallback only. A kernel that loads but fails later,
or a damaged ESP, still needs recovery.

To exercise signed staging on a disposable host-side image, append
`--signed-stage` to the Python command above (requires Python
`cryptography`). The test verifies the exact bytes in memory using the
host preflight format and a freshly generated Ed25519 test key. It
rejects tampered data, a different signer, a different board, and a
non-increasing release, comparing the full disk hash after each
rejection. It also stops a test write halfway through B, before arming
a trial. The partial slot fails the signed payload check and the VM
cold-boots the unchanged A through OVMF. The boot leaves the whole disk
unchanged, including the ESP and shared state. This simulates an interrupted
write, not physical power loss. The test then stages the full 80 MiB
candidate into B only and reads it back. Hashes of all bytes outside B must match, including A, the
state partition, and the ESP. A still boots as the default; on a
separate fault-injected copy B boots with the candidate marker and the
same read-only state filesystem. This is not an in-OS updater:
no installed-device writer, boot-health acknowledgement, promotion,
state migration, or physical installation is provided.

To also exercise one-shot rollback after a post-kernel B failure, use
`--signed-stage --trial`. This installs a separate **test-only** GRUB
configuration into a private copy of the staged disk. On that disk,
GRUB reads its own ESP's environment block, consumes the trial before
loading B, and checks that the consumed value reads back. Missing, invalid, or
unarmed metadata selects A. The fixture injects failure after B's
read-only ext4 root mounts, by starting a test init that exits. On
the next cold boot, and again on a second cold boot, A reaches login
with the same read-only state. The full disk checksum must differ
from the armed test copy only at one flag byte within the ESP; the
original staged image is unchanged. The first case deliberately cuts
power on the panic. The fixture does not test a watchdog,
persistent health acknowledgement, promotion, or power loss during
the flag write. Nothing here writes an installed system.

The same command also repeats the test with a two-second **trial-only**
kernel panic timer. In one uninterrupted QEMU process, the serial
transcript must show exactly one B trial and panic, the kernel's
timed reboot, and A reaching login with its original read-only state.
The test compares all disk bytes again and performs a further cold
boot of A. This covers kernel panics that reach the panic handler, not
hangs, failures before the timer is active, or a hardware watchdog.

Add `--ready` after `--signed-stage --trial` for the separate
host-observed promotion test. A wrong state UUID lets the staged
system reach login but does not qualify it: only the consumed trial
flag changes and the next boot selects A. With the expected UUID,
the isolated host requires a read-only root and state, the existing
stock checks (including locked root and no SMB), the exact release
marker from B, and B reaching login. Only then does the **test
harness**, not the guest, record that release as bootable in the
throwaway ESP. The loader accepts only an exact release-token match.
Two cold boots must then select B with no writes. Whole-disk hashes
also verify all bytes outside the ESP stay unchanged by promotion.
This does not implement production boot confirmation, authenticated
attestation, a storage write/health check, or in-OS updates.

Add `--guest-ready --candidate-verify` to test a separate, guest-owned
confirmation path. The fixture inserts a test-only boot hook into the signed
B candidate. It runs only for an armed trial and requires a single canonical
pending release number that matches the running image's installed policy.
An intact signed candidate with healthy settings but a different pending
release must reject confirmation before mounting state writable. The
following boot selects A, and the whole-disk hash allows only consumption
of the one-shot trial flag.

The hook also identifies the read-only mounted B root and p3 on the same
virtual disk and checks the expected state UUID, release marker and fixture
settings. The missing-settings test separately verifies the same rollback
and disk-write bounds. The pending number is supplied by the test harness;
this is not boot attestation or a production authorization mechanism.

For the healthy case, the hook briefly mounts only the fixture state
partition writable, syncs a temporary file, renames it to publish the
confirmation, then syncs, unmounts and restores read-only access. The host
does not promote B: on the following cold boots, GRUB reads only the
allowlisted key from the guest's state record and requires a value that
matches both the release and the current lab attempt. A preexisting
acknowledgement for the same release from an earlier attempt cannot
promote B after the new trial panics. In that case the next boot still
selects A, and only the one-shot trial byte changes. The attempt value
is generated per test run and is not a security credential.
The test checks a clean ext4 state, identical fixture settings, no leftover
temporary record, and no writes outside p3 other than the trial flag. Both
subsequent boots must leave the entire disk unchanged. This fixture is not a
production updater or a production health policy.

The same guest test also runs a separate deliberately interrupted trial:
after the temporary acknowledgement is synced, but before the rename,
the guest signals readiness and stops at that line. The harness terminates
QEMU, then cold-boots the same disk with no repair or rearming. GRUB must
select A and A must reach login with the original read-only state. The test
checks that the original settings and the temporary block are intact, there
is no committed acknowledgement, and no byte outside p3 changes except the
consumed ESP flag. An extracted copy of the state is allowed to replay its
journal and is then checked again; this never repairs the boot disk. The
normal success case starts from pristine fixture state again. This tests a
specific pre-rename boundary with QEMU writethrough, not every physical
power-loss timing, device write cache, a hang/watchdog, or real hardware.


A separate trial cuts the same kind of virtual disk after rename and the
second sync, before unmount. It must leave the published acknowledgement
and the original settings readable without any host repair. GRUB must
select B on the interrupted disk, and two cold boots must leave it
byte-identical. Only p3 and the consumed ESP flag can have changed during
the trial. This demonstrates the post-sync boundary under the tested
QEMU cache mode. It does not cover a cut between rename and sync.


The same fixture also simulates a hung B readiness service after the
state has been checked, but before any writable mount or acknowledgement.
Only signed trial B in a private QEMU run arms the emulated i6300esb and
stops its keepalives. The harness requires exactly one WATCHDOG and RESET
event in the same VM process, then A login. Only the consumed ESP flag
may change. A subsequent cold boot must leave all disk bytes unchanged.
This models a stall after the watchdog is armed, not earlier boot hangs
or physical watchdog hardware. Stock Nasfloe does not arm this watchdog.

### Read-only update status

The native SMB build includes `nasfloe-update-status`. It reports the observed
A/B slot only when the boot argument, mounted read-only ext4 root partition and
image marker agree. It reports `state=sibling_readonly` only for a read-only
ext4 state mount on partition 3 of that same disk. These are observations, not
verification of firmware, a signed update, or permission to write. On a
single-slot boot or an inconsistent mount the corresponding result is unknown
or unverified. `update_apply=unavailable` is unconditional. This command
in its argument-free mode reports status only. It never stages or applies
updates and reads no settings
from the state filesystem.

When both mounts match, the command can also report the observed inactive
sibling and its capacity in bytes. It requires a unique, distinct partition
at the expected index on the same kernel disk with the same capacity as the
active slot, with no overlap with other kernel-reported partitions and no
extent beyond the disk. The disk must expose a valid kernel disk sequence.
It withholds an inactive slot mounted in the command's
mount namespace or with visible block holders. These are snapshots, not
exclusive access or a lock: they do not rule out use by another namespace,
swap, or programs with open devices. They do not establish GPT integrity,
candidate compatibility, or that a write would be safe. The command never opens the
inactive block device.

### Inspecting an offline update candidate (development)

The native SMB profile also ships a read-only verifier for the
`nasfloe-update-v1` manifest used by the native signed-update fixture:

```sh
nasfloe-update-verify /trusted/update.pub 1 /media/manifest /media/signature /media/slot.img
```

The key is a trusted local, raw 32-byte Ed25519 public key; the signature is
64 raw bytes. The administrator supplies the locally trusted current release
(1 in the example). Never take either value from the candidate download.
The command verifies the signature over the exact manifest bytes, the native
x86_64 board label, the increasing release number and the streaming SHA-256
of a regular payload file. Successful output still says
`update_apply=unavailable`. It does not install or stage a payload, approve
any disk, or prove boot compatibility, secure boot, or rollback resistance.
Use stable offline input files; approval of the observed bytes does not
authorize later use of the same path. No production signing key is shipped.

To exercise the installed command in normal OVMF A and B boots, add
`--candidate-verify` to the native A/B harness. It uses ephemeral signing
keys and a small streaming test payload, and rejects modified, replayed and
wrong-board candidates, malformed signed fields and nonregular input.

A deliberately provisioned development image can use the installed policy
instead of passing a public key and release counter at each invocation:

```sh
nasfloe-update-verify --installed /media/manifest /media/signature /media/slot.img
```

The Buildroot post-build hook can provision that file from a locally
trusted **public** key and the release counter of the image being built.
On the build host, set both inputs together:

```sh
# update.pub is the trusted raw 32-byte Ed25519 public key, not a private key.
pub_hex="$(od -An -v -tx1 /trusted/update.pub | tr -d '[:space:]')"
NASFLOE_IMAGE_RELEASE=1 NASFLOE_UPDATE_PUBLIC_KEY_HEX="$pub_hex" \
    make -C "$work/out" BR2_DL_DIR="$work/dl"
```

Use the current image's canonical decimal release (at most 18 digits;
no leading zero except for zero itself). The hook accepts exactly
64 lowercase hex digits, writes the read-only image's root-owned policy
with mode 0644, and fails the build for incomplete or malformed inputs.
Do not use a stale image from a failed build. Keep the signing private key
out of the build entirely. The default build takes neither input and removes
any leftover policy from an incremental build's target directory on purpose.
The installed mode
requires a read-only ext4 root and rejects missing files, symlinks and
other mounts, including a separate bind mount of the same policy file.
It never falls back to a key or release picked by the candidate. The
explicit-key command remains available for offline development checks.
This relies on the integrity of the running image and its mount namespace.
It does not implement secure boot, a device-wide rollback counter, key
rotation, or write authorization. After falling back to an older slot, the
counter in that older running image is still its own release counter.
On an identified A/B boot with a read-only sibling state mount,
`nasfloe-update-status` now distinguishes an accepted running-image
policy, an unconfigured verifier and a rejected policy. It shows
`running_release` only when the same parser and mount checks used by
`--installed` accept the policy. `device_release_floor=unavailable`
and `update_apply=unavailable` are explicit: no device-wide floor is
consumed and no command here installs an update.

To compare a verified candidate's byte length against the inactive slot:

```sh
nasfloe-update-status --candidate /media/manifest /media/signature /media/slot.img
```

This requires a matching read-only A/B layout and runs the installed verifier
with its running-image policy. Before and after verification it compares
the root and state mount IDs, and the observed inactive slot, device, disk
sequence, and extent. A newly observed mount ID or disk sequence makes the
comparison unverified even if device numbers and capacity are unchanged.
It exits zero only for
`candidate_fit=within_observed_capacity`; `too_large` or `unverified` exit 1.
This compares sizes, not filesystem, firmware, boot compatibility or release
approval. Mount IDs can be recycled; these checks are not a device lock.
They cannot protect against every concurrent change, consume a device-wide
release floor, or enable staging or writes.
The QEMU fixture checks a valid small candidate, a tampered payload and
a valid signed candidate exceeding the slot by one byte.

The status command can observe a development record named `update-floor`
in the read-only sibling state filesystem. The format is exactly
`nasfloe-native-floor-v1` followed by `release=N` on the next line and a final
LF. N is positive, canonical and no more than 18 decimal digits. It reports
`floor_record=absent`, `unverified`, or `observed`, with the observed number
only in the last case. The file must be a small root-owned regular file on
the same pinned mount, neither group- nor world-writable. This is not a
trusted release floor: neither verifier mode consumes the number, no
shipping component provisions it, and restoring a disk could restore an
old record. `device_release_floor=unavailable` remains explicit. Unlike the
test-only `boot-good.env`, the observed file never selects a boot slot.
Add `--floor-observation --candidate-verify` to the A/B QEMU harness to
exercise absent, malformed, separately mounted, and valid records, including
a read from both slots without granting the record authority.

When both the running image's validated policy and the sibling record are
available, status reports `settings_compatibility=rollback_possible` if the
observed release is higher than the running release. If it is the same or
lower, the result is `not_assessed`: no settings database was checked. An
absent, invalid, or ambiguous observation yields `unknown`. The advisory
does not prove a migration occurred, permit service startup, or change any
state, candidate approval, or update authority.

From a development console, `nasfloectl recovery --json` gives a
read-only recovery view. It runs the same exact observation as
`nasfloe-update-status --recovery-json` when the native profile's helper
is installed. The stock profile reports `native_observer_unavailable`;
it does not infer a healthy state. This foreground command is not
available via `--local` and does not start a listener. It prints
one object with `update_apply`, `active_slot`, `state`, `reason`, and
`settings_compatibility`. It does not examine the pending record or the
inactive slot, so a busy inactive partition does not hide the advisory.
The normal report still describes the inactive slot independently and
emits only one settings advisory even if that observation fails.

The read-only status also recognizes `update-pending` on that same state
mount. Its format is exactly five LF-terminated lines:

```text
nasfloe-native-pending-v1
slot=B
release=2
sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
attempt=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
```

The mount and file checks are the same as for the floor record. The slot is
A or B, the release is a positive canonical decimal (at most 18 digits),
and the digest and attempt are nonzero lowercase hex of 64 and 32 digits.
A record for the inactive slot must name a release above the current
running-image policy; a record for the active slot must name its exact
release. The status rechecks the observed root and state mount identities
before reporting the fields. It distinguishes missing (`absent`) from
rejected (`unverified`); only `observed` includes the record's claims.
`observed` is not signature, payload, current-boot or successful-attempt
verification. No shipping component writes the record, uses it to select or
acknowledge a boot, or consults it for candidate acceptance. The test-only
acknowledgement remains independent. To exercise absent, inconsistent,
malformed, oversized, same-inode bind substitution and valid A/B views in
OVMF, run the A/B QEMU harness with `--candidate-verify --pending-observation`.

With `--candidate-verify --signed-stage --trial`, the disposable test
provisions release 1 in A and release 2 in the signed B slot under the
same test public key. The read-only verifier accepts the signed release 2
in A, rejects it in B, and accepts signed release 3 in both. After B's
failed trial returns to A, A again accepts release 2. This is evidence
that the running image supplies the counter, not a device-wide rollback
guarantee. None of these verifier checks apply an update.

The combined `--candidate-verify --signed-stage --trial --ready --guest-ready`
test also probes a separate, shared release floor on the disposable disk.
Before the health record is committed, the temporary file is ignored and
release 1 in A still accepts candidate 2. After the rename and second sync,
the test explicitly selects A again without changing the state partition.
A can still boot for recovery, but the test probe now rejects the same
signed candidate 2 and accepts candidate 3. The effective counter is the
higher of the running slot counter and the committed floor.

This is a fixture invariant, not an update feature. The test probe
recognizes only the exact lab acknowledgement record and passes a counter
to the explicit-key verifier. A mutable ext4 file does not resist an
attacker restoring or deleting the state partition. The shipping verifier
does not read the lab record, and no persistent production floor or
update installer is enabled.

### Linux block claim experiment (test only)

`tests/native-smb-exclusive-claim.py` builds a static probe and boots an
isolated, 256 MiB x86-64 VM with two byte-identical, read-only two-partition
virtio disks. Use a kernel with ext4 and virtio PCI support, a static BusyBox,
a compiler with static libc, QEMU and mkfs.ext4. If the kernel uses a
virtio-blk module, pass the matching module with `--module`.

```sh
python3 tests/native-smb-exclusive-claim.py --kernel /path/to/bzImage \
    --busybox /path/to/static/busybox
```

The probe checks that an ext4 mount prevents an exclusive claim on the
mounted partition and its whole disk, but allows a claim on the inactive
sibling. It also refuses a partition mounted after initial observation and
compares the held descriptor's device number, disk sequence and capacity
with that observation. The probe rejects the same-sized partition on the
byte-identical second disk, including its duplicate filesystem UUID. It
then excludes a competing claim and mount while held and verifies that
the inactive partition is mountable again after release. A
non-exclusive read-only raw open still succeeds during the claim: this
mechanism is not a global lock. The default test checks that both
virtual disks are unchanged.

Add `--write-test` to exercise one 512-byte marker write to the harness's
own disposable inactive partition. The active slot stays mounted, and
the writer refuses an identical writable clone before writing. The
probe confirms identity again on the held descriptor, checks the write
extent, then writes, syncs and reads back without reopening a device
path. The host compares every
byte of both virtual disks against the expected result. The harness
boots a Linux kernel directly, not the packaged UEFI image. Neither mode
uses a physical disk or enables an OS updater. This does not test payload
authentication, power-loss recovery, or protection against unrelated
privileged raw writers.

### Held descriptor from a packaged UEFI boot (test only)

With the optional native A/B image already built, run:

```sh
python3 tests/native-smb-ab-held-write.py OUT /path/to/OVMF_CODE_4M.fd \
    /path/to/OVMF_VARS_4M.fd
```

The 256 MiB test first boots the unmodified disk and checks that it stays
byte-identical. It then injects the test observer only into slot A of a
disposable copy. A normal UEFI boot with no external kernel identifies B
as the inactive sibling of the actually mounted root, with state mounted
read-only. The probe ties the device number and disk sequence to that
observation and rejects a late mount. It then claims B, writes 512 test
bytes, syncs and reads them back on that same descriptor. The host checks
every disk byte including the active slot, loader and state. There is no
signature, promotion or boot test of this intentionally modified B. The
observer and writer are not installed by Buildroot, and the shipped
update status still says `update_apply=unavailable`.

Add `--signed` to test the full 80 MiB slot. The host creates a temporary
test key and puts only its public part in the disposable A image. A
separate virtual disk is attached read-only and holds the payload,
manifest and signatures; the guest confirms that disk is read-only
before mounting it. The test writer uses the verifier's existing
manifest and hash checks, retains the same open source file, then
claims the inactive partition and writes, syncs and reads it back.
The harness compares every guest disk byte to the expected result and
verifies the source medium is unchanged. A separate boot with the wrong
signature must not modify either disk. This is test-only staging, not
boot selection, power-loss recovery or a production apply path.

Add `--power-cut` together with `--signed` to stop only the test's
own QEMU process after the guest has synced and read back the first
40 MiB, while the writer still holds the inactive slot open. The
signed candidate differs from the baseline both before and after the
cut point. The host requires the prefix to match and every other byte
to remain unchanged. It then reboots the exact interrupted disk
without candidate media and checks that slot A reaches locked login,
no write resumes, and the whole disk is unchanged during recovery. A
fixture settings file must be readable before and after the cut.
Run with both `--bus sata` and `--bus virtio`. This tests a cut at one
known flush boundary, not torn sectors, physical power failure, a
production update command, or retry and promotion of the interrupted
candidate.

With `--retry` as well, the harness follows that recovery with two
explicit attempts. First it reattaches a read-only test medium and
selects its invalid signature, requiring byte-identical guest disk
and media afterward. It then supplies the valid signature on a fresh
boot, requiring a full rewrite from byte zero and exact signed bytes
across B. Both use copies of the verified disk and firmware state
from the preceding boot. They do not change production boot selection
or trial the newly staged system.

With `--trial-after-retry`, the signed payload includes read-only
health observers before signing. After explicit retry has finished,
the harness insists that the trial input is the exact guest-written
B. A disposable test GRUB configuration rejects a mismatched state
partition, then boots healthy B and reads the same fixture settings.
The one-shot marker is consumed, and the next two cold boots select
A. The host arms the one-shot in the fixture ESP. Nothing is promoted
or written by a production updater.

The retried payload also contains a fixture-only watchdog observer.
A separate one-shot boots those same signed bytes, confirms the
preserved settings in B, and then stops feeding the virtual i6300ESB.
The harness requires exactly one QMP watchdog event followed by a reset
and A's normal login in the same QEMU process. Only the consumed
one-shot flag byte may differ, and a further cold boot must stay on A.
This tests the full chain at 256 MiB, not a shipped hardware watchdog
or durable promotion mechanism.

Add `--ack-after-retry` to exercise the durable acknowledgement on
that exact guest-written B. The disposable payload includes the
current attempt token and running-image policy before it is signed.
The same-version acknowledgement of a previous attempt, missing
settings, and a mismatched running release must not select B. A
watchdog reset or a cut before acknowledgement rename returns to A;
a durable fresh record or a cut after its sync selects B on two cold
boots. The test compares the original retry settings and hashes the
disk outside the acknowledgement state extent and consumed ESP flag.
Run this with the existing signed, power-cut, retry and trial flags on
each bus at 256 MiB. The mutable state and boot policy here belong only
to the test disk; a production promotion path or release floor is not
established by this test.

Add `--settings-migration` to the preceding 256 MiB retry/acknowledgement
fixture to exercise SQLite configuration compatibility. The helper uses
the pinned Buildroot host SQLite source compiled for the guest, and is
injected only into the two disposable slots. A uses a version 1 database;
B commits an incompatible schema (renamed table and columns) in a separate
copy, never replacing A's database. The test cuts power after syncing the
temporary version 2 copy but before publishing it, and again after
publishing it but before publishing the boot acknowledgement. In both
cases A boots read-only and queries the same original values through the
version 1 schema; the harness compares the exact original database bytes.
A durable acknowledgement instead selects B, which reads version 2 on
two cold boots even when the VM was cut after its acknowledgement sync.
The same fixture then boots acknowledged B, changes a volume label in
v2 within that guest, and syncs it. A manual fixture selection of A
retains the newer database but reads the old label from v1. Selecting
B again reads the edited label and the exact edited database bytes.
Each selection changes only the fixture ESP; the two read-only boots
do not change state. A production rollback must explicitly tell the
operator when settings will be older, and should not enable a service
against potentially stale security-sensitive settings without checking
policy. Never imply that rollback merges or backports changes.

Before opening a lab settings snapshot with SQLite's immutable option,
the fixture requires a regular, singly linked
rollback-journal-format database with no `-journal`, `-wal` or `-shm`
sidecar. It never deletes sidecars, recovers a journal, or treats a
WAL-mode main-file copy as current. A trial with a sidecar is rejected
on the read-only mount before acknowledgement or state writes. This is
a fixture contract for quiescent state, not a locking protocol for an
actively written database. Run `python3 tests/native-smb-settings-preflight.py
<buildroot-output>` for the targeted checks, including a real committed
WAL and a WAL main-file copy detached from it.

This tests the ordering and isolation pattern, not a shipped SQLite
schema, production migration, live-traffic consistency or an automatic
downgrade.

This chain is also exercised with `--ram 160` on SATA and VirtIO.
The same packaged image and OVMF configuration reached stock login
at 160, 192 and 256 MiB, but EFI failed to decompress the kernel
at 128 and 144 MiB, before any update test started. The staging and healthy one-shot path
was checked at 160 and 256 MiB. These are VM observations, not a
physical hardware minimum or a claim that all smaller builds fail.

The read-only inactive-slot check also consults active block swap.
An active swap partition matching that exact slot or its parent disk
withholds observation and candidate fit. If swap backing cannot be
identified (for example a swapfile), the observer does not guess.
Resolvable swap on an unrelated disk does not block the check.
The check repeats with the slot observation after candidate verification;
it still confers no write permission or exclusive claim.

`tests/native-smb-ab-swap.py OUT OVMF_CODE OVMF_VARS --bus sata` (or
`virtio`) runs this in a disposable VM, using a swap header seeded in a
regular file. Add `--unrelated` to attach the swap fixture separately
instead of using the inactive slot. The host compares all disk bytes after
the guest activates and deactivates swap. Never use a real disk for this test.

The observer also withholds the inactive slot and any candidate-fit
result unless both the partition and its parent disk report
`ro=0` in sysfs. A missing or unreadable flag is not treated as
writable. The check runs before and after verifying a candidate;
this is still an observation, not authority to write or a lock.

`python3 tests/native-smb-ab-block-ro.py OUT OVMF_CODE OVMF_VARS --bus sata`
(or `virtio`) injects the current observer, verifier, disposable signed
candidate, and test-only flag toggle into a copied A image. On both
buses the valid candidate fits initially, is withheld when either the
target partition or its parent is marked read-only, and fits again
after the flag is cleared. The runner checks that the guest boot
changed no disk bytes. Use only the disposable VM fixture.
