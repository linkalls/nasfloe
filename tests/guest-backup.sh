#!/bin/sh
# Runs only in the disposable guest harness. Do not run on a real storage host.
set -eu
export PATH=/sbin:/bin:/usr/sbin:/usr/bin
exec >/dev/console 2>&1
finish() {
    rc=$?
    trap - EXIT
    [ "$rc" -eq 0 ] || echo "NASFLOE_BACKUP_FAILED $rc"
    sync
    poweroff -f
}
trap finish EXIT
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
[ "$(awk '$2 == "/" {print $3; exit}' /proc/mounts)" = rootfs ]
mode=
for arg in $(cat /proc/cmdline); do
    case "$arg" in
        nasfloe_backup_fixture=create) mode=create ;;
        nasfloe_backup_fixture=restore) mode=restore ;;
    esac
done
[ -n "$mode" ]

disk() {
    target="nfbackup-$1"
    for p in /sys/class/block/vd*; do
        [ -r "$p/serial" ] || continue
        [ "$(tr -d '[:space:]' < "$p/serial")" = "$target" ] || continue
        [ "$(cat "$p/size")" = 131072 ]
        [ "$(cat "$p/ro")" = "$2" ]
        [ -b "/dev/${p##*/}" ]
        test -z "$(ls "$p/holders")"
        printf '/dev/%s\n' "${p##*/}"
        return 0
    done
    return 1
}
fresh_ext4() {
    [ -z "$(blkid "$1" 2>/dev/null || :)" ]
    ! mdadm --examine "$1" >/dev/null 2>&1
    mke2fs -q -t ext4 "$1"
}
# Disposable users only. The fixture verifies access as those UIDs, not as
# root, so a matching listing cannot mask a permissions regression.
printf '%s\n' 'nfreader:x:1201:1302::/:/bin/sh' \
    'nfgroup:x:1202:1301::/:/bin/sh' 'nfstranger:x:1203:1303::/:/bin/sh' >> /etc/passwd
printf '%s\n' 'nfreaders:x:1301:' 'nfnamed:x:1302:' 'nfother:x:1303:' >> /etc/group
check_metadata() (
    cd "$1"
    # Check actual access for a named user, a named group, and an unrelated
    # user. su must have dropped credentials for each successful check.
    su -s /bin/sh -c 'test "$(id -u)" = 1201 && test -r share/payload &&
        test ! -w share/payload && test ! -w share' nfreader
    su -s /bin/sh -c 'test "$(id -u):$(id -g)" = 1202:1301 &&
        test -r share/payload && test ! -w share/payload && test -w share' nfgroup
    su -s /bin/sh -c 'test "$(id -u)" = 1203 && test ! -x share &&
        test ! -r share/payload' nfstranger
    # Record the actual bytes with a digest so the second boot must see the
    # same access ACLs, default ACL and binary user extended attribute.
    getfacl -n share share/payload share/index > /nasfloe-test/metadata
    grep -qx 'default:user:1201:r-x' /nasfloe-test/metadata
    grep -qx 'default:group:1301:rwx' /nasfloe-test/metadata
    getfattr --only-values -n user.nasfloe_test share/payload > /nasfloe-test/xattr
    printf '\000\001\377' > /nasfloe-test/expected-xattr
    cmp /nasfloe-test/expected-xattr /nasfloe-test/xattr
    cat /nasfloe-test/metadata /nasfloe-test/xattr > /nasfloe-test/metadata.bin
    sha256sum /nasfloe-test/metadata.bin | cut -d' ' -f1
)
mkdir -p /source /backup /restore
if [ "$mode" = create ]; then
    a=$(disk source-a 0)
    b=$(disk source-b 0)
    dst=$(disk backup 0)
    [ "$a" != "$b" ] && [ "$a" != "$dst" ] && [ "$b" != "$dst" ]
    [ ! -e /sys/block/md127 ]
    for member in "$a" "$b"; do
        [ -z "$(blkid "$member" 2>/dev/null || :)" ]
        ! mdadm --examine "$member" >/dev/null 2>&1
    done
    mdadm --create /dev/md127 --metadata=1.2 --level=1 --raid-devices=2 --run "$a" "$b"
    n=0
    while [ "$(cat /sys/block/md127/md/degraded)" != 0 ] ||
          [ "$(cat /sys/block/md127/md/sync_action)" != idle ]; do
        n=$((n + 1))
        [ "$n" -lt 90 ]
        sleep 1
    done
    mke2fs -q -t ext4 /dev/md127
    mount -t ext4 /dev/md127 /source
    mkdir -m 750 /source/share
    setfacl -m u:1201:r-x,g:1301:rwx,d:u:1201:r-x,d:g:1301:rwx /source/share
    dd if=/dev/urandom of=/source/share/payload bs=65536 count=16
    printf '%s\n' 'nested-file' > /source/share/index
    chown 1200:1300 /source/share /source/share/payload
    chmod 640 /source/share/payload
    setfattr -n user.nasfloe_test -v 0x0001ff /source/share/payload
    metadata_digest=$(check_metadata /source)
    sync
    mount -o remount,ro /source
    fresh_ext4 "$dst"
    mount -t ext4 "$dst" /backup
    (
        cd /backup
        bsdtar --format pax --acls --xattrs -cf archive.tar -C /source share
        sha256sum archive.tar > archive.sha256
        cp archive.tar suspect.tar
        printf '\001' >> suspect.tar
    )
    digest=$(sha256sum /source/share/payload | cut -d' ' -f1)
    sync
    umount /backup
    umount /source
    mdadm --stop /dev/md127
