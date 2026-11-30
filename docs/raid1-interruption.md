# RAID1 recovery after an interrupted rebuild

Run `python3 tests/qemu_raid1.py --ram 128 --cut-rebuild` after building the
kernel and initramfs. No device arguments are accepted. Only three scratch
64 MiB files are attached; the host kills only the child QEMU process. QEMU
uses direct synchronous I/O for the fixture disks. No external network,
physical storage, installer, or test-only start hook is deployed in the OS.

The guest writes and syncs a 1 MiB test payload, removes one member, writes
a second marker while degraded, then adds the replacement. The host waits
for a positive kernel resync count below the total with recovery active
before cutting power to the simulation. It starts another guest with only
the surviving member and the partially rebuilt replacement. Linux MD must
resume rebuild and return to a non-degraded idle state without `--force`;
ext4 replays its journal as needed and is mounted read-only. The original
SHA-256 and the degraded-mode marker must match, and a subsequent
`e2fsck -fn` must complete without errors.

After recovery, the interruption test now cold-starts two additional guests.
The first sees only the original surviving member; the second sees only the
replacement. QEMU write-locks each member. Each guest assembles the single
member with `mdadm --readonly` and without `--force`, confirms exactly one
missing member, checks both files on an ext4 read-only mount with journal
replay disabled, and runs `e2fsck -fn`. The host hashes each entire backing
image before and after its solo boot, independently of the guest file hash.

The 64, 128 and 256 MiB direct-kernel runs passed; the interrupt happened at
8,192 of 129,024 sectors in these runs. A separate normal two-boot run also
passed at 64 MiB. This is a process-abort test, not proof of real power-loss
tolerance with volatile hardware caches, controller failure, or arbitrary
unclean application writes. The tested payload had been synced before
interruption. The exercise does not imply the same RAM requirement
through UEFI or support for storing production data.
