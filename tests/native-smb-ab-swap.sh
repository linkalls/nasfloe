#!/bin/sh
# Test-only observer for a host-created disposable inactive swap partition.
case "${1-}" in start) ;; *) exit 0 ;; esac
set -eu
step=init
trap 'echo "NASFLOE_NATIVE_AB_FAILED swap:$step"' EXIT
grep -q '^Filename' /proc/swaps
[ "$(wc -l </proc/swaps)" -eq 1 ]
root_dev=$(awk '$5=="/" {n++; d=$3} END {if(n!=1) exit 1; print d}' /proc/self/mountinfo)
root=$(readlink -f "/sys/dev/block/$root_dev")
[ "$(cat "$root/partition")" = 2 ]
found=
for entry in "${root%/*}"/*/partition; do
    [ -f "$entry" ] && [ "$(cat "$entry")" = 4 ] || continue
    [ -z "$found" ]
    found=${entry%/*}
done
[ -n "$found" ]
step=identify
is_fixture_swap() {
    [ -b "$1" ] &&
    # The minimal BusyBox blkid omits swap probing. Bind activation
    # to the 4 KiB swap header and test label seeded by the host.
    [ "$(dd if="$1" bs=1 skip=1052 count=12 2>/dev/null)" = nasfloe-swap ] &&
    [ "$(dd if="$1" bs=1 skip=4086 count=10 2>/dev/null)" = SWAPSPACE2 ]
}
swap="/dev/${found##*/}"
unrelated=/etc/nasfloe-test-unrelated-swap
if [ -f "$unrelated" ]; then
    swap=
    for obj in /sys/class/block/*; do
        [ "$(readlink -f "$obj")" != "${root%/*}" ] && [ ! -f "$obj/partition" ] || continue
        dev=/dev/${obj##*/}
        [ "$(cat "$obj/size")" = 163840 ] && is_fixture_swap "$dev" || continue
        [ -z "$swap" ]
        swap=$dev
    done
fi
[ -n "$swap" ] && is_fixture_swap "$swap"
step=initial-status
before=$(nasfloe-update-status)
printf '%s\n' "$before" | grep -qx 'inactive_slot_observation=B'
printf '%s\n' "$before" | grep -qx 'inactive_slot_capacity_bytes=83886080'
step=swapon
swapon "$swap"
trap 'swapoff "$swap"; echo "NASFLOE_NATIVE_AB_FAILED swap:$step"' EXIT
step=active-status
awk -v s="$swap" 'NR>1 && $1==s && $2=="partition" {ok=1} END {exit !ok}' /proc/swaps
during=$(nasfloe-update-status)
if [ -f "$unrelated" ]; then
    [ "$during" = "$before" ]
else
    printf '%s\n' "$during" | grep -qx 'inactive_slot_observation=unverified'
    ! printf '%s\n' "$during" | grep -q '^inactive_slot_capacity_bytes='
    rc=0
    fit=$(nasfloe-update-status --candidate /no-fixture-manifest /no-signature /no-payload) || rc=$?
    [ "$rc" -eq 1 ]
    printf '%s\n' "$fit" | grep -qx 'candidate_fit=unverified'
fi
swapoff "$swap"
step=restored-status
trap 'echo "NASFLOE_NATIVE_AB_FAILED swap:$step"' EXIT
[ "$(nasfloe-update-status)" = "$before" ]
if [ -f "$unrelated" ]; then
    echo NASFLOE_NATIVE_UNRELATED_SWAP_CLEAR
else
    echo NASFLOE_NATIVE_INACTIVE_SWAP_WITHHELD
fi
trap - EXIT
