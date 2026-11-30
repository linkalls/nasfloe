#!/bin/sh
# Disposable initramfs test only. Never shipped in the base image.
set -eu
export PATH=/sbin:/bin:/usr/sbin:/usr/bin
exec >/dev/console 2>&1
finish() {
  rc=$?
  trap - EXIT
  [ "$rc" -eq 0 ] || echo "NASFLOE_TEST_FAILED $rc"
  sync
  poweroff -f
}
trap finish EXIT
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mount -t tmpfs tmpfs /run
[ "$(awk '$2 == "/" {print $3; exit}' /proc/mounts)" = rootfs ]
phase=
for arg in $(cat /proc/cmdline); do
  case "$arg" in
    nasfloe_fixture=create) phase=create ;;
    nasfloe_fixture=reboot) phase=reboot ;;
  esac
done
[ -n "$phase" ]
fixture() {
  want="$1"
  for sys in /sys/class/block/vd*; do
    [ -r "$sys/serial" ] || continue
    [ "$(tr -d '[:space:]' < "$sys/serial")" = "$want" ] || continue
    [ "$(cat "$sys/size")" = 131072 ]
    dev="/dev/${sys##*/}"
    [ -b "$dev" ]
    printf '%s\n' "$dev"
    return 0
  done
  return 1
}
b=$(fixture nasfloe-fixture-b)
c=$(fixture nasfloe-fixture-c)
[ "$b" != "$c" ]
wait_clean() {
  attempts=0
  while [ "$(cat /sys/block/md127/md/degraded)" != 0 ] ||
        [ "$(cat /sys/block/md127/md/sync_action)" != idle ]; do
    attempts=$((attempts + 1))
    [ "$attempts" -lt 90 ]
    sleep 1
  done
}
md=/dev/md127
[ ! -e /sys/block/md127 ]
mkdir -p /testmnt
if [ "$phase" = create ]; then
  a=$(fixture nasfloe-fixture-a)
  [ "$a" != "$b" ] && [ "$a" != "$c" ]
  for disk in "$a" "$b" "$c"; do
    # BusyBox blkid can return success with no signature and no output.
    signatures=$(blkid "$disk" 2>/dev/null || :)
    if [ -n "$signatures" ] || mdadm --examine "$disk" >/dev/null 2>&1; then
      echo "fixture unexpectedly contains a signature: $disk"
      exit 1
    fi
    test -z "$(ls "/sys/class/block/${disk##*/}/holders")"
  done
  mdadm --create "$md" --metadata=1.2 --level=1 --raid-devices=2 --run "$a" "$b"
  wait_clean
  mke2fs -q -t ext4 "$md"
  mount -t ext4 "$md" /testmnt
  dd if=/dev/urandom of=/testmnt/payload bs=65536 count=16
  hash=$(sha256sum /testmnt/payload | cut -d' ' -f1)
  sync
  mdadm "$md" --fail "$a"
  mdadm "$md" --remove "$a"
  [ "$(cat /sys/block/md127/md/degraded)" = 1 ]
  [ "$(sha256sum /testmnt/payload | cut -d' ' -f1)" = "$hash" ]
  printf '%s\n' 'degraded-write' > /testmnt/after-failure
  sync
  mdadm "$md" --add "$c"
  wait_clean
  [ "$(cat /sys/block/md127/md/degraded)" = 0 ]
  [ "$(cat /sys/block/md127/md/sync_action)" = idle ]
  [ "$(sha256sum /testmnt/payload | cut -d' ' -f1)" = "$hash" ]
else
  mdadm --assemble --run "$md" "$b" "$c"
  [ "$(cat /sys/block/md127/md/degraded)" = 0 ]
  mount -t ext4 -o ro,noload "$md" /testmnt
  hash=$(sha256sum /testmnt/payload | cut -d' ' -f1)
fi
[ "$(cat /testmnt/after-failure)" = degraded-write ]
umount /testmnt
mdadm --stop "$md"
awk '/^(MemTotal|MemAvailable|Cached|Slab|SReclaimable|KernelStack|PageTables):/ {print "NASFLOE_MEM", $1, $2, $3}' /proc/meminfo
echo "NASFLOE_TEST_OK $phase $hash"