else
    # Neither original RAID member may be attached. No root or networking mounts
    # are involved. The archive disk is hardware-read-only to the guest.
    for serial in /sys/class/block/vd*/serial; do
        [ -r "$serial" ] || continue
        case "$(tr -d '[:space:]' < "$serial")" in
            nfbackup-source-a|nfbackup-source-b) exit 1 ;;
        esac
    done
    [ ! -e /sys/block/md127 ]
    src=$(disk backup 1)
    dst=$(disk restore 0)
    [ "$src" != "$dst" ]
    fresh_ext4 "$dst"
    mount -t ext4 -o ro,noload "$src" /backup
    mount -t ext4 "$dst" /restore
    verified_extract() {
        # Verification precedes all extraction. The archive disk is read-only
        # from QEMU through the filesystem, so the checked bytes cannot change.
        sum=$(sha256sum "$1") || return 1
        [ "${sum%% *}" = "$2" ] || return 1
        bsdtar --numeric-owner --acls --xattrs -xpf "$1" -C /restore
    }
    read -r wanted name < /backup/archive.sha256
    [ "$name" = archive.tar ]
    [ "${#wanted}" -eq 64 ]
    if verified_extract /backup/suspect.tar "$wanted"; then
        echo "corrupt archive was accepted"
        exit 1
    fi
    [ "$(ls -A /restore)" = lost+found ]
    echo NASFLOE_CORRUPT_BACKUP_REJECTED
    verified_extract /backup/archive.tar "$wanted"
    [ "$(cat /restore/share/index)" = nested-file ]
    [ "$(ls -ldn /restore/share | awk '{print $1, $3, $4}')" = "drwxrwx--- 1200 1300" ]
    [ "$(ls -ln /restore/share/payload | awk '{print $1, $3, $4}')" = "-rw-r----- 1200 1300" ]
    digest=$(sha256sum /restore/share/payload | cut -d' ' -f1)
    metadata_digest=$(check_metadata /restore)
    sync
    umount /restore
    umount /backup
    e2fsck -fn "$dst"
fi
echo "NASFLOE_BACKUP_OK $mode $digest $metadata_digest"
