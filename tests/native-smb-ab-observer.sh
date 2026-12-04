#!/bin/sh
# Late test observer for disposable copies only.
case "${1-}" in start) ;; *) exit 0 ;; esac
set -eu
trap 'echo NASFLOE_NATIVE_AB_FAILED' EXIT
# Exercise the shipped entry point; no observer substitutes for the binary.
status=$(nasfloe-update-status)
printf '%s\n' "$status"
recovery=$(nasfloe-update-status --recovery-json)
[ "$recovery" = "$(PATH=/no-executables /usr/bin/nasfloectl recovery --json)" ]
invalid_local=0
nasfloectl recovery --json --local >/dev/null 2>&1 || invalid_local=$?
[ "$invalid_local" = 2 ]
echo NASFLOE_NATIVE_CLI_RECOVERY_MATCH
printf 'NASFLOE_NATIVE_RECOVERY_JSON=%s\n' "$recovery"
invalid=0
nasfloe-update-status --apply >/dev/null 2>&1 || invalid=$?
[ "$invalid" = 2 ]
if printf '%s\n' "$status" | grep -qx 'reason=state_mount_mismatch'; then
    ! grep -q ' /run/nasfloe-state ' /proc/mounts || exit 1
    trap - EXIT
    exit 0
fi
slot=$(cat /etc/nasfloe-image-slot)
case "$slot" in A) part=2 ;; B) part=4 ;; *) exit 1 ;; esac
if ! grep -Eq "(^| )nasfloe_slot=$slot( |$)" /proc/cmdline; then
    # In the malformed loader-argument case, the intended system still boots,
    # but the positively identified state directory must not be mounted.
    ! grep -q ' /run/nasfloe-state ' /proc/mounts || exit 1
    trap - EXIT
    exit 0
