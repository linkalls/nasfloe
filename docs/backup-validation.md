# Independent-disk recovery test

The test creates an ext4 filesystem on a disposable Linux MD RAID1 array,
writes a nested fixture, and remounts it read-only before archiving the
files with POSIX ACLs and extended attributes to a separate ext4 disk
using [libarchive’s bsdtar](https://github.com/libarchive/libarchive/blob/v3.8.10/tar/bsdtar.1)
in pax format. After a clean shutdown, a new VM starts without either RAID
member. The archive disk is attached read-only and
the restore destination is a freshly formatted fourth virtual disk.

A deliberately changed copy of the archive must fail SHA-256
verification before extraction; the destination must still be empty
apart from ext4's `lost+found`. The verified archive is then extracted.
The fixture checks the file checksum across the two boots, nested
content, numeric owner/group and file/directory permission bits, access
and default ACLs, and a binary `user.*` attribute. It separately checks
effective read, write and traversal permissions for a named user, a named
group and an unrelated user with non-root credentials. It runs
a read-only ext4 check on the unmounted restore disk and compares the
entire archive disk's SHA-256 before and after the restore VM.

```sh
./scripts/build-image.sh
python3 tests/qemu_backup.py --ram 128
```

Both 128 and 256 MiB passed in QEMU with TCG. The script accepts no host
device paths, disables networking and deletes its temporary disk images
when done. Serial logs are written to `out/test-logs/backup-128MiB-*.log`
for the example above. The stock UEFI image still boots at 256 MiB.

This is an integration test, not a distributed backup feature or a
general-purpose archive restore tool. It tests an archive produced by the
fixture itself, not untrusted input. The checksum detects accidental
corruption; it does not authenticate an archive or a manifest that an
attacker could change. It does not establish live-filesystem consistency,
preservation of arbitrary xattr namespaces or SMB/Windows ACLs, off-site
retention, or the safety of restores onto nonempty volumes. Production backup and restore remain release gates.
