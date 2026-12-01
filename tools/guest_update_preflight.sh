#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Read-only development guest gateway. Bundle files live on trusted offline media.
set -efu
export LC_ALL=C
tools=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root=
source=guest
if [ "${1:-}" = --fixture-root ]; then
    [ "$#" = 3 ] && [ -d "$2" ] || exit 2
    root=$(CDPATH= cd -- "$2" && pwd)
    source=fixture_input
    shift 2
fi
[ "$#" = 1 ] || { echo "usage: sh guest_update_preflight.sh BUNDLE_DIR" >&2; exit 2; }
bundle=$1
observe() {
    if [ "$source" = guest ]; then
        sh "$tools/guest_slot_preflight.sh" --update-context
    else
        sh "$tools/guest_slot_preflight.sh" --update-context --fixture-root "$root"
    fi
}
reject() {
    echo "rejected: $1" >&2
    exit 1
}
state_mount() {
    # Require the root of the observed ext4 partition, without nested mounts.
    awk -v dev="$1" '
        $5 ~ /^\/nasfloe-state\// { bad = 1 }
        $5 == "/nasfloe-state" {
            n++
            if ($3 != dev || $4 != "/" || $6 !~ /(^|,)ro(,|$)/) bad = 1
            for (i = 7; i <= NF && $i != "-"; i++) {}
            if (i + 3 != NF || $(i+1) != "ext4" || $(i+3) !~ /(^|,)ro(,|$)/) bad = 1
            print
        }
        END { if (n != 1 || bad) exit 1 }
    ' "$root/proc/self/mountinfo"
}

first=$(observe) || reject slot_identity
set -- $first
[ "$#" = 7 ] || reject slot_identity
mount=$(state_mount "$7") || reject state_mount
[ ! -L "$root/nasfloe-state" ] || reject state_mount
"$tools/guest_update_verify" "$root/etc/nasfloe/update.pub" \
    "$root/nasfloe-state/update-policy" "$3" "$5" "$bundle" || reject bundle_or_policy
second=$(observe) && [ "$first" = "$second" ] || reject observation_changed
after=$(state_mount "$7") && [ "$after" = "$mount" ] || reject observation_changed
printf '{"source":"%s","status":"verified","running":"%s","target":"%s","mutations_authorized":false}\n' "$source" "$3" "$5"
