#!/bin/sh
# Development fixture, not an installer or an updater. Output is a local image.
set -eu
[ "$#" -eq 1 ] || { echo "Usage: $0 BUILT_NATIVE_SMB_OUTPUT_DIR" >&2; exit 2; }
build=$(CDPATH= cd -- "$1" && pwd -P)
images="$build/images"
export PATH="$build/host/bin:$build/host/sbin:$PATH"
dest="$images/nasfloe-native-smb-x86_64-uefi-ab.img"
[ ! -L "$dest" ] && { [ ! -e "$dest" ] || [ -f "$dest" ]; } ||
    { echo "Refusing non-regular output: $dest" >&2; exit 1; }
# Use the modules compiled by the same pinned Buildroot GRUB package.
set -- "$build"/build/grub2-*/build-x86_64-efi/grub-core
[ "$#" -eq 1 ] && [ -f "$1/ext2.mod" ] && [ -f "$1/regexp.mod" ] ||
    { echo 'Expected exactly one built GRUB x86_64-efi module directory' >&2; exit 1; }
modules=$1
tmp=$(mktemp -d "$images/.nasfloe-smb-ab.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
mkdir -p "$tmp/input/EFI/BOOT" "$tmp/output" "$tmp/root"
uuid() { cat /proc/sys/kernel/random/uuid; }
for slot in A B; do
    fs="$tmp/input/system-$slot.ext4"
    install -m 0644 "$images/rootfs.ext4" "$fs"
    test "$(wc -c < "$fs")" -eq 83886080
    tune2fs -U "$(uuid)" -L "NASFLOE-SYS-$slot" "$fs" >/dev/null
    printf '%s\n' "$slot" > "$tmp/slot-id"
    debugfs -w -R "mkdir /boot" "$fs" >&2
    debugfs -w -R "write $images/bzImage /boot/bzImage" "$fs" >&2
    debugfs -w -R "write $tmp/slot-id /etc/nasfloe-image-slot" "$fs" >&2
    # debugfs may return success on a failed operation. Read back the bytes.
    debugfs -R "dump /boot/bzImage $tmp/kernel-$slot" "$fs" >&2
    cmp "$images/bzImage" "$tmp/kernel-$slot"
    test "$(debugfs -R 'cat /etc/nasfloe-image-slot' "$fs")" = "$slot"
    e2fsck -fn "$fs" >/dev/null
done
state="$tmp/input/state.ext4"
truncate -s 16M "$state"
statefs=$(uuid)
mkfs.ext4 -q -F -U "$statefs" -L NASFLOE_STATE "$state"
disk=$(uuid) esp=$(uuid) a=$(uuid) state=$(uuid) b=$(uuid)
grub-mkimage -d "$modules" -O x86_64-efi -o "$tmp/input/EFI/BOOT/BOOTX64.EFI" \
    -p /EFI/BOOT boot linux fat part_gpt normal serial regexp ext2 echo
cat > "$tmp/input/EFI/BOOT/grub.cfg" <<CONFIG
serial --unit=0 --speed=115200
terminal_input serial
terminal_output serial
set default=0
set timeout=0
menuentry "Nasfloe A/B native ext4 fixture (automatic loader fallback)" {
    if regexp --set=1:bootdisk '^([^,]+),gpt1\$' "\$root"; then
        if linux (\$bootdisk,gpt2)/boot/bzImage console=ttyS0,115200n8 nasfloe_boot=native-disk nasfloe_slot=A root=PARTUUID=$a rootfstype=ext4 rootflags=noload ro rootwait nasfloe_state=$statefs; then
            boot
        fi
        if linux (\$bootdisk,gpt4)/boot/bzImage console=ttyS0,115200n8 nasfloe_boot=native-disk nasfloe_slot=B root=PARTUUID=$b rootfstype=ext4 rootflags=noload ro rootwait nasfloe_state=$statefs; then
            boot
        fi
    fi
    echo "Nasfloe native A/B: no bootable kernel on the boot disk"
}
CONFIG
grub-script-check "$tmp/input/EFI/BOOT/grub.cfg"
cat > "$tmp/genimage.cfg" <<CONFIG
image nasfloe-ab-esp.vfat {
    vfat {
        label = "NASFLOE"
        extraargs = "-F 32"
        file EFI { image = "EFI" }
    }
    size = 64M
}
image ${dest##*/} {
    hdimage {
        partition-table-type = "gpt"
        disk-uuid = "$disk"
    }
    partition esp {
        image = "nasfloe-ab-esp.vfat"
        partition-type-uuid = U
        partition-uuid = "$esp"
        offset = 1M
    }
    partition system-a {
        image = "system-A.ext4"
        partition-type-uuid = L
        partition-uuid = "$a"
    }
    partition state {
        image = "state.ext4"
        partition-type-uuid = L
        partition-uuid = "$state"
    }
    partition system-b {
        image = "system-B.ext4"
        partition-type-uuid = L
        partition-uuid = "$b"
    }
}
CONFIG
genimage --config "$tmp/genimage.cfg" --rootpath "$tmp/root" \
    --tmppath "$tmp/stage" --inputpath "$tmp/input" --outputpath "$tmp/output"
mv -T -- "$tmp/output/${dest##*/}" "$dest"
printf '%s\n' "$dest"
