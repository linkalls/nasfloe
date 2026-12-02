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
echo NASFLOE_NATIVE_CANDIDATE_VERIFY_OK
