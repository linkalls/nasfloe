# Product release gates

Nasfloe builds and runs as a QEMU development image. Do not store irreplaceable
data on it or install it on a production machine. A RAID mirror is not a backup.

| Gate | Required evidence |
| --- | --- |
| Install and boot | Reproducible UEFI image, two physical x86-64 systems booted from different media, verified install and reboot. Cancelling install leaves existing data untouched. |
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
mount namespace and does not probe all storage signatures or swap. Every
successful JSON report has `boot_media_verified: false` and
`mutations_authorized: false`. A future privileged component must make
independent checks and revalidate identity and state while taking exclusive
control. Do not use this report as permission to perform disk writes.

The QEMU stock boot test checks read-only virtual disks, an unverified
initramfs boot source, and unchanged disk hashes. The RAID fixture checks a
mounted Linux MD array and both of its actual backing disks. Partition and
device-mapper propagation are tested using synthetic topology; there is no
device-mapper driver in the current development image.
