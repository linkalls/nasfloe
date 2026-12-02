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
reject 'release must increase' --installed stale stale.sig payload
reject 'payload digest mismatch' --installed next-manifest next-signature changed-payload
# Bind-mount the same policy inode at the same name. Device, owner, mode
# and bytes still match; only the kernel mount ID distinguishes it.
policy=/etc/nasfloe-update-policy
mount --bind "$policy" "$policy"
reject 'installed policy absent or not part of the root mount' --installed next-manifest next-signature payload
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
printf 'NASFLOE_NATIVE_POLICY_COUNTER=%s\n' "$expected"
echo NASFLOE_NATIVE_CANDIDATE_VERIFY_OK
