#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Observe the development fixture from procfs and sysfs only.
export LC_ALL=C
set -f

boot_slot() {
    awk '
        /"/ { unsupported = 1 }
        {
            for (i = 1; i <= NF; i++) {
                if ($i == "--") unsupported = 1
                if ($i ~ /^nasfloe_boot(=|$)/) {
                    boots++
                    boot = $i
                }
                if ($i ~ /^nasfloe_slot(=|$)/) {
                    slots++
                    slot = $i
                }
            }
        }
        END {
            if (NR == 1 && !unsupported && boots == 1 && slots == 1 &&
                boot == "nasfloe_boot=uefi-disk" && slot ~ /^nasfloe_slot=[AB]$/) {
                print substr(slot, length(slot))
            }
        }' "$1"
}

layout() (
    # Expand kernel directory names without relying on a device naming scheme.
    set +f
    [ -d "$1" ] && [ -r "$1" ] && [ -x "$1" ] || return 2
    selected=
    for disk in "$1"/*; do
        if [ ! -e "$disk" ] && [ ! -L "$disk" ] && [ "$disk" = "$1/*" ]; then
            break
        fi
        [ -d "$disk" ] && [ -r "$disk" ] && [ -x "$disk" ] || return 2
        for part in "$disk"/*; do
            [ ! -L "$part" ] && [ -f "$part/partition" ] || continue
            [ -z "$selected" ] || return 3
            selected=$disk
            break
        done
    done
    [ -n "$selected" ] || return 4
    disk_dev=$(cat "$selected/dev") && seq=$(cat "$selected/diskseq") || return 2
    printf '%s %s\n' "$disk_dev" "$seq"
    for part in "$selected"/*; do
        [ ! -L "$part" ] && [ -f "$part/partition" ] || continue
        number=$(cat "$part/partition") && start=$(cat "$part/start") &&
            size=$(cat "$part/size") && dev=$(cat "$part/dev") || return 2
        name=$(awk '/^PARTNAME=/ { n++; name = $0 }
            END {
                if (n == 1 && name ~ /^PARTNAME=(esp|slot-a|slot-b|state)$/)
                    print substr(name, 10)
            }' "$part/uevent") || return 2
        printf '%s %s %s %s %s\n' "$number" "$name" "$start" "$size" "$dev"
    done
)

slot_devices() {
    awk '
        BEGIN {
            name[1] = "esp"; name[2] = "slot-a"; name[3] = "slot-b"; name[4] = "state"
            start[1] = "2048"; start[2] = "83968"; start[3] = "116736"; start[4] = "149504"
            size[1] = "81920"; size[2] = size[3] = size[4] = "32768"
        }
        function valid_dev(s) { return s ~ /^(0|[1-9][0-9]*):(0|[1-9][0-9]*)$/ }
        NR == 1 {
            if (NF != 2 || !valid_dev($1) || $2 !~ /^[1-9][0-9]*$/) exit 1
            disk = $1
            seq = $2
            used[disk] = 1
            next
        }
        {
            if (NF != 5 || $1 !~ /^[1-4]$/ || $2 != name[$1] ||
                ("s" $3) != ("s" start[$1]) || ("s" $4) != ("s" size[$1]) ||
                !valid_dev($5) || used[$5] || slot[$1] != "") exit 1
            slot[$1] = $5
            used[$5] = 1
        }
        END {
            if (NR != 5 || slot[1] == "" || slot[2] == "" || slot[3] == "" || slot[4] == "")
                exit 1
            print disk, seq, slot[2], slot[3], slot[4]
        }'
}

unresolved() {
    printf '{"schema":1,"source":"%s","status":"%s","active":null,"inactive":null,"mutations_authorized":false}\n' "$source" "$1"
    exit 1
}

usage() {
    printf 'Usage: sh guest_slot_preflight.sh [--fixture-root DIRECTORY]\n' >&2
    exit 2
}

update_context=false
if [ "$1" = --update-context ]; then update_context=true; shift; fi
source=guest
root=
case $# in
    0) ;;
    2)
        [ "$1" = "--fixture-root" ] && [ -n "$2" ] || usage
        source=fixture_input
        root=$2
        ;;
    *) usage ;;
esac

slot=$(boot_slot "$root/proc/cmdline" 2>/dev/null) || unresolved scan_incomplete
[ -n "$slot" ] || unresolved unresolved_boot_marker
first=$(layout "$root/sys/block" 2>/dev/null)
case $? in
    0) ;;
    3) unresolved ambiguous_partitioned_disks ;;
    4) unresolved fixture_layout_mismatch ;;
    *) unresolved scan_incomplete ;;
esac
identity=$(printf '%s\n' "$first" | slot_devices) || unresolved fixture_layout_mismatch
second=$(layout "$root/sys/block" 2>/dev/null) || unresolved observation_changed
slot_after=$(boot_slot "$root/proc/cmdline" 2>/dev/null) || unresolved observation_changed
[ "$first" = "$second" ] && [ "$slot" = "$slot_after" ] || unresolved observation_changed

set -- $identity
case "$slot" in
    A) other=B; active_dev=$3; inactive_dev=$4; active_num=2; inactive_num=3 ;;
    B) other=A; active_dev=$4; inactive_dev=$3; active_num=3; inactive_num=2 ;;
esac
if [ "$update_context" = true ]; then
    # Private interface to guest_update_preflight.sh, including state identity.
    printf '%s %s %s %s %s %s %s\n' "$1" "$2" "$slot" "$active_dev" "$other" "$inactive_dev" "$5"
    exit 0
fi
printf '{"schema":1,"source":"%s","status":"observed","disk":{"dev":"%s","diskseq":"%s"},' "$source" "$1" "$2"
printf '"active":{"slot":"%s","partition":%s,"dev":"%s"},' "$slot" "$active_num" "$active_dev"
printf '"inactive":{"slot":"%s","partition":%s,"dev":"%s"},"mutations_authorized":false}\n' "$other" "$inactive_num" "$inactive_dev"
