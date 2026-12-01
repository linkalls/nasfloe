#!/bin/sh
# Injected only into the disposable VM.
[ "${1:-}" = start ] || exit 0
set -eu
exec >/dev/console 2>&1
mkdir /nasfloe-state /tmp/update
mount -t ext4 -o ro,noload /dev/sda4 /nasfloe-state
dd if=/dev/zero of=/tmp/update/slot.img bs=1048576 count=16 2>/dev/null
checksum() {
    sum=$(sha256sum /dev/sda) || return 1
    echo "${sum%% *}"
}
before=$(checksum)
for test in valid wrong-key wrong-target incomplete digest; do
    cp "/case-$test.manifest" /tmp/update/manifest
    cp "/case-$test.signature" /tmp/update/signature
    case "$test" in
        incomplete) : > /tmp/update/slot.img ;;
        digest) dd if=/dev/zero of=/tmp/update/slot.img bs=1048576 count=16 2>/dev/null ;;
    esac
    rc=0
    report=$(sh /guest_update_preflight.sh /tmp/update 2>&1) || rc=$?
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
