#!/bin/sh
# Injected only by the disposable QEMU NVMe test.
set -eu
export PATH=/sbin:/bin:/usr/sbin:/usr/bin
exec >/dev/console 2>&1
trap 'echo NASFLOE_NVME_FAILED; poweroff -f' EXIT

mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
if [ ! -d /sys/class/nvme ] && [ -e /lib/modules/"$(uname -r)"/modules.dep ]; then
    modprobe nvme
fi
tries=0
while [ ! -c /dev/nvme0 ] || [ ! -b /dev/nvme0n1 ]; do
    tries=$((tries + 1))
    [ "$tries" -lt 10 ] || exit 1
    sleep 1
done

expect_failure() {
    expected=$1
    diagnostic=$2
    shift 2
    result=0
    nasfloectl nvme-health --json "$@" >/nvme-test.stdout 2>/nvme-test.stderr || result=$?
    if [ "$result" -ne "$expected" ] || [ -s /nvme-test.stdout ] ||
       ! grep -E "$diagnostic" /nvme-test.stderr; then
        printf 'unexpected refusal for %s: exit %s (expected %s)\n' "$*" "$result" "$expected" >&2
        cat /nvme-test.stderr >&2
        return 1
    fi
}

serial=nasfloe-nvme-fixture
report=$(nasfloectl nvme-health --json nvme0 "$serial")
printf 'NASFLOE_NVME_JSON %s\n' "$report"
printf 'NASFLOE_NVME_DEV %s\n' "$(cat /sys/class/nvme/nvme0/dev)"
expect_failure 1 'serial mismatch' nvme0 different-serial
expect_failure 1 'expected nvmeN' nvme0n1 "$serial"
expect_failure 2 'Usage:' nvme0 "$serial" --local

# Substitute incompatible entries in the guest's devtmpfs only.
mv /dev/nvme0 /dev/nvme0.saved
ln -s /dev/nvme0.saved /dev/nvme0
expect_failure 1 'character node identity|Symbolic link loop' nvme0 "$serial"
rm /dev/nvme0
mv /dev/nvme0n1 /dev/nvme0
expect_failure 1 'character node identity' nvme0 "$serial"
mv /dev/nvme0 /dev/nvme0n1
mknod /dev/nvme0 c 1 3
expect_failure 1 'character node identity' nvme0 "$serial"
rm /dev/nvme0
mv /dev/nvme0.saved /dev/nvme0

trap - EXIT
echo NASFLOE_NVME_OK
poweroff -f
