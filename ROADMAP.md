# Roadmap

0. Versioned Buildroot external tree, pinned downloads, host-side tests.
1. Direct-kernel QEMU smoke, resource measurements, then UEFI boot, device
   compatibility and storage persistence. Do not conflate the smoke image
   with a UEFI or installer image.
2. Linux MD + ext4 RAID1: verify failure, replacement, checksum, reboot and
   interrupted rebuild. Implement read-only Rust disk inventory first, then
   a narrowly scoped privileged worker with typed requests and replay-safe
   disk identity checks. Add authenticated API and CLI only after test coverage.
3. SMB2/3 and NFS, local accounts, ACLs, file manager, SMART and Console
   integrated with the real API. Measure Samba versus KSMBD before choosing.
4. RAID0/5/6/10, LUKS2, backups and per-backend feature capabilities. Research
   parity write integrity and test power-loss recovery before production use.
5. Signed, isolated native .floe packages; SDK and Floe Hub. WASI/OCI later.
6. Verified A/B update and rollback; UEFI installer, ARM64, measured resources,
   property and destructive-action gates, and published third-party sources.

No phase is considered complete without end-to-end test evidence.
