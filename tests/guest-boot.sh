#!/bin/sh
# Run at the end of stock BusyBox's rcS; supplied by the test harness only.
[ "${1:-}" = start ] || exit 0
set -eu
export PATH=/sbin:/bin:/usr/sbin:/usr/bin
exec >/dev/console 2>&1
finish() {
  rc=$?
  trap - EXIT
  [ "$rc" -eq 0 ] || echo "NASFLOE_BOOT_FAILED $rc"
  poweroff -f
}
trap finish EXIT
[ "$(cat /proc/1/comm)" = init ]
[ "$(hostname)" = nasfloe ]
awk -F: '$1 == "root" && $2 ~ /^[!*]/ {found=1} END {exit !found}' /etc/shadow
ip link set eth0 up
udhcpc -i eth0 -n -q -t 3 -T 2
ip -4 addr show dev eth0 | grep 'inet 10.0.2.15/24'
ip -4 route show dev eth0 | grep '^10\.0\.2\.0/24 '
out=$(nasfloectl disks --json)
printf 'NASFLOE_DISKS %s\n' "$out"
out=$(nasfloectl protection --json)
printf 'NASFLOE_PROTECTION %s\n' "$out"
out=$(nasfloectl raid --json)
printf 'NASFLOE_RAID_EMPTY %s\n' "$out"
# The CLI exposes observation only.
if nasfloectl disks wipe >/dev/null 2>&1; then exit 1; fi
sleep 3
awk '/^(MemTotal|MemAvailable|Cached|Slab|SReclaimable|KernelStack|PageTables):/ {print "NASFLOE_BOOT_MEM", $1, $2, $3}' /proc/meminfo
echo NASFLOE_BOOT_OK
