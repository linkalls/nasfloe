#!/bin/sh
# Always creates an image file in the workspace; does not accept device paths.
set -eu
case "$#:${1-}" in
    0:) profile=serial ;;
    1:--local-console) profile=local-console ;;
    *) echo 'Usage: ./scripts/build-uefi.sh [--local-console]' >&2; exit 2 ;;
esac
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
artifact=nasfloe-x86_64-uefi.img
if [ "$profile" = local-console ]; then
    artifact=nasfloe-x86_64-uefi-local-console.img
    grub=$(find "$top/out/build" -path '*/build-x86_64-efi/grub-core/bli.mod')
    [ "$(printf '%s\n' "$grub" | wc -l)" -eq 1 ] && [ -f "$grub" ] ||
        { echo 'Expected a single built x86-64 GRUB BLI module.' >&2; exit 1; }
    grub-mkimage -d "${grub%/*}" -O x86_64-efi -o "$tmp/input/EFI/BOOT/BOOTX64.EFI" \
        -p /EFI/BOOT boot linux fat part_gpt bli normal serial
    install -m 0644 "$board/grub-local-console.cfg" "$tmp/input/EFI/BOOT/grub.cfg"
    mkdir "$tmp/overlay"
    install -m 0755 "$board/nasfloe-console-init" "$tmp/overlay/nasfloe-console-init"
    TZ=UTC touch -t 197001020000 "$tmp/overlay/nasfloe-console-init"
    (cd "$tmp/overlay" && printf '%s\n' nasfloe-console-init |
        cpio --quiet -o -H newc --owner=0:0 --reproducible) > "$tmp/overlay.cpio"
    gzip -n -c "$tmp/overlay.cpio" >> "$tmp/input/rootfs.cpio.gz"
fi
genimage --config "$board/genimage-uefi.cfg" --rootpath "$tmp/root" \
    --tmppath "$tmp/stage" --inputpath "$tmp/input" --outputpath "$tmp/output"
mv -T -- "$tmp/output/nasfloe-x86_64-uefi.img" "$images/$artifact"
