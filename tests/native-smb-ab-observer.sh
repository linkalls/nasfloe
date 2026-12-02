#!/bin/sh
# Late test observer for disposable copies only.
case "${1-}" in start) ;; *) exit 0 ;; esac
set -eu
trap 'echo NASFLOE_NATIVE_AB_FAILED' EXIT
# Exercise the shipped entry point; no observer substitutes for the binary.
status=$(nasfloe-update-status)
printf '%s\n' "$status"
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
if [ -f /etc/nasfloe-native-test-release ]; then
    printf 'NASFLOE_NATIVE_TEST_RELEASE=%s\n' "$(cat /etc/nasfloe-native-test-release)"
fi
if [ -f /opt/nasfloe-verify-test/run.sh ]; then
    sh /opt/nasfloe-verify-test/run.sh
fi
echo "NASFLOE_NATIVE_AB_OK slot=$slot"
trap - EXIT
