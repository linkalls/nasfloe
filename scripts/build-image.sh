#!/bin/sh
set -eu
top=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
cache="$top/.cache"
out="$top/out"
. "$top/scripts/versions.env"
mkdir -p "$cache" "$out"
archive="$cache/buildroot-$BUILDROOT_VERSION.tar.xz"
src="$cache/buildroot-$BUILDROOT_VERSION"
if [ ! -f "$archive" ]; then
  tmp=$(mktemp "$cache/buildroot.XXXXXXXX")
  trap 'rm -f -- "$tmp"' EXIT HUP INT TERM
  curl --fail --location --show-error --silent "https://buildroot.org/downloads/buildroot-$BUILDROOT_VERSION.tar.xz" -o "$tmp"
  printf '%s  %s\n' "$BUILDROOT_SHA256" "$tmp" | sha256sum -c -
  mv -- "$tmp" "$archive"
  trap - EXIT HUP INT TERM
fi
printf '%s  %s\n' "$BUILDROOT_SHA256" "$archive" | sha256sum -c -
if [ ! -f "$src/Makefile" ]; then tar -xf "$archive" -C "$cache"; fi
if [ ! -f "$out/.config" ]; then
  make -C "$src" O="$out" BR2_EXTERNAL="$top/buildroot-external" nasfloe_qemu_x86_64_defconfig
fi
exec make -C "$src" O="$out" BR2_EXTERNAL="$top/buildroot-external" BR2_DL_DIR="$cache/dl" "$@"
