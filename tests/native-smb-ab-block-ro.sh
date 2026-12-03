#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Loaded only by the host-created disposable QEMU fixture.
case "${1-}" in start) ;; *) exit 0 ;; esac
set -eu
step=identify
trap 'echo "NASFLOE_NATIVE_AB_FAILED block-ro:$step"' EXIT
root_dev=$(awk '$5=="/" {n++; d=$3} END {if(n!=1) exit 1; print d}' /proc/self/mountinfo)
root=$(readlink -f "/sys/dev/block/$root_dev")
[ "$(cat "$root/partition")" = 2 ]
disk=${root%/*}
target=
for entry in "$disk"/*/partition; do
    [ -f "$entry" ] && [ "$(cat "$entry")" = 4 ] || continue
    [ -z "$target" ]
    target=${entry%/*}
done
[ -n "$target" ]
cd /opt/nasfloe-verify-test
checked_status() {
    nasfloe-update-status --candidate next-manifest next-signature payload
}
step=initial
before=$(nasfloe-update-status)
printf '%s\n' "$before" | grep -qx 'inactive_slot_observation=B'
printf '%s\n' "$before" | grep -qx 'inactive_slot_capacity_bytes=83886080'
before_fit=$(checked_status)
printf '%s\n' "$before_fit" | grep -qx 'candidate_fit=within_observed_capacity'
for obj in "$target" "$disk"; do
    step="set:${obj##*/}"
    dev=/dev/${obj##*/}
    [ "$(cat "$target/ro")" = 0 ] && [ "$(cat "$disk/ro")" = 0 ]
    /opt/nasfloe-test-block-ro "$dev" 1
    trap '/opt/nasfloe-test-block-ro "$dev" 0; echo "NASFLOE_NATIVE_AB_FAILED block-ro:$step"' EXIT
    [ "$(cat "$obj/ro")" = 1 ]
    # Setting only the partition must leave the parent writable.
    [ "$obj" = "$disk" ] || [ "$(cat "$disk/ro")" = 0 ]
    step="withheld:${obj##*/}"
    during=$(nasfloe-update-status)
    printf '%s\n' "$during" | grep -qx 'inactive_slot_observation=unverified'
    ! printf '%s\n' "$during" | grep -q '^inactive_slot_capacity_bytes='
    rc=0
    fit=$(checked_status) || rc=$?
    [ "$rc" -eq 1 ]
    printf '%s\n' "$fit" | grep -qx 'candidate_fit=unverified'
    ! printf '%s\n' "$fit" | grep -q '^inactive_slot_capacity_bytes='
    /opt/nasfloe-test-block-ro "$dev" 0
    trap 'echo "NASFLOE_NATIVE_AB_FAILED block-ro:$step"' EXIT
    step="restored:${obj##*/}"
    [ "$(nasfloe-update-status)" = "$before" ]
    [ "$(checked_status)" = "$before_fit" ]
done
echo NASFLOE_NATIVE_BLOCK_RO_WITHHELD_AND_RESTORED
trap - EXIT