fi
dev=$(awk '$5=="/" {n++; d=$3} END {if(n!=1) exit 1; print d}' /proc/self/mountinfo)
actual=$(readlink -f "/sys/dev/block/$dev")
[ "$(cat "$actual/partition")" = "$part" ]
state=/run/nasfloe-state
state_dev=$(awk -v p="$state" '$5==p {n++; d=$3} END {if(n!=1) exit 1; print d}' /proc/self/mountinfo)
actual_state=$(readlink -f "/sys/dev/block/$state_dev")
[ "${actual%/*}" = "${actual_state%/*}" ]
[ "$(cat "$actual_state/partition")" = 3 ]
printf 'NASFLOE_NATIVE_STATE_UUID=%s\n' "$(blkid "/dev/${actual_state##*/}" | awk '
    {for(i=2;i<=NF;i++) if($i ~ /^UUID=/) {gsub(/"/,"",$i); print substr($i,6)}}')"
# Only in this disposable guest: mount the other healthy slot without
# replaying its journal. Run the shipped command while the mount is live.
if [ "$slot" = A ] && printf '%s\n' "$status" | grep -qx 'inactive_slot_observation=B'; then
    for sibling in "${actual%/*}"/*/partition; do
        [ -f "$sibling" ] && [ "$(cat "$sibling")" = 4 ] || continue
        fixture=${sibling%/*}
        mountpoint=$(mktemp -d /run/nasfloe-slot-b.XXXXXX)
        if mount -t ext4 -o ro,noload "/dev/${fixture##*/}" "$mountpoint"; then
            during=$(nasfloe-update-status)
            during_recovery=$(nasfloe-update-status --recovery-json)
            umount "$mountpoint"
            rmdir "$mountpoint"
            printf '%s\n' "$during" | grep -qx 'inactive_slot_observation=unverified'
            ! printf '%s\n' "$during" | grep -q '^inactive_slot_capacity_bytes=' || exit 1
            during_warning=$(printf '%s\n' "$during" | grep '^settings_compatibility=')
            base_warning=$(printf '%s\n' "$status" | grep '^settings_compatibility=')
            [ "$during_warning" = "$base_warning" ]
            [ "$during_recovery" = "$recovery" ]
            [ "$(nasfloe-update-status)" = "$status" ]
            echo NASFLOE_NATIVE_MOUNTED_SLOT_WITHHELD
        else
            rmdir "$mountpoint"
        fi
        break
    done
fi
# Read each schema with the reader for the booted fixture slot.
if [ -x /opt/nasfloe-settings-fixture ] && [ -f "$state/settings-v1.db" ]; then
    if [ "$slot" = A ]; then
        /opt/nasfloe-settings-fixture check-v1
        echo NASFLOE_NATIVE_SETTINGS_V1_READABLE
    elif [ -f "$state/settings-v2.db" ]; then
        if /opt/nasfloe-settings-fixture check-v2 2>/dev/null; then
            echo NASFLOE_NATIVE_SETTINGS_V2_READABLE
        else
            /opt/nasfloe-settings-fixture check-v2-edited
            echo NASFLOE_NATIVE_SETTINGS_V2_EDIT_READABLE
        fi
    fi
fi
if [ -f /etc/nasfloe-native-test-release ]; then
    if [ "$(cat /etc/nasfloe-native-test-release)" = nasfloe-native-signed-guest-2 ]; then
        [ "$slot" = B ]
        [ "$(cat "$state/fixture-settings")" = volume_label=keep-me ]
        echo NASFLOE_NATIVE_TRIAL_SETTINGS_OK
    fi
    printf 'NASFLOE_NATIVE_TEST_RELEASE=%s\n' "$(cat /etc/nasfloe-native-test-release)"
fi
if [ -f /opt/nasfloe-verify-test/run.sh ]; then
    sh /opt/nasfloe-verify-test/run.sh
fi
# A bind of the exact same inode creates another mount ID. It must
# withhold the observation rather than accepting a substituted file.
if printf '%s\n' "$status" | grep -qx floor_record=observed; then
    floor=/run/nasfloe-state/update-floor
    mount --bind "$floor" "$floor"
    hidden=$(nasfloe-update-status)
    umount "$floor"
    printf '%s\n' "$hidden" | grep -qx floor_record=unverified
    printf '%s\n' "$hidden" | grep -qx settings_compatibility=unknown
    ! printf '%s\n' "$hidden" | grep -q '^observed_floor_release=' || exit 1
    [ "$(nasfloe-update-status)" = "$status" ]
fi
if printf '%s\n' "$status" | grep -qx pending_record=observed; then
    pending=$state/update-pending
    mount --bind "$pending" "$pending"
    hidden=$(nasfloe-update-status)
    umount "$pending"
    printf '%s\n' "$hidden" | grep -qx pending_record=unverified
    ! printf '%s\n' "$hidden" | grep -q '^observed_pending_' || exit 1
    [ "$(nasfloe-update-status)" = "$status" ]
    echo NASFLOE_NATIVE_PENDING_SUBSTITUTION_REJECTED
fi
proof_rc=0
proof=$(nasfloe-update-status --booted-proof) || proof_rc=$?
case "$proof_rc" in
    0) proof_result=verified_under_running_policy ;;
    1) proof_result=unverified ;;
    *) exit 1 ;;
esac
[ "$proof" = "$(printf 'booted_payload=%s\nboot_attempt=unverified\nupdate_apply=unavailable' "$proof_result")" ]
json=$(nasfloectl recovery --booted-proof --json)
[ "$json" = "$(printf '{"schema":1,"booted_payload":"%s","boot_attempt":"unverified","update_apply":"unavailable"}' "$proof_result")" ]
if nasfloectl recovery --booted-proof --json --local >/dev/null 2>&1; then
    exit 1
fi
echo "NASFLOE_NATIVE_PROOF_JSON=$json"
echo "NASFLOE_NATIVE_BOOT_PROOF=$proof_result"
echo "NASFLOE_NATIVE_AB_OK slot=$slot"
trap - EXIT
