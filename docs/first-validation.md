# First x86-64 QEMU validation

Buildroot 2025.02.20, Linux 6.12.117, BusyBox, mdadm, e2fsprogs. QEMU
10.0.13 with Q35, TCG, two vCPUs, serial console and direct kernel/initrd
loading. No physical storage, port forwarding, or hosted CI was used.

| Artifact | Bytes |
| --- | ---: |
| bzImage | 6,607,872 |
| rootfs.cpio.gz | 3,243,443 |
| Combined | 9,851,315 (9.40 MiB) |

The RAID1/ext4 fixture passed at 64, 128, 256, 512, 1024, and 2048 MiB of
configured VM RAM. It wrote a random 1 MiB payload, marked one member faulty
with mdadm, verified reads and a new write with only one member, rebuilt onto
a third virtual disk, then booted again without the failed disk. The payload's
SHA-256 matched across both boots, and the degraded-mode write survived.

The stock-init smoke test passed at 64, 128 and 256 MiB. It verified the
locked root account, a VirtIO DHCP lease and the subnet route on QEMU user
networking with forwarding disabled. The boot-only sample was taken three
seconds after the lease. It is not a long-duration idle benchmark. RAID
samples below are separate observations taken just after stopping the array
on the second boot. Values are in the kernel's reported kB (KiB).

| VM RAM | Sample | MemTotal | MemAvailable | Cached | Slab |
| ---: | --- | ---: | ---: | ---: | ---: |
| 64 MiB | Boot | 44,500 | 22,184 | 7,508 | 7,184 |
| 128 MiB | Boot | 109,940 | 82,220 | 7,508 | 7,128 |
| 256 MiB | Boot | 238,772 | 206,620 | 7,508 | 7,232 |
| 64 MiB | RAID | 44,476 | 21,644 | 7,460 | 7,404 |
| 128 MiB | RAID | 109,916 | 82,308 | 7,460 | 7,316 |
| 256 MiB | RAID | 238,748 | 204,812 | 7,464 | 7,336 |
| 512 MiB | RAID | 496,412 | 462,332 | 7,488 | 7,300 |
| 1024 MiB | RAID | 1,011,740 | 960,660 | 7,480 | 7,400 |
| 2048 MiB | RAID | 2,042,396 | 1,986,048 | 7,464 | 7,456 |

See the README for build and test commands. UEFI disk boot, actual hot-unplug,
power loss, real NICs, SMB/NFS and Rust management are unverified or not yet
implemented. The filesystem exists on disposable fixture disks, not on a
persistent Nasfloe appliance. Reproducible Buildroot settings are enabled;
independent clean-build byte equality has not been tested.
