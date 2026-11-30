#!/bin/sh
# Development VM only; outputs a file and never accepts a device path.
set -eu
[ "$#" -eq 0 ] || { echo 'Usage: sh scripts/build-ab-fixture.sh' >&2; exit 2; }
top=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
images="$top/out/images"
board="$top/buildroot-external/board/qemu-x86_64"
"$top/scripts/build-image.sh" host-e2fsprogs
export PATH="$top/out/host/bin:$top/out/host/sbin:$PATH"
tmp=$(mktemp -d "$images/.nasfloe-ab.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT HUP INT TERM
mkdir -p "$tmp/input/EFI/BOOT" "$tmp/output" "$tmp/root"
install -m 0644 "$images/efi-part/EFI/BOOT/bootx64.efi" "$tmp/input/EFI/BOOT/BOOTX64.EFI"
install -m 0644 "$board/grub-ab-fixture.cfg" "$tmp/input/EFI/BOOT/grub.cfg"
install -m 0644 "$images/bzImage" "$images/rootfs.cpio.gz" "$tmp/input/"
genimage --config "$board/genimage-ab-fixture.cfg" --rootpath "$tmp/root" \
    --tmppath "$tmp/stage" --inputpath "$tmp/input" --outputpath "$tmp/output"
mv -T -- "$tmp/output/nasfloe-x86_64-ab-fixture.img" "$images/nasfloe-x86_64-ab-fixture.img"
