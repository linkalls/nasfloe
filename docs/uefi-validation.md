# UEFI disk-boot validation

Build the kernel and initramfs with Buildroot 2025.02.20 and package them
with `./scripts/build-uefi.sh`. The build uses GRUB 2.12 and writes a
regular GPT image with a FAT32 EFI System Partition. The image is 68,177,920
bytes (65.02 MiB logical size); this is a disk file, not root filesystem size.
The generated image contains the same GRUB and initramfs bytes as the build
outputs. The test uses a fresh copy of the disk and a fresh OVMF variable
store, with no forwarded network and no direct kernel injection.

With Q35, QEMU 10.0.13, OVMF, two virtual CPUs, and an emulated SATA disk,
256 and 512 MiB passed: firmware selected the disk, GRUB loaded Linux and
the initramfs, and stock BusyBox reached the serial login prompt. The copy's
SHA-256 did not change. At 128 MiB the EFI stub was unable to decompress
the kernel. The earlier 64 MiB direct-kernel test does not establish a UEFI
RAM minimum. Use 256 MiB or more for this development UEFI test.

The image does not install to a disk, enable Secure Boot, persist NAS settings,
or provide storage writes. A login prompt is not account enrollment. No
physical machine or boot medium was written. Independent clean builds of
the boot disk have not been shown to be byte-identical.
