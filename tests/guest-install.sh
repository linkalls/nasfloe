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
target_serial=
for arg in $(cat /proc/cmdline); do
    case "$arg" in
        nf_install=approve|nf_install=cancel|nf_install=occupied|nf_install=preview|nf_install=sector-4k) plan=${arg#*=} ;;
        nf_install=usb) plan=usb ;;
        nf_target=*) target_serial=${arg#*=} ;;
        nf_zero=*) blank=${arg#*=} ;;
        nf_media=*) media=${arg#*=} ;;
        nf_sectors=*) size=${arg#*=} ;;
    esac
done
[ -n "$plan" ]
[ "${#blank}" -eq 64 ]
[ "${#media}" -eq 64 ]
[ "$size" -gt 0 ]
if [ "$plan" = usb ]; then
    case "$target_serial" in nf-t-*) ;; *) exit 1 ;; esac
    suffix=${target_serial#nf-t-}
    [ "${#suffix}" -eq 12 ]
    case "$suffix" in *[!0-9a-f]*) exit 1 ;; esac
else
    target_serial=nf-install-target
fi
disk() {
    found=
    for p in /sys/class/block/vd*; do
        [ -d "$p" ] || continue
        [ ! -e "$p/partition" ] || continue
        serial=$(cat "$p/serial") || return 1
        [ "$serial" = "$1" ] || continue
        [ -z "$found" ] || return 2
        [ "$(cat "$p/size")" = "$size" ] || return 1
        [ "$(cat "$p/ro")" = "$2" ] || return 1
        [ -b "/dev/${p##*/}" ] || return 1
        holders=$(ls "$p/holders") || return 1
        [ -z "$holders" ] || return 1
        found="/dev/${p##*/}"
    done
    [ -n "$found" ] || return 1
    printf '%s\n' "$found"
}
usb_payload() {
    payload=
    for p in /sys/block/sd*; do
        case "$(readlink -f "$p")" in */usb[0-9]*/*) ;; *) continue ;; esac
        [ "$(cat "$p/ro")" = 1 ] || continue
        part="$p/${p##*/}2"
        [ -r "$part/partition" ] || continue
        [ "$(cat "$part/partition")" = 2 ] || return 1
        [ "$(cat "$part/size")" = "$size" ] || return 1
        [ -z "$payload" ] || return 1
        payload="/dev/${part##*/}"
    done
    [ -b "$payload" ] || return 1
    printf '%s\n' "$payload"
}
if [ "$plan" = usb ]; then
    for attempt in 1 2 3 4 5 6 7 8 9 10; do
        if source=$(usb_payload); then break; fi
        sleep 1
    done
    [ -b "$source" ]
    source_disk=${source%2}
else
    source=$(disk nf-install-media 1)
    source_disk=$source
fi
target=$(disk "$target_serial" 0) || {
    rc=$?
    [ "$plan" = usb ] && [ "$rc" -eq 2 ] || exit 1
    echo NASFLOE_INSTALL_AMBIGUOUS_TARGET
    exit 0
}
guard=$(disk nf-install-preserve 0)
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
    identity() {
        node="/sys/block/${1##*/}"
        dev=$(cat "$node/dev") || return 1
        seq=$(cat "$node/diskseq") || return 1
        [ -n "$dev" ] && [ -n "$seq" ] || return 1
        printf '%s@%s\n' "$dev" "$seq"
    }
    target_id=$(identity "$target")
    source_id=$(identity "$source_disk")
    guard_id=$(identity "$guard")
    confirmation="INSTALL $target_serial $target_id $size"
    printf 'Target %s. To copy, type the serial, device number@disk sequence and sector count exactly as shown.\n' "$target"
    printf 'NASFLOE_USB_CONFIRM %s\n' "$confirmation"
    answer=
    IFS= read -r answer </dev/ttyS0 || answer=
    if [ "$answer" != "$confirmation" ]; then
        echo NASFLOE_INSTALL_CANCELLED
        exit 0
    fi
    # Pin both devices across the final checks and copy through these open
    # descriptors. A replacement at the same /dev path cannot redirect dd.
    exec 3<>"$target" 4<"$source"
    [ "$(disk "$target_serial" 0)" = "$target" ]
    [ "$(disk nf-install-preserve 0)" = "$guard" ]
    [ "$(usb_payload)" = "$source" ]
    [ "$(identity "$target")" = "$target_id" ]
    [ "$(identity "$guard")" = "$guard_id" ]
    [ "$(identity "$source_disk")" = "$source_id" ]
    for part in "/sys/block/${target##*/}"/*/partition; do
        [ ! -e "$part" ] || exit 1
    done
    plan=approve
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
if [ "${usb_interactive:-0}" = 1 ]; then
    [ "$(identity "$target")" = "$target_id" ]
    dd bs=1048576 <&4 >&3
else
    dd if="$source" of="$target" bs=1048576
fi
sync
[ "$(digest "$target")" = "$media" ]
echo NASFLOE_INSTALL_COPIED
