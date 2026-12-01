# Product release gates

Nasfloe builds and runs as a QEMU development image. Do not store irreplaceable
data on it or install it on a production machine. A RAID mirror is not a backup.

| Gate | Required evidence |
| --- | --- |
| Install and boot | Reproducible UEFI image, standalone USB installer, two physical x86-64 systems booted from different media, verified install and reboot. Cancelling install leaves existing data untouched. |
| Disk safety | Startup-disk and mounted-device protection across partitions, MD and device mapper; fail-closed errors for unidentifiable devices; explicit destructive confirmation; identity and state revalidated at execution. |
| RAID and data integrity | Create/import/replace RAID1, forced interruption during resync, degraded boot and data checksums after repair. Test with virtual fixtures first and expendable disks only after approval. |
| Share files | Default-deny, per-user SMB3 access; read, write and rename from two clients; permission isolation and persistence after reboot, no accidental anonymous access. |
| Day-two operations | Disk-health and degradation alerts, backup and restore to an independent disk, versioned settings and authenticated updates with rollback. |
| Release | Clean independent build, image checksums and signature, dependency and license records, documented install/restore and known limitations. |

## What is safe to try now

The current block inventory CLI is read-only. The CLI's `disks --json`
reads kernel sysfs only. It does not open block special files, create or format
arrays, mount filesystems, grant authorization or serve a network endpoint. It
reports the whole block objects Linux exposes, including virtual and logical
devices. JSON schema 1 contains capacity in bytes (kernel 512-byte sectors times
512), major/minor and the kernel's disk sequence number, access flags and
optional model, serial, WWID and holder names. Identifiers reported by the
kernel or hardware are observations, not an authorization token. Do not
publish log output containing your serial numbers or WWIDs.

The development image ships without an enabled login or administrator account.
The QEMU fixture invokes the CLI from a test-only boot hook. First-boot
administrator enrollment and any remote management are separate release work.

A device change may make a scan fail. Retrying produces a new snapshot, not
a guarantee that the disk has stayed present or that it is safe to use.
An absent holder, a writable flag, and an absent WWID are never clearance to
format a disk. The installer and future privileged worker must make their own
positive checks and reject ambiguous storage layouts.

### Read-only disk protection report

`nasfloectl protection --json` reports the whole block devices this process can
observe. A mounted partition protects its parent disk. For a mounted Linux MD
or device-mapper volume, the report follows kernel backing links and protects
those members as well. It labels mounted root and standard boot mount paths
separately, flags read-only devices, and never labels an unmarked disk "safe".
Broken topology, malformed mount data and detected changes fail the report.
Known ambiguous mounts (including Btrfs) are flagged rather than guessed.

Neither an observed root block device nor an observed `/boot/efi` mount proves
which disk firmware booted. This build still boots into RAM and does not
provision trusted boot-media provenance. The report also sees only its own
mount namespace and does not probe on-disk storage signatures. Every
successful JSON report has `boot_media_verified: false` and
`mutations_authorized: false`. A future privileged component must make
independent checks and revalidate identity and state while taking exclusive
control. Do not use this report as permission to perform disk writes.

The report marks active block swap and propagates protection through its
observed backing devices. Swap files and block paths that cannot be matched
to a kernel block device set `unresolved_active_swap`; their backing is
not guessed. A detected change in the resolved swap devices or uncertainty
flag makes the scan fail. Inactive swap signatures are not probed.
The stock QEMU boot test activates and deactivates swap on a separate
writable virtual fixture and checks both direct and local socket reports.

The QEMU stock boot test checks read-only virtual disks, an unverified
initramfs boot source, and unchanged disk hashes. The RAID fixture checks a
mounted Linux MD array and both of its actual backing disks. Partition and
device-mapper propagation are tested using synthetic topology; there is no
device-mapper driver in the current development image.

