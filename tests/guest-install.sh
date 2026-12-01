#!/bin/sh
# Test fixture only. This must not be installed into the stock root filesystem.
set -eu
export PATH=/sbin:/bin:/usr/sbin:/usr/bin
exec >/dev/console 2>&1
finish() {
    rc=$?
    trap - EXIT
    [ "$rc" -eq 0 ] || echo "NASFLOE_INSTALL_FAILED $rc"
    sync
    poweroff -f
}
trap finish EXIT
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
[ "$(awk '$2 == "/" {print $3; exit}' /proc/mounts)" = rootfs ]
# The host generates all three digests and passes them in. The target must be
# wholly zeroed, not merely partitionless. Read-only media is never a target.
plan=
blank=
media=
size=
for arg in $(cat /proc/cmdline); do
    case "$arg" in
        nf_install=approve|nf_install=cancel|nf_install=occupied|nf_install=preview|nf_install=sector-4k) plan=${arg#*=} ;;
        nf_install=usb) plan=usb ;;
        nf_zero=*) blank=${arg#*=} ;;
        nf_media=*) media=${arg#*=} ;;
        nf_sectors=*) size=${arg#*=} ;;
    esac
done
[ -n "$plan" ]
[ "${#blank}" -eq 64 ]
[ "${#media}" -eq 64 ]
[ "$size" -gt 0 ]
disk() {
    found=
    for p in /sys/class/block/vd*; do
        [ -r "$p/serial" ] || continue
        [ "$(tr -d '[:space:]' < "$p/serial")" = "nf-install-$1" ] || continue
        [ -z "$found" ] || return 1
        [ "$(cat "$p/size")" = "$size" ] || return 1
        [ "$(cat "$p/ro")" = "$2" ] || return 1
        [ -b "/dev/${p##*/}" ] || return 1
        [ -z "$(ls "$p/holders")" ] || return 1
        found="/dev/${p##*/}"
    done
    [ -n "$found" ] || return 1
    printf '%s\n' "$found"
}
if [ "$plan" = usb ]; then
    # Only partition 2 on a read-only USB disk can supply the stock payload.
    # Wait for asynchronous USB storage enumeration before resolving the source.
    source=
    for attempt in 1 2 3 4 5 6 7 8 9 10; do
        for p in /sys/block/sd*; do
            case "$(readlink -f "$p")" in */usb[0-9]*/*) ;; *) continue ;; esac
            [ "$(cat "$p/ro")" = 1 ] || continue
            part="$p/${p##*/}2"
            [ -r "$part/partition" ] || continue
            [ "$(cat "$part/partition")" = 2 ] || exit 1
            [ "$(cat "$part/size")" = "$size" ] || exit 1
            [ -z "$source" ] || exit 1
            source="/dev/${part##*/}"
            source_disk="/dev/${p##*/}"
        done
        [ -z "$source" ] || break
        sleep 1
    done
    [ -b "$source" ]
else
    source=$(disk media 1)
    source_disk=$source
fi
target=$(disk target 0)
guard=$(disk preserve 0)
[ "$source_disk" != "$target" ]
[ "$guard" != "$target" ]
[ "$guard" != "$source_disk" ]
digest() {
    sum=$(sha256sum "$1") || return 1
    printf '%s\n' "${sum%% *}"
}
[ "$(digest "$source")" = "$media" ]
logical_sector_size() {
    cat "/sys/block/${1##*/}/queue/logical_block_size"
}
[ "$(logical_sector_size "$source_disk")" = 512 ]
[ "$(logical_sector_size "$guard")" = 512 ]
if [ "$plan" = usb ]; then
    # The harness supplies only private file-backed devices. Refuse a target
    # with partitions even before comparing all of its bytes to the blank hash.
    for part in "/sys/block/${target##*/}"/*/partition; do
        [ ! -e "$part" ] || exit 1
    done
    [ "$(logical_sector_size "$target")" = 512 ]
    printf 'Target %s (nf-install-target), %s sectors. Type INSTALL nf-install-target to copy.\n' "$target" "$size"
    echo NASFLOE_USB_CONFIRM
    answer=
    IFS= read -r answer </dev/ttyS0 || answer=
    case "$answer" in
        'INSTALL nf-install-target') plan=approve ;;
        *) plan=cancel ;;
    esac
    usb_interactive=1
fi
# The fixture payload describes 512-byte logical sectors only.
if [ "$(logical_sector_size "$target")" != 512 ]; then
    [ "$plan" = sector-4k ] || exit 1
    [ "$(logical_sector_size "$target")" = 4096 ] || exit 1
    echo NASFLOE_INSTALL_4KN_REJECTED
    exit 0
fi
[ "$plan" != sector-4k ]
if [ "$plan" = preview ]; then
    src_sys="/sys/block/${source##*/}"
    dst_sys="/sys/block/${target##*/}"
    for pair in "source $src_sys" "target $dst_sys"; do
        set -- $pair
        dev=$(cat "$2/dev")
        seq=$(cat "$2/diskseq")
        out=$(nasfloectl install-preview --json "$dev" "$seq")
        printf 'NASFLOE_PREVIEW_%s %s\n' "$1" "$out"
        if nasfloectl install-preview --json "$dev" "$((seq + 1))" >/tmp/preview-stale 2>/dev/null; then
            exit 1
        fi
        [ ! -s /tmp/preview-stale ]
    done
    for p in "$src_sys"/*; do
        [ -f "$p/partition" ] || continue
        if nasfloectl install-preview --json "$(cat "$p/dev")" "$(cat "$src_sys/diskseq")" >/tmp/preview-partition 2>/dev/null; then
            exit 1
        fi
        [ ! -s /tmp/preview-partition ]
        echo NASFLOE_PREVIEW_PARTITION_REFUSED
        exit 0
    done
    exit 1
fi
if [ "$plan" = cancel ]; then
    echo NASFLOE_INSTALL_CANCELLED
    exit 0
fi
target_sum=$(digest "$target")
if [ "$target_sum" != "$blank" ]; then
    [ "$plan" = occupied ] || [ "${usb_interactive:-0}" = 1 ] || exit 1
    echo NASFLOE_INSTALL_OCCUPIED_REJECTED
    exit 0
fi
[ "$plan" = approve ] # Never write when testing the negative case.
dd if="$source" of="$target" bs=1048576
sync
[ "$(digest "$target")" = "$media" ]
echo NASFLOE_INSTALL_COPIED
