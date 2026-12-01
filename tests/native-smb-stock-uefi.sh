#!/bin/sh
# Verify the unmodified UEFI image, then a throwaway copy with a late observer.
set -eu
[ "$#" -eq 3 ] || { echo "Usage: $0 BUILD_OUTPUT OVMF_CODE OVMF_VARS" >&2; exit 2; }
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
build=$(CDPATH= cd -- "$1" && pwd -P)
code=$2 vars=$3
export PATH="$build/host/bin:$build/host/sbin:$PATH"
test -f "$build/images/nasfloe-native-smb-x86_64-uefi.img"
python3 "$root/tests/native-smb-stock-uefi.py" \
    "$build/images/nasfloe-native-smb-x86_64-uefi.img" --ovmf-code "$code" --ovmf-vars "$vars"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
mkdir "$tmp/images"
ln -s "$build/host" "$tmp/host"
ln -s "$build/images/efi-part" "$build/images/bzImage" "$tmp/images/"
cp "$build/images/rootfs.ext4" "$tmp/images/rootfs.ext4"
# Validate the write via stat; debugfs can exit zero even when a command fails.
debugfs -w -R "write $root/tests/native-smb-stock-observer.sh /etc/init.d/S99stockobserver" "$tmp/images/rootfs.ext4"
debugfs -w -R 'set_inode_field /etc/init.d/S99stockobserver mode 0100755' "$tmp/images/rootfs.ext4"
debugfs -R 'stat /etc/init.d/S99stockobserver' "$tmp/images/rootfs.ext4" | grep -q 'Mode:  0755'
image=$("$root/scripts/build-native-smb-uefi.sh" "$tmp")
python3 "$root/tests/native-smb-stock-uefi.py" "$image" --ovmf-code "$code" --ovmf-vars "$vars" --bus virtio --observer
