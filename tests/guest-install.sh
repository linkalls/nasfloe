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
        nf_install=approve|nf_install=cancel|nf_install=occupied) plan=${arg#*=} ;;
        nf_zero=*) blank=${arg#*=} ;;
        nf_media=*) media=${arg#*=} ;;
        nf_sectors=*) size=${arg#*=} ;;
    esac
done
[ -n "$plan" ] && [ "${#blank}" -eq 64 ] && [ "${#media}" -eq 64 ]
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
source=$(disk media 1)
target=$(disk target 0)
guard=$(disk preserve 0)
[ "$source" != "$target" ] && [ "$guard" != "$target" ] && [ "$guard" != "$source" ]
digest() {
    sum=$(sha256sum "$1") || return 1
    printf '%s\n' "${sum%% *}"
}
[ "$(digest "$source")" = "$media" ]
if [ "$plan" = cancel ]; then
    echo NASFLOE_INSTALL_CANCELLED
    exit 0
fi
if [ "$(digest "$target")" != "$blank" ]; then
    [ "$plan" = occupied ] || exit 1
    echo NASFLOE_INSTALL_OCCUPIED_REJECTED
    exit 0
fi
[ "$plan" = approve ] # Never write when testing the negative case.
dd if="$source" of="$target" bs=1048576
sync
[ "$(digest "$target")" = "$media" ]
echo NASFLOE_INSTALL_COPIED
