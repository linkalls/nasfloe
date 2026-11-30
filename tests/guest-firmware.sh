#!/bin/sh
# Test hook only; never included in the stock image.
set -eu
export PATH=/sbin:/bin:/usr/sbin:/usr/bin
exec >/dev/console 2>&1
mount -t proc proc /proc
mount -t sysfs sysfs /sys
printf 'NASFLOE_FIRMWARE_UNMOUNTED %s\n' "$(nasfloectl firmware-boot --json)"
modprobe efivarfs
mount -t efivarfs -o ro efivarfs /sys/firmware/efi/efivars
printf 'NASFLOE_FIRMWARE_MOUNTED %s\n' "$(nasfloectl firmware-boot --json)"
umount /sys/firmware/efi/efivars
umount /sys
umount /proc
exec /init
