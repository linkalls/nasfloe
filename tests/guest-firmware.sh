#!/bin/sh
# Test hook only; never included in the stock image.
set -eu
export PATH=/sbin:/bin:/usr/sbin:/usr/bin
exec >/dev/console 2>&1
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
printf 'NASFLOE_FIRMWARE_UNMOUNTED %s\n' "$(nasfloectl firmware-boot --json)"
modprobe efivarfs
mount -t efivarfs -o ro efivarfs /sys/firmware/efi/efivars
printf 'NASFLOE_FIRMWARE_MOUNTED %s\n' "$(nasfloectl firmware-boot --json)"
printf 'NASFLOE_LOADER_ESP_INITIAL %s\n' "$(nasfloectl loader-esp --json)"
if grep -Eq '(^| )nasfloe_test_bli=(sata|usb|usb-duplicate)( |$)' /proc/cmdline; then
    need=1
    grep -qw nasfloe_test_bli=usb-duplicate /proc/cmdline && need=2
    # USB storage discovers its SCSI disk asynchronously. A partial inventory
    # must not be mistaken for a unique match in these known fixtures.
    tries=0
    while :; do
        count=0
        for part in /sys/class/block/*; do
            [ -f "$part/partition" ] || continue
            count=$((count + 1))
        done
        [ "$count" -eq "$need" ] && break
        tries=$((tries + 1))
        [ "$tries" -lt 20 ] || exit 1
        sleep 1
    done
    variable=/sys/firmware/efi/efivars/LoaderDevicePartUUID-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f
    # The host checks exact length, attrs and NUL-terminated UTF-16LE.
    printf 'NASFLOE_BLI_VAR %s\n' "$(od -An -v -tx1 "$variable" | tr -d '[:space:]')"
    # This is NOT a generic GPT scanner. These disposable fixtures use 512-byte
    # sectors and a fixed first partition entry. Report each kernel-visible
    # fixture parent and the raw GUID from the test's primary GPT array.
    for part in /sys/class/block/*; do
        [ -f "$part/partition" ] || continue
        [ "$(cat "$part/partition")" = 1 ] || continue
        [ "$(cat "$part/start")" = 2048 ] || continue
        sys_path=$(readlink -f "$part")
        parent=${sys_path%/*}
        name=${parent##*/}
        [ "$(cat "$parent/queue/logical_block_size")" = 512 ] || exit 1
        [ -b "/dev/$name" ] || exit 1
        dd if="/dev/$name" of=/tmp/nasfloe-gpt-entry.bin bs=512 skip=2 count=1 2>/dev/null
        guid=$(od -An -v -tx1 -j16 -N16 /tmp/nasfloe-gpt-entry.bin | tr -d '[:space:]')
        if readlink -f "$parent/device" | grep -Eq '/usb[0-9]+/'; then transport=usb
        elif readlink -f "$parent/device" | grep -Eq '/ata[0-9]+/'; then transport=sata
        elif readlink -f "$parent/device" | grep -Eq '/virtio[0-9]+$'; then transport=virtio
        else exit 1
        fi
        printf 'NASFLOE_BLI_GPT %s %s %s\n' "$name" "$transport" "$guid"
        printf 'NASFLOE_BLI_ID %s %s %s\n' "$name" "$(cat "$parent/dev")" "$(cat "$parent/diskseq")"
    done
    printf 'NASFLOE_LOADER_ESP_SETTLED %s\n' "$(nasfloectl loader-esp --json)"
    # Simulate one partitioned device that cannot be inspected. Only rename a
    # devtmpfs entry in the disposable guest; never touch the device contents.
    mv "/dev/$name" "/dev/$name.nasfloe-test-hidden"
    printf 'NASFLOE_LOADER_ESP_INCOMPLETE %s\n' "$(nasfloectl loader-esp --json)"
    mv "/dev/$name.nasfloe-test-hidden" "/dev/$name"
fi
umount /sys/firmware/efi/efivars
umount /dev
umount /sys
umount /proc
exec /init
