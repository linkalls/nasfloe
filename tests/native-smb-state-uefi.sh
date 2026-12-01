#!/bin/sh
set -eu
[ "$#" -eq 3 ] || { echo "Usage: $0 BUILD_OUTPUT OVMF_CODE OVMF_VARS" >&2; exit 2; }
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
build=$(CDPATH= cd -- "$1" && pwd -P)
export PATH="$build/host/bin:$build/host/sbin:$PATH"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
mkdir "$tmp/images"
ln -s "$build/host" "$tmp/host"
ln -s "$build/images/efi-part" "$build/images/bzImage" "$tmp/images/"
cp "$build/images/rootfs.ext4" "$tmp/images/rootfs.ext4"
for f in stock state; do
    case "$f" in stock) num=98 ;; state) num=99 ;; esac
    path="/etc/init.d/S${num}observer"
    debugfs -w -R "write $root/tests/native-smb-$f-observer.sh $path" "$tmp/images/rootfs.ext4"
    debugfs -w -R "set_inode_field $path mode 0100755" "$tmp/images/rootfs.ext4"
    debugfs -R "stat $path" "$tmp/images/rootfs.ext4" | grep -q 'Mode:  0755'
done
image=$("$root/scripts/build-native-smb-uefi.sh" "$tmp" --with-state)
boot="$root/tests/native-smb-stock-uefi.py"
python3 "$boot" "$image" --ovmf-code "$2" --ovmf-vars "$3" --bus virtio --observer --state-check mounted
cp "$image" "$tmp/wrong-uuid.img"
offset=$(PYTHONPATH="$root/tests" python3 -c 'import sys; from pathlib import Path; from fixture_gpt import inspect_native_state; _, pts = inspect_native_state(Path(sys.argv[1])); print(pts[0][0])' "$image")
MTOOLS_SKIP_CHECK=1 mcopy -i "$tmp/wrong-uuid.img@@$offset" ::EFI/BOOT/grub.cfg "$tmp/grub.cfg"
sed -E -i 's/nasfloe_state=[0-9a-f-]+/nasfloe_state=99999999-9999-9999-9999-999999999999/g' "$tmp/grub.cfg"
MTOOLS_SKIP_CHECK=1 mcopy -o -i "$tmp/wrong-uuid.img@@$offset" "$tmp/grub.cfg" ::EFI/BOOT/grub.cfg
python3 "$boot" "$tmp/wrong-uuid.img" --ovmf-code "$2" --ovmf-vars "$3" --observer --state-check mismatch
cp "$image" "$tmp/duplicate.img"
MTOOLS_SKIP_CHECK=1 mcopy -i "$tmp/duplicate.img@@$offset" ::EFI/BOOT/grub.cfg "$tmp/duplicate.cfg"
sed -E -i 's/(nasfloe_state=[0-9a-f-]+)/\1 \1/g' "$tmp/duplicate.cfg"
MTOOLS_SKIP_CHECK=1 mcopy -o -i "$tmp/duplicate.img@@$offset" "$tmp/duplicate.cfg" ::EFI/BOOT/grub.cfg
python3 "$boot" "$tmp/duplicate.img" --ovmf-code "$2" --ovmf-vars "$3" --observer --state-check duplicate
plain=$("$root/scripts/build-native-smb-uefi.sh" "$tmp")
MTOOLS_SKIP_CHECK=1 mcopy -i "$plain@@$offset" ::EFI/BOOT/grub.cfg "$tmp/missing.cfg"
MTOOLS_SKIP_CHECK=1 mcopy -i "$image@@$offset" ::EFI/BOOT/grub.cfg "$tmp/real.cfg"
uuid=$(sed -nE 's/.*nasfloe_state=([0-9a-f-]+).*/\1/p' "$tmp/real.cfg")
[ -n "$uuid" ]
sed -i "s/rootwait/rootwait nasfloe_state=$uuid/g" "$tmp/missing.cfg"
MTOOLS_SKIP_CHECK=1 mcopy -o -i "$plain@@$offset" "$tmp/missing.cfg" ::EFI/BOOT/grub.cfg
python3 "$boot" "$plain" --ovmf-code "$2" --ovmf-vars "$3" --observer --state-check missing --state-decoy "$image"
