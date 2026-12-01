#!/bin/sh
# Only injected into a disposable guest's B initramfs by the test.
[ "${1:-}" = start ] || exit 0
grep -qw nasfloe_trial_release=10 /proc/cmdline || exit 0
set -eu
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
exec >/dev/console 2>&1
finish() {
    rc=$?
    trap - EXIT
    [ "$rc" -eq 0 ] || echo NASFLOE_PROMOTION_FAILED
    poweroff -f
}
trap finish EXIT
grep -qw nasfloe_slot=B /proc/cmdline
# The trial metadata and the version embedded in the staged rootfs must agree.
# This is a fixture readiness check, not authentication of the running system.
if [ "$(cat /etc/nasfloe-fixture-release 2>/dev/null || :)" != 10 ]; then
    echo NASFLOE_PROMOTION_WRONG_RELEASE
    exit 0
fi
[ -b /dev/sda4 ]
[ -z "$(ls /sys/class/block/sda4/holders)" ]
case "$(blkid /dev/sda4)" in
    *'UUID="3ca01a98-c7fb-49fd-8267-7b339e592dd5"'*) ;;
    *) exit 1 ;;
esac
mkdir /nasfloe-state
mount -t ext4 -o ro,noload /dev/sda4 /nasfloe-state
# An exact fixture state value plus a successful real read-only inventory
# is the test's deliberately narrow readiness signal.
if [ ! -f /nasfloe-state/settings.conf ] ||
    [ "$(cat /nasfloe-state/settings.conf)" != "$(printf 'schema=1\nname=nasfloe-test')" ]; then
    umount /nasfloe-state
    echo NASFLOE_PROMOTION_REJECTED
    exit 0
fi
nasfloectl disks --json >/dev/null
if [ -f /nasfloe-state/watchdog-hang-fixture ]; then
    # No ext4 writes or published acknowledgement before the timed reset.
    umount /nasfloe-state
    modprobe i6300esb heartbeat=6
    [ "$(cat /sys/class/watchdog/watchdog0/identity)" = "i6300ESB timer" ]
    [ "$(cat /sys/class/watchdog/watchdog0/timeout)" = 6 ]
    [ -c /dev/watchdog0 ]
    exec 9>/dev/watchdog0
    [ "$(cat /sys/class/watchdog/watchdog0/state)" = active ]
    printf 1 >&9
    echo NASFLOE_PROMOTION_WATCHDOG_ARMED
    # Keep the descriptor open but stop all keepalives. No guest reboot call.
    while :; do sleep 60; done
fi
umount /nasfloe-state
mount -t ext4 /dev/sda4 /nasfloe-state
[ ! -e /nasfloe-state/boot-good.env ]
[ ! -e /nasfloe-state/boot-good.tmp ]
cp /etc/nasfloe-fixture-good.env /nasfloe-state/boot-good.tmp
sync
# Test-only interruption at the durable temporary-file boundary. No
# acknowledgement has been published yet; the host stops this VM here.
if [ -f /nasfloe-state/power-cut-fixture ]; then
    echo NASFLOE_PROMOTION_CUT_BEFORE_RENAME
    while :; do sleep 1; done
fi
mv /nasfloe-state/boot-good.tmp /nasfloe-state/boot-good.env
sync
umount /nasfloe-state
echo NASFLOE_PROMOTION_ACKNOWLEDGED
