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
# Root uses the same live reports through the optional local socket.
[ ! -e /run/nasfloe-local ]
nasfloectl serve-local &
server=$!
for _ in 1 2 3; do
  [ -S /run/nasfloe-local/observe.sock ] && break
  sleep 1
done
ls -ld /run/nasfloe-local | grep '^drwx------ '
ls -ld /run/nasfloe-local/observe.sock | grep '^srw------- '
for report in disks protection raid; do
  [ "$(nasfloectl "$report" --json)" = "$(nasfloectl "$report" --json --local)" ]
done
if nasfloectl serve-local >/dev/null 2>&1; then exit 1; fi
[ "$(su -s /bin/sh nobody -c 'id -u')" = 65534 ]
if su -s /bin/sh nobody -c 'nasfloectl disks --json --local >/tmp/unpriv-report 2>/tmp/unpriv-error'; then exit 1; fi
[ ! -s /tmp/unpriv-report ]
grep 'Permission denied' /tmp/unpriv-error
if nasfloectl disks wipe --local >/dev/null 2>&1; then exit 1; fi
nasfloectl raid --json --local >/dev/null
kill "$server"
echo NASFLOE_LOCAL_OBSERVATION_OK
# The CLI exposes observation only.
if nasfloectl disks wipe >/dev/null 2>&1; then exit 1; fi
sleep 3
awk '/^(MemTotal|MemAvailable|Cached|Slab|SReclaimable|KernelStack|PageTables):/ {print "NASFLOE_BOOT_MEM", $1, $2, $3}' /proc/meminfo
echo NASFLOE_BOOT_OK
