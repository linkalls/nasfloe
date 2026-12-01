#!/bin/sh
# Injected only into the disposable VM.
[ "${1:-}" = start ] || exit 0
set -eu
exec >/dev/console 2>&1
mkdir /nasfloe-state /test-bundle
mount -t ext4 -o ro,noload /dev/sda4 /nasfloe-state
ln /candidate.img /test-bundle/slot.img
checksum() {
    sum=$(sha256sum /dev/sda) || return 1
    echo "${sum%% *}"
}
before=$(checksum)
for test in valid wrong-key wrong-target incomplete digest; do
    cp "/case-$test.manifest" /test-bundle/manifest
    cp "/case-$test.signature" /test-bundle/signature
    case "$test" in
        incomplete) rm /test-bundle/slot.img; : > /test-bundle/slot.img ;;
        digest) rm /test-bundle/slot.img; ln /candidate.img /test-bundle/slot.img ;;
    esac
    rc=0
    report=$(sh /guest_update_preflight.sh /test-bundle 2>&1) || rc=$?
    case "$test" in
        valid) [ "$rc" = 0 ] && [ "$report" = '{"source":"guest","status":"verified","running":"A","target":"B","mutations_authorized":false}' ] || exit 1 ;;
        *) [ "$rc" = 1 ] || exit 1
           case "$test" in
               wrong-key) reason="invalid signature" ;;
               wrong-target) reason="wrong target or board" ;;
               incomplete) reason="incomplete slot" ;;
               digest) reason="digest or canonical manifest mismatch" ;;
           esac
           case "$report" in *"verification failed: $reason"*) ;; *) exit 1 ;; esac ;;
    esac
    after=$(checksum)
    [ "$before" = "$after" ] || exit 1
    echo "NASFLOE_UPDATE_CHECK $test $after"
done
umount /nasfloe-state
poweroff -f
