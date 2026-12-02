#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Injected into a disposable root image only.
set -eu
cd /opt/nasfloe-verify-test
verify=nasfloe-update-verify
good=$("$verify" key 1 manifest signature payload)
[ "$good" = 'candidate_bytes=verified
release=2
size=131073
update_apply=unavailable' ]
reject() {
    reason=$1
    shift
    rc=0
    result=$("$verify" "$@" 2>&1) || rc=$?
    [ "$rc" = 1 ] && [ "$result" = "rejected: $reason" ] || {
        printf 'unexpected verify result: %s %s\n' "$rc" "$result" >&2
        exit 1
    }
}
if [ -f /etc/nasfloe-native-test-release ]; then
    expected=2
    reject 'release must increase' --installed manifest signature payload
else
    expected=1
    [ "$("$verify" --installed manifest signature payload)" = "$good" ]
fi
next=$(printf '%s\n' "$good" | sed 's/^release=2$/release=3/')
[ "$("$verify" --installed next-manifest next-signature payload)" = "$next" ]
# Only the signed, verified length is eligible for a size comparison.
fit() {
    expected_rc=$1 expected_fit=$2
    shift 2
    rc=0
    result=$(nasfloe-update-status --candidate "$@" 2>/dev/null) || rc=$?
    [ "$rc" = "$expected_rc" ]
    printf '%s\n' "$result" | grep -qx "candidate_fit=$expected_fit"
    printf '%s\n' "$result" | grep -qx 'update_apply=unavailable'
}
fit 0 within_observed_capacity next-manifest next-signature payload
fit 1 unverified next-manifest next-signature changed-payload
big=$(mktemp /run/nasfloe-oversize.XXXXXX)
dd if=/dev/null of="$big" bs=1 seek=83886081 count=0 2>/dev/null
fit 1 too_large oversize oversize.sig "$big"
rm "$big"
echo NASFLOE_NATIVE_CANDIDATE_FIT_OK
reject 'release must increase' --installed stale stale.sig payload
reject 'payload digest mismatch' --installed next-manifest next-signature changed-payload
# Bind-mount the same policy inode at the same name. Device, owner, mode
# and bytes still match; only the kernel mount ID distinguishes it.
policy=/etc/nasfloe-update-policy
policy_view=$(nasfloe-update-status)
printf '%s\n' "$policy_view" | grep -qx 'candidate_policy=running_image'
printf '%s\n' "$policy_view" | grep -qx "running_release=$expected"
printf '%s\n' "$policy_view" | grep -qx 'device_release_floor=unavailable'
mount --bind "$policy" "$policy"
reject 'installed policy absent or not part of the root mount' --installed next-manifest next-signature payload
reject 'installed policy absent or not part of the root mount' --installed-policy-status
policy_view=$(nasfloe-update-status)
printf '%s\n' "$policy_view" | grep -qx 'candidate_policy=rejected'
! printf '%s\n' "$policy_view" | grep -q '^running_release='
printf '%s\n' "$policy_view" | grep -qx 'update_apply=unavailable'
umount "$policy"
[ "$("$verify" --installed next-manifest next-signature payload)" = "$next" ]
reject 'invalid signature' other-key 1 manifest signature payload
reject 'invalid signature' key 1 changed-manifest signature payload
reject 'payload digest mismatch' key 1 manifest signature changed-payload
reject 'payload size mismatch' key 1 manifest signature short-payload
reject 'release must increase' key 2 manifest signature payload
reject 'malformed manifest or wrong board' key 1 wrong-board wrong-board.sig payload
reject 'invalid decimal' key 1 padded padded.sig payload
reject 'invalid digest field' key 1 nul-digest nul-digest.sig payload
reject 'expected regular file' key 1 manifest signature /dev/null
ln -s /opt/nasfloe-verify-test/payload /run/nasfloe-verify-symlink
mkfifo /run/nasfloe-verify-fifo
reject 'expected regular file' key 1 manifest signature /run/nasfloe-verify-symlink
reject 'expected regular file' key 1 manifest signature /run/nasfloe-verify-fifo
rm /run/nasfloe-verify-symlink /run/nasfloe-verify-fifo
# Test-only floor probe: take only the exact committed fixture record,
# not its synced temporary predecessor. The guest observer has already
# checked that this is the verified read-only sibling state mount.
record=/run/nasfloe-state/boot-good.env
floor=1
if [ -e "$record" ] || [ -L "$record" ]; then
    [ -f "$record" ] && [ ! -L "$record" ]
    if cmp -s committed-env "$record"; then
        floor=2
    else
        # Only the exact known old attempt may be ignored in this lab.
        cmp -s previous-env "$record"
    fi
fi
# The verifier's explicit-key mode is fed the effective counter by this
# lab probe. No production verifier reads the fixture state record.
effective=$expected
[ "$floor" -le "$effective" ] || effective=$floor
if [ "$effective" = 2 ]; then
    reject 'release must increase' key "$effective" manifest signature payload
else
    [ "$("$verify" key "$effective" manifest signature payload)" = "$good" ]
fi
[ "$("$verify" key "$effective" next-manifest next-signature payload)" = "$next" ]
printf 'NASFLOE_NATIVE_TEST_FLOOR=%s effective=%s\n' "$floor" "$effective"
printf 'NASFLOE_NATIVE_POLICY_COUNTER=%s\n' "$expected"
echo NASFLOE_NATIVE_CANDIDATE_VERIFY_OK
