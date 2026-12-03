#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Injected only into the signed B payload of the disposable retry fixture.
case "${1-}" in start) ;; *) exit 0 ;; esac
grep -qw nasfloe_retry_watchdog=1 /proc/cmdline || exit 0
set -eu
exec >/dev/console 2>&1
trap 'echo NASFLOE_NATIVE_AB_FAILED retry-watchdog' EXIT
[ "$(cat /etc/nasfloe-image-slot)" = B ]
[ "$(cat /etc/nasfloe-native-test-release)" = nasfloe-native-signed-guest-2 ]
[ "$(cat /run/nasfloe-state/fixture-settings)" = volume_label=keep-me ]
modprobe i6300esb heartbeat=6
[ "$(cat /sys/class/watchdog/watchdog0/identity)" = "i6300ESB timer" ]
[ "$(cat /sys/class/watchdog/watchdog0/timeout)" = 6 ]
[ -c /dev/watchdog0 ]
exec 9>/dev/watchdog0
[ "$(cat /sys/class/watchdog/watchdog0/state)" = active ]
printf 1 >&9
echo NASFLOE_NATIVE_GUEST_ACK_WATCHDOG_ARMED
while :; do sleep 1; done
