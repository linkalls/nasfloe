# Initial decisions

- An unmodified upstream Buildroot LTS archive is pinned by SHA-256. The
  Nasfloe board is a BR2_EXTERNAL tree. Start with the 6.12 LTS kernel patch
  shipped and hashed by Buildroot 2025.02.20; check later patches before an
  exposed or production release. Bootlin x86-64 musl stable is Buildroot's
  pinned 2024.05-1 toolchain. Broad baseline x86-64 rather than x86-64-v3.
- A BusyBox initramfs suffices for QEMU smoke tests. Real deployment will add
  immutable root, EFI and persistent state; it will not first ship a
  mutable root with a placeholder updater. Development has no web listener.
- System management and storage data plane are separate. Production code
  will use typed Linux MD operations, not a shell execution API. A plan and
  confirmation must bind the disk ID, capacity, topology and observed
  signatures. The executing privileged component must independently recheck
  identity, mount/swap/holders and protect the boot disk. Linux device names
  alone cannot identify disks. Failure to read state means no mutation.
- No backend promises another backend's features. ext4 over Linux MD has
  redundancy but not native file snapshots, checksum-driven repair, or
  protection from deleting files. Backup is a separate capability. Btrfs
  RAID5/6 is not a production target in this phase.
- Management view and plug-ins remain disabled until auth and isolation are
  implemented. Bun is planned for building static Console assets only,
  not as an OS runtime. No running services are required for cloud access.

References: [Buildroot downloads](https://buildroot.org/download.html),
[external trees](https://buildroot.org/downloads/manual/manual.html#outside-br-custom),
[Linux releases](https://www.kernel.org/releases.html),
[Linux MD documentation](https://docs.kernel.org/admin-guide/md.html).
