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
if su -s /bin/sh nobody -c 'nasfloectl serve-local >/tmp/unpriv-start 2>&1'; then exit 1; fi
grep 'local service requires root' /tmp/unpriv-start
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
# Guest fixture only: confirm the peer check holds independently of mode bits.
chmod 755 /run/nasfloe-local
chmod 666 /run/nasfloe-local/observe.sock
if su -s /bin/sh nobody -c 'nasfloectl disks --json --local >/tmp/unpriv-report 2>/tmp/unpriv-error'; then exit 1; fi
[ ! -s /tmp/unpriv-report ]
test -s /tmp/unpriv-error
if grep -q 'Permission denied' /tmp/unpriv-error; then exit 1; fi
chmod 600 /run/nasfloe-local/observe.sock
chmod 700 /run/nasfloe-local
if nasfloectl disks wipe --local >/dev/null 2>&1; then exit 1; fi
nasfloectl raid --json --local >/dev/null
# Only the separately provisioned, unsigned-to-start virtual fixture can
# be touched. Stock init never runs the commands below.
test "$(wc -l </proc/swaps)" -eq 1
swapdisk=
for sys in /sys/class/block/vd*; do
  [ -r "$sys/serial" ] || continue
  [ "$(tr -d '[:space:]' < "$sys/serial")" = nasfloe-swap-fixture ] || continue
  [ -z "$swapdisk" ]
  swapdisk="/dev/${sys##*/}"
  [ -b "$swapdisk" ]
  [ "$(cat "$sys/size")" = 16384 ]
  [ "$(cat "$sys/ro")" = 0 ]
  [ -z "$(blkid "$swapdisk" 2>/dev/null || :)" ]
  [ -z "$(ls "$sys/holders")" ]
done
[ -n "$swapdisk" ]
mkswap "$swapdisk"
swapon "$swapdisk"
[ "$(awk -v d="$swapdisk" '$1 == d && $2 == "partition" {print $1}' /proc/swaps)" = "$swapdisk" ]
for state in active inactive; do
  out=$(nasfloectl protection --json)
  [ "$out" = "$(nasfloectl protection --json --local)" ]
  printf 'NASFLOE_PROTECTION_SWAP %s\n' "$out"
  if [ "$state" = active ]; then swapoff "$swapdisk"; fi
done
kill "$server"
echo NASFLOE_LOCAL_OBSERVATION_OK
# The CLI exposes observation only.
if nasfloectl disks wipe >/dev/null 2>&1; then exit 1; fi
sleep 3
awk '/^(MemTotal|MemAvailable|Cached|Slab|SReclaimable|KernelStack|PageTables):/ {print "NASFLOE_BOOT_MEM", $1, $2, $3}' /proc/meminfo
echo NASFLOE_BOOT_OK
