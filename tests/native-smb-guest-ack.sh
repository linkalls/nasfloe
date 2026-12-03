#!/bin/sh
# Injected into signed B only for --guest-ready. Not copied into the OS.
[ "${1:-}" = start ] || exit 0
grep -qw nasfloe_guest_ack=1 /proc/cmdline || exit 0
set -eu
exec >/dev/console 2>&1
fail() { echo "NASFLOE_NATIVE_GUEST_ACK_REJECTED $1"; exit 1; }

[ "$(cat /etc/nasfloe-image-slot)" = B ] || fail slot
case "$(cat /etc/nasfloe-native-test-release)" in
    native-update-test-release-2|nasfloe-native-signed-guest-2) ;;
    *) fail release ;;
esac
# The harness supplies the release number from the verified test manifest.
# A release-marker string alone cannot confirm a mismatched running policy.
expected_release=$(awk '{
    for (i=1; i<=NF; i++) if ($i ~ /^nasfloe_guest_ack_expected=/) {
        n++; value=substr($i, length("nasfloe_guest_ack_expected=")+1)
    }
} END {if(n!=1 || value !~ /^[1-9][0-9]*$/ || length(value)>18) exit 1; print value}' /proc/cmdline) ||
    fail expected-release
policy=$(/usr/bin/nasfloe-update-verify --installed-policy-status) || fail running-policy
[ "$policy" = "$(printf 'candidate_policy=running_image\nrunning_release=%s' "$expected_release")" ] ||
    fail running-release
# Reuse the stock mount's checks, then independently bind that result to the
# actual mounted B, its p3 sibling and the exact UUID recorded by the harness.
mount_id() {
    awk -v point="$1" '$5==point {n++; d=$3; if($4!="/" || $6 !~ /^ro(,|$)/) bad=1;
        for(i=7;i<NF;i++) if($i=="-" && $(i+1)=="ext4") ext=1}
        END {if(n!=1 || bad || !ext) exit 1; print d}' /proc/self/mountinfo
}
point=/run/nasfloe-state
root_id=$(mount_id /) || fail root-mount
state_id=$(mount_id "$point") || fail state-mount
root=$(readlink -f "/sys/dev/block/$root_id") || fail root-device
state=$(readlink -f "/sys/dev/block/$state_id") || fail state-device
[ "${root%/*}" = "${state%/*}" ] &&
    [ "$(cat "$root/partition")" = 4 ] && [ "$(cat "$state/partition")" = 3 ] &&
    [ "$(cat "$state/size")" = 32768 ] && [ -z "$(ls -A "$state/holders")" ] ||
    fail partition
