#!/bin/sh
# Late observer for a throwaway test root. Never ship this in the image.
case "${1-}" in start) ;; *) exit 0 ;; esac
set -eu
trap 'echo NASFLOE_STOCK_FAILED' EXIT
[ "$(readlink /proc/1/exe)" = /bin/busybox ]
awk '$2 == "/" && $3 == "ext4" && $4 ~ /^ro(,|$)/ {ok=1} END {exit !ok}' /proc/mounts
if touch /nasfloe-should-not-write 2>/dev/null; then exit 1; fi
for dir in /tmp /run; do
    awk -v dir="$dir" '$2 == dir && $3 == "tmpfs" && $4 ~ /^rw(,|$)/ {ok=1} END {exit !ok}' /proc/mounts
    touch "$dir/.nasfloe-stock-probe"
    rm "$dir/.nasfloe-stock-probe"
done
awk -F: '$1 == "root" && $2 ~ /^([!*]|\$[!*])/ {ok=1} END {exit !ok}' /etc/shadow
if pidof smbd nmbd winbindd >/dev/null; then exit 1; fi
for kind in tcp tcp6 udp udp6; do
    [ ! -e "/proc/net/$kind" ] || awk '
        NR > 1 && (FILENAME !~ /tcp/ || $4 == "0A") &&
        $2 ~ /:(01BD|0089|008A|008B)$/ {found=1}
        END {exit found}
    ' "/proc/net/$kind"
done
[ -d /sys/firmware/efi ]
grep -Eq '(^| )root=PARTUUID=[0-9a-f-]+( |$)' /proc/cmdline
grep -E '^(MemTotal|MemAvailable):' /proc/meminfo
echo NASFLOE_STOCK_OK
trap - EXIT
