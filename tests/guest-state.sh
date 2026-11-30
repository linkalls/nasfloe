#!/bin/sh
# A disposable VM boot hook, not part of the operating-system image.
[ "${1:-}" = start ] || exit 0
set -eu
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
exec >/dev/console 2>&1
finish() {
    rc=$?
    trap - EXIT
    [ "$rc" -eq 0 ] || echo "NASFLOE_STATE_FAILED $rc"
    poweroff -f
}
trap finish EXIT
slot=
for arg in $(cat /proc/cmdline); do
    case "$arg" in nasfloe_slot=A|nasfloe_slot=B) slot=${arg#*=} ;; esac
done
[ -n "$slot" ]
[ -b /dev/sda4 ]
[ -z "$(ls /sys/class/block/sda4/holders)" ]
meta=$(blkid /dev/sda4)
case "$meta" in
    *'UUID="3ca01a98-c7fb-49fd-8267-7b339e592dd5"'*) ;;
    *) exit 1 ;;
esac
mkdir /nasfloe-state
case "$slot" in
    A)
        mount -t ext4 /dev/sda4 /nasfloe-state
        [ ! -e /nasfloe-state/settings.conf ]
        printf 'schema=1\nname=nasfloe-test\n' > /nasfloe-state/settings.tmp
        sync
        mv /nasfloe-state/settings.tmp /nasfloe-state/settings.conf
        sync
        ;;
    B) mount -t ext4 -o ro,noload /dev/sda4 /nasfloe-state ;;
esac
[ "$(cat /nasfloe-state/settings.conf)" = "$(printf 'schema=1\nname=nasfloe-test\n')" ]
sum=$(sha256sum /nasfloe-state/settings.conf)
umount /nasfloe-state
echo "NASFLOE_STATE_OK $slot ${sum%% *}"
