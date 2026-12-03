#!/bin/sh
# This init observer is installed by the host test on a disposable A slot only.
case "${1-}" in start) ;; *) exit 0 ;; esac
set -eu
trap 'echo NASFLOE_NATIVE_AB_FAILED' EXIT
status=$(nasfloe-update-status)
for field in update_apply=unavailable active_slot=A state=sibling_readonly \
    inactive_slot_observation=B inactive_slot_capacity_bytes=83886080; do
    printf '%s\n' "$status" | grep -qx "$field"
done
root_dev=$(awk '$5=="/" {n++; d=$3} END {if(n!=1) exit 1; print d}' /proc/self/mountinfo)
root_sys=$(readlink -f "/sys/dev/block/$root_dev")
[ "$(cat "$root_sys/partition")" = 2 ]
found=
for candidate in "${root_sys%/*}"/*/partition; do
    [ -f "$candidate" ] && [ "$(cat "$candidate")" = 4 ] || continue
    [ -z "$found" ]
    found=${candidate%/*}
done
[ -n "$found" ]
sibling="/dev/${found##*/}"
[ -b "$sibling" ]
mkdir /run/nasfloe-claim-fixture
dev=$(cat "$found/dev")
seq=$(cat "${root_sys%/*}/diskseq")
if [ -x /opt/nasfloe-signed-writer ]; then
    if [ -f /etc/nasfloe-test-power-cut ]; then
        [ "$(cat /run/nasfloe-state/fixture-settings)" = volume_label=keep-me ]
    fi
    media=
    retry=
    for serial in /sys/class/block/*/serial; do
        [ -f "$serial" ] || continue
        case "$(cat "$serial")" in
            NASFLOE_TEST_PAYLOAD) ;;
            NASFLOE_TEST_RETRY|NASFLOE_TEST_BAD)
                [ -f /etc/nasfloe-test-power-cut ]
                [ ! -f /etc/nasfloe-test-reject-only ]
                retry=$(cat "$serial")
                ;;
            *) continue ;;
        esac
        [ -z "$media" ]
        media=${serial%/*}
    done
    if [ -z "$media" ] && [ -f /etc/nasfloe-test-power-cut ]; then
        rmdir /run/nasfloe-claim-fixture
        [ "$(nasfloe-update-status)" = "$status" ]
        echo NASFLOE_NATIVE_SIGNED_GUEST_RECOVERY_NO_MEDIA
        trap - EXIT
        exit 0
    fi
    [ -n "$media" ]
    [ "$(cat "$media/ro")" = 1 ]
    [ "$(readlink -f "$media")" != "${root_sys%/*}" ]
    mkdir /run/nasfloe-candidate
    mount -t ext4 -o ro,noload,nodev,nosuid,noexec "/dev/${media##*/}" /run/nasfloe-candidate
    sig=/run/nasfloe-candidate/signature
    if [ -f /etc/nasfloe-test-reject-only ] || [ "$retry" = NASFLOE_TEST_BAD ]; then
        rc=0
        /opt/nasfloe-signed-writer "$sibling" "$dev" "$seq" \
            /run/nasfloe-candidate/manifest /run/nasfloe-candidate/bad-signature \
            /run/nasfloe-candidate/payload > /run/nasfloe-test-rejection 2>&1 || rc=$?
        [ "$rc" -eq 1 ]
        grep -qx 'rejected: invalid signature' /run/nasfloe-test-rejection
        echo NASFLOE_NATIVE_SIGNED_GUEST_REFUSED
    else
        set --
        if [ -f /etc/nasfloe-test-power-cut ] && [ -z "$retry" ]; then
            set -- --power-cut
        fi
        /opt/nasfloe-signed-writer "$sibling" "$dev" "$seq" \
            /run/nasfloe-candidate/manifest "$sig" /run/nasfloe-candidate/payload "$@"
    fi
    if [ "$retry" = NASFLOE_TEST_RETRY ]; then
        echo NASFLOE_NATIVE_SIGNED_GUEST_RETRY_OK
    fi
    umount /run/nasfloe-candidate
    rmdir /run/nasfloe-candidate
else
    /opt/nasfloe-held-write --uefi-write-test "$sibling" "$dev" "$seq"
fi
rmdir /run/nasfloe-claim-fixture
[ "$(nasfloe-update-status)" = "$status" ]
echo NASFLOE_NATIVE_HELD_WRITE_OK
trap - EXIT
