#!/bin/sh
# Construct a development image file; never install it onto a device.
set -eu
[ "$#" -ge 1 ] && [ "$#" -le 2 ] || {
    echo "Usage: $0 BUILT_NATIVE_SMB_OUTPUT_DIR [--with-state]" >&2; exit 2;
}
mode=${2-}
case "$mode" in ''|--with-state) ;; *) exit 2 ;; esac
build=$(CDPATH= cd -- "$1" && pwd -P)
images="$build/images"
host="$build/host"
filename=nasfloe-native-smb-x86_64-uefi.img
[ -z "$mode" ] || filename=nasfloe-native-smb-x86_64-uefi-state.img
dest="$images/$filename"
[ ! -L "$dest" ] && { [ ! -e "$dest" ] || [ -f "$dest" ]; } ||
    { echo "Refusing non-regular output: $dest" >&2; exit 1; }
export PATH="$host/bin:$host/sbin:$PATH"
tmp=$(mktemp -d "$images/.nasfloe-smb-uefi.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
mkdir -p "$tmp/input/EFI/BOOT" "$tmp/output" "$tmp/root"
install -m 0644 "$images/efi-part/EFI/BOOT/bootx64.efi" "$tmp/input/EFI/BOOT/BOOTX64.EFI"
install -m 0644 "$images/bzImage" "$tmp/input/"
install -m 0644 "$images/rootfs.ext4" "$tmp/input/rootfs.ext4"
# Separate builds must never share disk/partition IDs on the same host.
disk=$(cat /proc/sys/kernel/random/uuid)
esp=$(cat /proc/sys/kernel/random/uuid)
root=$(cat /proc/sys/kernel/random/uuid)
statearg=
statepart=
if [ "$mode" = --with-state ]; then
    statefs=$(cat /proc/sys/kernel/random/uuid)
    stateid=$(cat /proc/sys/kernel/random/uuid)
    truncate -s 16M "$tmp/input/state.ext4"
    mkfs.ext4 -q -F -U "$statefs" -L NASFLOE_STATE "$tmp/input/state.ext4"
    statearg=" nasfloe_state=$statefs"
    statepart="partition state {
        image = "state.ext4"
        partition-type-uuid = L
        partition-uuid = "$stateid"
    }"
fi
cat > "$tmp/input/EFI/BOOT/grub.cfg" <<CONFIG
serial --unit=0 --speed=115200
terminal_input serial
terminal_output serial
set default=0
set timeout=0
menuentry "Nasfloe native SMB development image (readonly disk)" {
    linux /bzImage console=ttyS0,115200n8 nasfloe_boot=native-disk root=PARTUUID=$root rootfstype=ext4 rootflags=noload ro rootwait$statearg
}
CONFIG
cat > "$tmp/genimage.cfg" <<CONFIG
image nasfloe-esp.vfat {
    vfat {
        label = "NASFLOE"
        extraargs = "-F 32"
        file EFI { image = "EFI" }
        file bzImage { image = "bzImage" }
    }
    size = 64M
}
image $filename {
    hdimage {
        partition-table-type = "gpt"
        disk-uuid = "$disk"
    }
    partition esp {
        image = "nasfloe-esp.vfat"
        partition-type-uuid = U
        partition-uuid = "$esp"
        offset = 1M
    }
    partition system {
        image = "rootfs.ext4"
        partition-type-uuid = L
        partition-uuid = "$root"
    }
    $statepart
}
CONFIG
genimage --config "$tmp/genimage.cfg" --rootpath "$tmp/root" \
    --tmppath "$tmp/stage" --inputpath "$tmp/input" --outputpath "$tmp/output"
mv -T -- "$tmp/output/${dest##*/}" "$dest"
printf '%s\n' "$dest"
