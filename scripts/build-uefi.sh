#!/bin/sh
# Always creates an image file in the workspace; does not accept device paths.
set -eu
[ "$#" -eq 0 ] || { echo 'Usage: ./scripts/build-uefi.sh' >&2; exit 2; }
top=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
board="$top/buildroot-external/board/qemu-x86_64"
images="$top/out/images"
host="$top/out/host"
export PATH="$host/bin:$host/sbin:$PATH"
tmp=$(mktemp -d "$images/.nasfloe-uefi.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT HUP INT TERM
mkdir -p "$tmp/input/EFI/BOOT" "$tmp/output" "$tmp/root"
install -m 0644 "$images/efi-part/EFI/BOOT/bootx64.efi" "$tmp/input/EFI/BOOT/BOOTX64.EFI"
install -m 0644 "$board/grub-uefi.cfg" "$tmp/input/EFI/BOOT/grub.cfg"
install -m 0644 "$images/bzImage" "$images/rootfs.cpio.gz" "$tmp/input/"
genimage --config "$board/genimage-uefi.cfg" --rootpath "$tmp/root" \
    --tmppath "$tmp/stage" --inputpath "$tmp/input" --outputpath "$tmp/output"
mv -T -- "$tmp/output/nasfloe-x86_64-uefi.img" "$images/nasfloe-x86_64-uefi.img"
