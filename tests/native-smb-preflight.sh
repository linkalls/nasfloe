#!/bin/sh
# PID 1 only in a no-NIC fixture VM with two disposable disks.
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
trap 'echo NATIVE_SMB_PREFLIGHT_FAILED; poweroff -f' EXIT
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
if [ -f /virtio_blk.ko ]; then insmod /virtio_blk.ko; fi
for pair in vda:nasfloe-smb-data vdb:nasfloe-state-test; do
    [ "$(cat "/sys/class/block/${pair%:*}/serial")" = "${pair#*:}" ]
done
mkdir /data /nasfloe-state /other
denied() {
    name=$1
    reason=$2
    shift 2
    if output=$(native-smb preflight "$@" 2>&1); then
        echo "unexpected acceptance $name"
        exit 1
    fi
    if [ "$output" != "native-smb preflight: $reason" ]; then
        printf 'wrong rejection for %s: %s\n' "$name" "$output"
        exit 1
    fi
    echo "DENIED $name"
}
check() { native-smb preflight /data; }
safe=nosuid,nodev,noexec
denied absent 'missing mount or device alias' /data
denied traversal 'expected the exact mountpoint /data' /data/../data
mount -t tmpfs -o "$safe" tmpfs /data
denied filesystem 'wrong or obscured ext4 mount' /data
umount /data
mount -t ext4 -o "$safe" /dev/vda /data
chmod 0755 /data
mkdir -m 0700 /data/private
mkdir -m 0755 /data/share
chown 1200:1200 /data/share
check
chmod 0777 /data/share
denied permissions 'unexpected directory attributes' /data
chmod 0755 /data/share
chown 0:0 /data/share
denied owner 'unexpected directory attributes' /data
chown 1200:1200 /data/share
mv /data/share /data/real-share
mv /data/unexpected-xattr /data/share
chown 1200:1200 /data/share
chmod 0755 /data/share
denied xattr 'extended attributes or ACLs present or unreadable' /data
mv /data/share /data/unexpected-xattr
mv /data/real-share /data/share
mv /data/private /data/real-private
ln -s /other /data/private
denied child-symlink 'missing, symlinked or unexpected directory' /data
rm /data/private
mv /data/real-private /data/private
mount -o bind /data /nasfloe-state
denied protected-alias 'missing mount or device alias' /data
umount /nasfloe-state
mount -t tmpfs tmpfs /data/share
denied nested 'nested data mount' /data
umount /data/share
mount -t tmpfs tmpfs /data
denied overmount 'wrong or obscured ext4 mount' /data
umount /data
umount /data
mount -t ext4 -o ro,noload,nosuid,nodev /dev/vda /data
denied flags 'unsafe mount flags' /data
umount /data
mount -t ext4 -o ro,noload,"$safe" /dev/vdb /data
denied state-label 'unexpected volume label' /data
umount /data
mount -t ext4 -o ro,noload,"$safe" /dev/vda /other
rmdir /data
ln -s /other /data
denied root-symlink 'missing or symlinked /data' /data
rm /data
mkdir /data
mount -o bind /other/share /data
denied subtree 'wrong or obscured ext4 mount' /data
umount /data
umount /other
mount -t ext4 -o ro,noload,"$safe" /dev/vda /data
check
umount /data
echo NATIVE_SMB_PREFLIGHT_OK
trap - EXIT
poweroff -f