dev="/dev/${state##*/}"
[ -b "$dev" ] &&
    [ "$(stat -c '%t:%T' "$dev")" = "$(printf '%x:%x' "${state_id%:*}" "${state_id#*:}")" ] ||
    fail identity
expected=$(cat /etc/nasfloe-native-test-state-uuid)
blkid "$dev" | awk -v token="UUID=\"$expected\"" '
    NR==1 {for(i=2;i<=NF;i++){if($i==token) u++; if($i=="TYPE=\"ext4\"") f++}}
    END {exit !(NR==1 && u==1 && f==1)}' || fail filesystem
[ -f "$point/settings.conf" ] && [ ! -L "$point/settings.conf" ] &&
    [ "$(cat "$point/settings.conf")" = "$(printf 'schema=1\nname=native-guest-ack-test')" ] ||
    fail settings
[ -z "$(awk -v dev="$state_id" -v point="$point" '$3==dev && $5!=point {print}' /proc/self/mountinfo)" ] ||
    fail duplicate-mount
# Only the signed lab candidate can enter this stall. Leave disk mounts
# readonly and let the virtual watchdog reset the VM, not a reboot command.
if grep -qw nasfloe_guest_ack_watchdog=1 /proc/cmdline; then
    modprobe i6300esb heartbeat=6 || fail watchdog-driver
    [ "$(cat /sys/class/watchdog/watchdog0/identity)" = "i6300ESB timer" ] &&
        [ "$(cat /sys/class/watchdog/watchdog0/timeout)" = 6 ] &&
        [ -c /dev/watchdog0 ] || fail watchdog-identity
    exec 9>/dev/watchdog0
    [ "$(cat /sys/class/watchdog/watchdog0/state)" = active ] || fail watchdog-state
    printf 1 >&9 || fail watchdog-keepalive
    echo NASFLOE_NATIVE_GUEST_ACK_WATCHDOG_ARMED
    while :; do sleep 1; done
fi
# An already acknowledged B can perform one deliberate lab-only edit.
# Require the exact current acknowledgement before making the mount writable.
edit=0
if grep -qw nasfloe_guest_settings_edit=1 /proc/cmdline; then
    [ -f "$point/boot-good.env" ] && [ ! -L "$point/boot-good.env" ] &&
        cmp -s /etc/nasfloe-native-test-good-env "$point/boot-good.env" ||
        fail unacknowledged-settings-edit
    /opt/nasfloe-settings-fixture check-v2 || fail settings-v2-preflight
    edit=1
elif grep -qw nasfloe_guest_ack_schema=1 /proc/cmdline; then
    /opt/nasfloe-settings-fixture check-v1 || fail settings-v1-preflight
fi
umount "$point" || fail unmount
mount -t ext4 -o rw,nodev,nosuid,noexec "$dev" "$point" || fail readonly-transition
trap 'umount "$point" || echo NASFLOE_NATIVE_GUEST_ACK_UNMOUNT_FAILED' EXIT
umask 077
if [ "$edit" = 1 ]; then
    /opt/nasfloe-settings-fixture edit-v2 || fail edit-settings
    sync
    umount "$point" || fail edited-unmount
    trap - EXIT
    mount -t ext4 -o ro,noload,nodev,nosuid,noexec "$dev" "$point" || fail readonly-restore
    [ "$(mount_id "$point")" = "$state_id" ] || fail readonly-readback
    /opt/nasfloe-settings-fixture check-v2-edited || fail edited-readback
    echo NASFLOE_NATIVE_SETTINGS_V2_EDIT_SYNCED
    exit 0
fi
# Optional fixture transition. The old database is never a write target.
# The new database is committed on a per-schema copy before boot-good.
if grep -qw nasfloe_guest_ack_schema=1 /proc/cmdline; then
    [ ! -e "$point/settings-v2.db" ] && [ ! -L "$point/settings-v2.db" ] ||
        fail settings-v2-exists
    /opt/nasfloe-settings-fixture stage || fail migrate
    sync
    if grep -qw nasfloe_guest_ack_schema_cut=temporary /proc/cmdline; then
        echo NASFLOE_NATIVE_SETTINGS_COPY_SYNCED
        while :; do sleep 1; done
    fi
    mv "$point/settings-v2.tmp" "$point/settings-v2.db" || fail publish-settings
    sync
    /opt/nasfloe-settings-fixture check-v2 || fail readback-settings
    echo NASFLOE_NATIVE_SETTINGS_V2_SYNCED
fi
[ ! -e "$point/boot-good.env" ] && [ ! -L "$point/boot-good.env" ] ||
    fail already-present
(set -C; cat /etc/nasfloe-native-test-good-env >"$point/boot-good.tmp") || fail create
sync
# Only the disposable power-cut case halts here. Never publish the record
# after signalling that the harness can cut power.
if grep -qw nasfloe_guest_ack_cut=before-rename /proc/cmdline; then
    echo NASFLOE_NATIVE_GUEST_ACK_TEMP_SYNCED
    while :; do sleep 1; done
fi
mv "$point/boot-good.tmp" "$point/boot-good.env" || fail publish
sync
if grep -qw nasfloe_guest_ack_cut=after-sync /proc/cmdline; then
    echo NASFLOE_NATIVE_GUEST_ACK_PUBLISHED_SYNCED
    while :; do sleep 1; done
fi
umount "$point" || fail durable-unmount
trap - EXIT
# Re-establish the readonly invariant for the rest of this boot.
mount -t ext4 -o ro,noload,nodev,nosuid,noexec "$dev" "$point" || fail readonly-restore
[ "$(mount_id "$point")" = "$state_id" ] || fail readonly-readback
echo NASFLOE_NATIVE_GUEST_ACK_DURABLE