The [UEFI console preview](installer-validation.md#read-only-local-console-preview)
also shows these protections on a local display. It reports the loader
partition UUID separately when available and does not infer which physical
disk booted from it. The scan never opens or writes block devices.

The separate [opt-in loader ESP diagnostic](installer-validation.md#read-only-loader-esp-correlation)
does use read-only block descriptors to correlate a GRUB hint with visible
GPT partitions. It identifies a candidate to protect only, rejects ambiguity,
and never verifies boot provenance or clears a disk for installation.

### Read-only RAID1 status

`nasfloectl raid --json` reports Linux MD arrays exposed through sysfs. For
RAID1 it exposes the raw kernel array state and sync action, expected and
missing member counts, and available sync progress in sectors. Progress can be
unavailable or delayed; neither is an estimate. Other MD levels report the
observed level with no RAID1 detail. An array absent from this report may
still have on-disk metadata: the command does not scan block devices or
import arrays. Read failures, invalid counters and detected state changes exit
nonzero. This is an observation, not a consistency check, health verdict or
permission to operate on an array.

For a foreground RAID1 watch on an already assembled array:

```sh
nasfloectl raid-watch --json md127 120
```

It emits JSON lines for observed member loss and rebuilding, and reports
restoration only when the expected member count is unchanged, no member is
missing, and the kernel reports idle. Starting on a degraded array emits
`initial_degraded`, not a new failure. The command pins the array's kernel
disk sequence for this watch, listens for sysfs change notifications,
and performs a bounded one-second rescan when idle to detect disappearance.
An invalidated observation emits `observation_lost` and exits nonzero;
a normal time limit emits `watch_expired`. The watch takes 1–3600 seconds,
does not run automatically, and opens no block device.

Transient changes can be coalesced. This is not an audit log, a disk-health
test, persistent history, or a notification service. The disposable QEMU
fixture checks notification-driven member loss, replacement rebuild,
restored membership and disappearance, with independent payload checks.
See [the Linux MD interfaces](https://docs.kernel.org/admin-guide/md.html#md-devices-in-sysfs).

The QEMU tests compare CLI output against the expected absent, degraded,
rebuilding and restored states in the disposable RAID1 fixture.
The [interruption fixture](raid1-interruption.md) also verifies that either
remaining virtual disk can independently recover the synced files after
resync, without writing to the member. This is not product-level auto-import.
See [Linux MD sysfs documentation](https://docs.kernel.org/admin-guide/md.html#md-devices-in-sysfs).

### SMB3 permissions fixture

The [opt-in Samba test](smb-validation.md) demonstrates two authenticated
roles, anonymous access denial and persistent credentials after a cold
reboot with Debian Samba. It can also run a separate QEMU client on an
isolated virtual Ethernet link with no host listener. This is not Nasfloe SMB
integration, and the stock appliance still does not run a share service.

### On-demand NVMe health report

On a development console, `nasfloectl nvme-health --json nvme0 SERIAL`
reads one subsystem-wide health log from an explicitly selected PCIe
controller with the exact serial. It requires permission for the kernel
NVMe admin ioctl (typically a privileged local shell). The device is
opened read-only, and the fixed Get Log Page request retains asynchronous
events rather than acknowledging them. The command does not run a self-test
or grant disk-write permission. Output includes the serial; do not share it
without redacting that value.

This does not monitor SATA, USB bridges, NVMe over Fabrics, or send alerts.
A drive may not support the report. Counters and wear estimates are the
controller's reports, not a verdict about drive reliability. The QEMU
test verifies the read-only report and invalid input rejection, not any
measurements on physical drives.

### Independent-disk recovery

The [independent-disk recovery test](backup-validation.md) restores fixture files
without the source RAID members. The guest preserves ext4 POSIX ACLs and a
binary user xattr, and exercises permissions as non-root users. This does
not validate an SMB share or implement a product backup feature.

### Clean-install smoke test

The [clean-install fixture](installer-validation.md) writes only to a blank,
same-size disposable disk and checks that it boots separately through UEFI.
The CLI also exposes a [read-only target preview](installer-validation.md#read-only-target-preview)
that refuses stale disk identities and identifies disks with existing
kernel-visible partitions. It does not start an installation or determine
that an unmarked disk is empty. The separate [firmware diagnostic](installer-validation.md#firmware-boot-option-diagnostics)
observes the selected UEFI boot option without writing EFI variables or
opening block devices. A GPT partition hint, if present, does not verify
where the running OS came from or authorize installation. The opt-in
[local console preview](installer-validation.md#read-only-local-console-preview)
adds USB boot and keyboard-driven disk observation. It does not start
an installation. No physical installer or persistent settings are
available yet.

### Update signature preflight

The [host-side update preflight](update-preflight.md) verifies development
inputs without applying them. The OS still cannot apply or roll back updates.

### Two-slot boot-load fallback

The [A/B boot fixture](ab-fixture.md) boots B if GRUB cannot load A. It does
not implement signed installation. An opt-in QEMU test now demonstrates
automatic recovery after a trial stalls **after** arming an emulated watchdog.
That does not cover a hang before activation or validate a physical watchdog.
A separate trial test forces an early B kernel panic, then verifies the
following two boots select A. Another test stages signed bytes into a
disposable B partition, rejects a release mismatch or missing settings, and
promotes matching B only after an in-guest readiness check. It verifies cold
boots select B and unreadable B falls back to A. The label check is not secure
boot or authentication of the acknowledgement; the stock OS has no updater.

The same fixture verifies that a separate ext4 state partition keeps a
settings file across a slot change. It does not yet persist stock OS
settings or migrate schemas.

Signed staging to inactive B is now exercised on a temporary host image.
The verifier rejects invalid inputs without changing that image, and the
staged payload boots through UEFI. This does not expose or enable an in-OS
update command.

### Opt-in local administration reports

On a development console with a root shell, start `nasfloectl serve-local`
in the foreground. From another root shell, request a live report:

```sh
nasfloectl disks --json --local
nasfloectl protection --json --local
nasfloectl raid --json --local
```

The service is not started by init. It binds a Unix socket only, in a new
root-private directory (`0700`) with socket mode `0600`. The service
requires root to start. Beyond the mode bits, both server and client check
that Linux reports UID 0 for the connected peer via [SO_PEERCRED][unix].
This identifies the peer at connection time, not who may later use an
already connected descriptor. It exposes the same three read-only collectors as
the direct CLI, with no command execution, write operations, or TCP listener.
It does not grant a root login, change direct CLI permissions, or provide
a web login or remote access.

The runtime path is `/run/nasfloe-local`. The service refuses to reuse any
existing path instead of unlinking a potentially active socket. To restart
in the same boot, first stop the old process and verify that this is its
private, root-owned runtime directory, then remove only its socket and use
`rmdir` on the directory. Reboot resets the volatile path.

The guest smoke test checks the exact permissions, three live reports against
the direct CLI, a rejected second listener, and denial for the local
unprivileged `nobody` account even when the test deliberately opens the socket
mode bits. It verifies the read-only virtual disk checksums afterward. This
is not the planned browser-facing daemon.

[unix]: https://man7.org/linux/man-pages/man7/unix.7.html
