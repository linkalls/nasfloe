#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Configure an offline updater lab; do not run an install or access disks.
set -eu
if [ "$#" -ne 2 ]; then
    printf 'Usage: %s PINNED_BUILDROOT_DIR NEW_OUTPUT_DIR\n' "$0" >&2
    exit 2
fi
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
src=$(CDPATH= cd -- "$1" && pwd -P)
. "$root/scripts/versions.env"
grep -Fxq "export BR2_VERSION := ${BUILDROOT_VERSION}" "$src/Makefile" ||
    { echo "Expected Buildroot $BUILDROOT_VERSION" >&2; exit 1; }
# No -p: refuse an existing output, including symlinks.
mkdir -- "$2"
out=$(CDPATH= cd -- "$2" && pwd -P)
make -C "$src" O="$out" BR2_EXTERNAL="$root/buildroot-external" native-smb_defconfig
sed -e '/^BR2_LINUX_KERNEL_CONFIG_FRAGMENT_FILES=/s|" *$| $(BR2_EXTERNAL_NASFLOE_PATH)/board/qemu-x86_64/rauc-lab.fragment"|' \
    -e '/^# BR2_PACKAGE_RAUC is not set$/d' \
    -e '/^# BR2_PACKAGE_HOST_RAUC is not set$/d' \
    -e '/^# BR2_TARGET_GRUB2_INSTALL_TOOLS is not set$/d' \
    -e '/^# BR2_PACKAGE_UTIL_LINUX_LIBMOUNT is not set$/d' \
    "$out/.config" > "$out/.config.lab"
cat >> "$out/.config.lab" <<'CONFIG'
BR2_PACKAGE_RAUC=y
BR2_PACKAGE_HOST_RAUC=y
BR2_TARGET_GRUB2_INSTALL_TOOLS=y
BR2_PACKAGE_UTIL_LINUX_LIBMOUNT=y
CONFIG
mv -- "$out/.config.lab" "$out/.config"
make -C "$src" O="$out" BR2_EXTERNAL="$root/buildroot-external" olddefconfig
for option in BR2_PACKAGE_RAUC BR2_PACKAGE_HOST_RAUC BR2_TARGET_GRUB2_INSTALL_TOOLS BR2_PACKAGE_LIBGLIB2 BR2_PACKAGE_LIBOPENSSL BR2_PACKAGE_SQUASHFS BR2_PACKAGE_UTIL_LINUX_LIBMOUNT; do
    grep -Fxq "$option=y" "$out/.config" ||
        { echo "Required lab option did not resolve: $option" >&2; exit 1; }
done
grep -Fq '/board/qemu-x86_64/nasfloe.fragment $(BR2_EXTERNAL_NASFLOE_PATH)/board/qemu-x86_64/rauc-lab.fragment"' "$out/.config"
if grep -Eq '^BR2_PACKAGE_RAUC_(DBUS|NETWORK|STREAMING)=y$' "$out/.config"; then
    echo "The updater lab must not enable RAUC network or D-Bus support" >&2
    exit 1
fi
printf 'Configured offline RAUC lab: %s\n' "$out"
