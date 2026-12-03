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
/opt/nasfloe-held-write --uefi-write-test "$sibling" \
    "$(cat "$found/dev")" "$(cat "${root_sys%/*}/diskseq")"
rmdir /run/nasfloe-claim-fixture
[ "$(nasfloe-update-status)" = "$status" ]
echo NASFLOE_NATIVE_HELD_WRITE_OK
trap - EXIT
