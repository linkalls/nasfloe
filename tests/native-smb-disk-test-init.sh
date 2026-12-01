#!/bin/sh
# Test-only PID 1 for a disk-backed guest. Never part of a release image.
set -eu
umask 077
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
fail() {
    echo 'NASFSMB_PERSIST_FAILED disk boot fixture'
    poweroff -f
    exit 1
}
trap fail EXIT
mount -t proc proc /proc
mount -t sysfs sysfs /sys
awk '$2 == "/" && $3 == "ext4" && $4 ~ /^ro(,|$)/ {found=1} END {exit !found}' /proc/mounts
mount -t tmpfs -o mode=0755,nosuid,nodev tmpfs /run
mount -t tmpfs -o mode=1777,nosuid,nodev tmpfs /tmp
mkdir /run/fixture-etc
cp -a /etc/. /run/fixture-etc/
mount --bind /run/fixture-etc /etc
exec /etc/init.d/S99nasfsmb-persistence
