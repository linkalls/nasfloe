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
    nasfloe_fixture=cut) phase=cut ;;
    nasfloe_fixture=recover) phase=recover ;;
    nasfloe_fixture=solo-b) phase=solo-b ;;
    nasfloe_fixture=solo-c) phase=solo-c ;;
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
wait_clean() {
  attempts=0
  while [ "$(cat /sys/block/md127/md/degraded)" != 0 ] ||
        [ "$(cat /sys/block/md127/md/sync_action)" != idle ]; do
    attempts=$((attempts + 1))
    [ "$attempts" -lt 90 ]
    sleep 1
  done
}
wait_watch() {
  i=0
  while ! grep -qF "\"event\":\"$1\"" /tmp/raid-watch; do
    kill -0 "$watch_pid"
    [ "$i" -lt 200 ]
    sleep 0.05
    i=$((i + 1))
  done
}
md=/dev/md127
[ ! -e /sys/block/md127 ]
mkdir -p /testmnt
if [ "$phase" = solo-b ] || [ "$phase" = solo-c ]; then
  member=$(fixture "nasfloe-fixture-${phase#solo-}")
  # Only one whole disk may be attached and its virtual write lock must be on.
  set -- /sys/block/vd*
  [ "$#" -eq 1 ] && [ "${1##*/}" = "${member##*/}" ]
  [ "$(cat "$1/ro")" = 1 ]
  mdadm --assemble --run --readonly "$md" "$member"
  [ "$(cat /sys/block/md127/ro)" = 1 ]
  [ "$(cat /sys/block/md127/md/degraded)" = 1 ]
  mount -t ext4 -o ro,noload "$md" /testmnt
  hash=$(sha256sum /testmnt/payload | cut -d' ' -f1)
  [ "$(cat /testmnt/after-failure)" = degraded-write ]
  out=$(nasfloectl raid --json)
  printf 'NASFLOE_RAID sole-member %s\n' "$out"
  umount /testmnt
  e2fsck -fn "$md"
  echo NASFLOE_SOLE_MEMBER_FS_CHECK_OK
  mdadm --stop "$md"
  echo "NASFLOE_TEST_OK $phase $hash"
  exit 0
fi
b=$(fixture nasfloe-fixture-b)
c=$(fixture nasfloe-fixture-c)
[ "$b" != "$c" ]
if [ "$phase" = create ] || [ "$phase" = cut ]; then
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
  if [ "$phase" = create ]; then
    nasfloectl raid-watch --json md127 45 >/tmp/raid-watch 2>/tmp/raid-watch-err &
    watch_pid=$!
    wait_watch initial
  fi
  mdadm "$md" --fail "$a"
  mdadm "$md" --remove "$a"
  [ "$(cat /sys/block/md127/md/degraded)" = 1 ]
  out=$(nasfloectl raid --json)
  printf 'NASFLOE_RAID degraded %s\n' "$out"
  [ "$(sha256sum /testmnt/payload | cut -d' ' -f1)" = "$hash" ]
  printf '%s\n' 'degraded-write' > /testmnt/after-failure
  sync
  if [ "$phase" = cut ]; then
    echo 1024 > /sys/block/md127/md/sync_speed_max
  fi
  if [ "$phase" = create ]; then
    wait_watch member_loss
    nasfloectl raid-watch --json md127 1 >/tmp/raid-late-watch
    sed 's/^/NASFLOE_RAID_LATE_WATCH /' /tmp/raid-late-watch
    echo 4096 > /sys/block/md127/md/sync_speed_max
  fi
  mdadm "$md" --add "$c"
  if [ "$phase" = cut ]; then
    i=0
    while [ "$i" -lt 10 ]; do
      progress=$(cat /sys/block/md127/md/sync_completed)
      set -- $progress
      if [ "$#" -eq 3 ] && [ "$2" = / ] && [ "$1" -gt 0 ] && [ "$1" -lt "$3" ] &&
          [ "$(cat /sys/block/md127/md/sync_action)" = recover ]; then
        out=$(nasfloectl raid --json)
        printf 'NASFLOE_RAID rebuilding %s\n' "$out"
        printf 'NASFLOE_POWER_CUT %s %s %s\n' "$hash" "$1" "$3"
        # Only the host terminates the VM. No guest shutdown or sync here.
        sleep 90
        exit 1
      fi
      sleep 1
      i=$((i + 1))
    done
    exit 1
  fi
  wait_clean
  if [ "$phase" = create ]; then
    wait_watch membership_restored
  fi
  [ "$(cat /sys/block/md127/md/degraded)" = 0 ]
  [ "$(cat /sys/block/md127/md/sync_action)" = idle ]
  [ "$(sha256sum /testmnt/payload | cut -d' ' -f1)" = "$hash" ]
else
  mdadm --assemble --run "$md" "$b" "$c"
  if [ "$phase" = recover ]; then
    # Permit the journal to replay and let the same members finish recovery.
    # No force, replacement, zeroing, or filesystem repair is used.
    wait_clean
  fi
  [ "$(cat /sys/block/md127/md/degraded)" = 0 ]
  if [ "$phase" = recover ]; then
    mount -t ext4 -o ro "$md" /testmnt
  else
    mount -t ext4 -o ro,noload "$md" /testmnt
  fi
  hash=$(sha256sum /testmnt/payload | cut -d' ' -f1)
fi
[ "$(cat /testmnt/after-failure)" = degraded-write ]
out=$(nasfloectl raid --json)
printf 'NASFLOE_RAID restored %s\n' "$out"
out=$(nasfloectl protection --json)
printf 'NASFLOE_MOUNTED_MD %s %s %s %s\n' "${b##*/}" "${c##*/}" "${md##*/}" "$out"
umount /testmnt
if [ "$phase" = recover ]; then
  e2fsck -fn "$md"
  echo NASFLOE_FS_READONLY_CHECK_OK
fi
mdadm --stop "$md"
if [ "$phase" = create ]; then
  if wait "$watch_pid"; then
    echo 'RAID watch should fail after the array is stopped'
    exit 1
  fi
  sed 's/^/NASFLOE_RAID_WATCH /' /tmp/raid-watch
  cat /tmp/raid-watch-err
fi
awk '/^(MemTotal|MemAvailable|Cached|Slab|SReclaimable|KernelStack|PageTables):/ {print "NASFLOE_MEM", $1, $2, $3}' /proc/meminfo
echo "NASFLOE_TEST_OK $phase $hash"
