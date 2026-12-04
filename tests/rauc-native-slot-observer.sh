#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Read-only RAUC integration observer; injected into disposable QEMU images only.
case "${1-}" in start) ;; *) exit 0 ;; esac
set -eu
export LC_ALL=C
trap 'echo NASFLOE_RAUC_NATIVE_STATUS_FAILED' EXIT
slot=$(cat /etc/nasfloe-image-slot)
case "$slot" in A) inactive=B; active_part=2 ;; B) inactive=A; active_part=4 ;; *) exit 1 ;; esac
root_dev=$(awk '$5=="/" {n++;d=$3; o=$6} END {if(n!=1 || o !~ /^ro(,|$)/) exit 1; print d}' /proc/self/mountinfo)
root=$(readlink -f "/sys/dev/block/$root_dev")
[ "$(cat "$root/partition")" = "$active_part" ]
disk=${root%/*}
[ "$(cat /run/nasfloe-state/fixture-settings)" = volume_label=keep-me ]

# Resolve the independent, read-only test medium by its QEMU serial.
media=
for item in /sys/block/*/serial; do
    [ -f "$item" ] || continue
    [ "$(cat "$item")" = NASFLOE_TEST_PAYLOAD ] || continue
    [ -z "$media" ] || exit 1
    media=${item%/serial}
done
[ -n "$media" ] && [ "$(cat "$media/ro")" = 1 ]
[ "$(readlink -f "$media")" != "$disk" ]
scratch=$(mktemp -d /run/nasfloe-rauc.XXXXXX)
mkdir "$scratch/media" "$scratch/mount" "$scratch/status"
mount -t ext4 -o ro,noload,nodev,nosuid "/dev/${media##*/}" "$scratch/media"
mnt=$scratch/media
compat=nasfloe-qemu-native-status

# Device names are derived anew from the installed root's sysfs parent and
# verified against independent GPT metadata supplied by the host fixture.
find_part() {
    part=
    for entry in "$disk"/*/partition; do
        [ -f "$entry" ] || continue
        [ "$(cat "$entry")" = "$1" ] || continue
        [ -z "$part" ] || return 1
        part=${entry%/partition}
    done
    [ -n "$part" ] || return 1
    path=/dev/${part##*/}
    [ -b "$path" ] || return 1
    [ "$(cat "$part/start")" = "$(cat "$mnt/$2.start")" ] || return 1
    [ "$(cat "$part/size")" = "$(cat "$mnt/$2.size")" ] || return 1
    filesystem_uuid=$(cat "$mnt/$2.fsuuid") || return 1
    blkid "$path" | grep -Fq " UUID=\"$filesystem_uuid\"" || return 1
    printf '%s\n' "$path"
}
a_id=$(cat "$mnt/A.partuuid")
b_id=$(cat "$mnt/B.partuuid")
a=$(find_part 2 A)
b=$(find_part 4 B)
for part_id in "$a_id" "$b_id"; do
    printf '%s\n' "$part_id" | grep -Eq '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
done
[ "$a_id" != "$b_id" ]
[ "$a" != "$b" ]
case "$slot" in A) active=$a; alt=$b; id=$a_id ;; B) active=$b; alt=$a; id=$b_id ;; esac
[ "${active##*/}" = "${root##*/}" ]
[ "$(awk '{
    for (i=1; i<=NF; i++) if ($i ~ /^root=/) { n++; token=$i }
} END {if (n!=1) exit 1; print token}' /proc/cmdline)" = "root=PARTUUID=$id" ]
mkdir -p /dev/disk/by-partuuid
for label in A B; do
    case "$label" in A) part_id=$a_id; device=$a ;; B) part_id=$b_id; device=$b ;; esac
    path=/dev/disk/by-partuuid/$part_id
    if [ ! -e "$path" ] && [ ! -L "$path" ]; then ln -s "$device" "$path"; fi
    [ "$(readlink -f "$path")" = "$device" ]
done
sys_status=$(nasfloe-update-status)
printf '%s\n' "$sys_status"
if [ -f "$mnt/expected-primary" ]; then
    # The production observer correctly refuses to nominate a read-only extent.
    [ "$(cat "$disk/ro")" = 1 ]
    printf '%s\n' "$sys_status" | grep -Fx "active_slot=$slot"
    printf '%s\n' "$sys_status" | grep -Fx 'inactive_slot_observation=unverified'
else
    printf '%s\n' "$sys_status" | grep -Fx "inactive_slot_observation=$inactive"
    printf '%s\n' "$sys_status" | grep -Fx 'inactive_slot_capacity_bytes=83886080'
fi
printf '%s\n' "$sys_status" | grep -Fx 'update_apply=unavailable'

cat > "$scratch/system.conf" <<CONFIG
[system]
compatible=$compat
bootloader=noop
activate-installed=false
bundle-formats=verity
perform-pre-check=true
data-directory=$scratch/status

[slot.rootfs.0]
device=$a
type=ext4
bootname=A

[slot.rootfs.1]
device=$b
type=ext4
bootname=B
CONFIG
run_rauc() {
    LD_LIBRARY_PATH="$mnt/fixture/lib" "$mnt/fixture/bin/rauc" \
      --conf "$scratch/system.conf" --mount "$scratch/mount" "$@"
}
run_rauc --version
# With the kernel command line unchanged, hide only the RAM-backed aliases.
# RAUC must not invent a booted slot from the configured device ordering.
mkdir "$scratch/empty"
mount --bind "$scratch/empty" /dev/disk/by-partuuid
rc=0
run_rauc status --output-format=shell > "$scratch/no-alias" 2>&1 || rc=$?
umount /dev/disk/by-partuuid
[ "$rc" -ne 0 ]
cat "$scratch/no-alias"
grep -Fq "Did not find booted slot" "$scratch/no-alias"
echo NASFLOE_RAUC_NATIVE_MISSING_ALIAS_REJECTED
run_rauc status --output-format=shell > "$scratch/result"
cat "$scratch/result"
# Treat the tool output as data, never as a shell program.
awk -v active="$active" -v alt="$alt" -v slot="$slot" -v opposite="$inactive" '
BEGIN {q=sprintf("%c",39)}
$0=="RAUC_SYSTEM_COMPATIBLE=" q "nasfloe-qemu-native-status" q {compat++}
$0=="RAUC_SYSTEM_BOOTED_BOOTNAME=" q active q {boot++}
$0=="RAUC_BOOT_PRIMARY=" q "(null)" q || $0=="RAUC_BOOT_PRIMARY=" q q {no_primary++}
/^RAUC_SLOT_(DEVICE|STATE|BOOTNAME)_[0-9]+=/ {
    key=$0; sub(/=.*/, "", key); sub(/^RAUC_SLOT_/, "", key)
    split(key,k,"_")
    value=$0; sub(/^[^=]*=/, "", value)
    if (substr(value,1,1)!=q || substr(value,length(value),1)!=q) exit 1
    value=substr(value,2,length(value)-2)
    if (k[1]=="DEVICE") devices[k[2]]=value
    if (k[1]=="STATE") states[k[2]]=value
    if (k[1]=="BOOTNAME") names[k[2]]=value
}
END {
    for (i in devices) {
        count++
        if (devices[i]==active && states[i]=="booted" && names[i]==slot) current++
        if (devices[i]==alt && states[i]=="inactive" && names[i]==opposite) nextslot++
    }
    if (compat!=1 || boot!=1 || no_primary!=1 || count!=2 || current!=1 || nextslot!=1) exit 1
}' "$scratch/result"
if [ -f "$mnt/expected-primary" ]; then
    # Only this opted-in QEMU case supplies an independent ESP digest.
    [ "$(cat "$disk/ro")" = 1 ]
    esp=
    for entry in "$disk"/*/partition; do
        [ -f "$entry" ] || continue
        [ "$(cat "$entry")" = 1 ] || continue
        [ -z "$esp" ] || exit 1
        esp=${entry%/partition}
    done
    [ -n "$esp" ] && [ -b "/dev/${esp##*/}" ]
    [ "$(cat "$esp/start")" = "$(cat "$mnt/ESP.start")" ]
    [ "$(cat "$esp/size")" = "$(cat "$mnt/ESP.size")" ]
    esp_dir=$scratch/esp
    mkdir "$esp_dir"
    mount -t vfat -o ro,nodev,nosuid,noexec "/dev/${esp##*/}" "$esp_dir"
    grub_dir=$esp_dir/EFI/BOOT
    (cd "$grub_dir" && sha256sum -c "$mnt/grubenv.sha256")
    [ "$(wc -c < "$grub_dir/grubenv")" -eq 1024 ]
    primary=$(cat "$mnt/expected-primary")
    case "$primary" in A) primary_name=rootfs.0 ;; B) primary_name=rootfs.1 ;; *) exit 1 ;; esac
    grep -Fxq 'bootloader=noop' "$scratch/system.conf"
    # Real GRUB backend, with the target utility on PATH. Only use status;
    # the device layer also blocks mutations to the system/ESP/state disk.
    PATH="$mnt/fixture/bin:$PATH"
    export PATH
    grub_status() {
        awk -v env="$1" '
            $0 == "bootloader=noop" { print "bootloader=grub"; print "grubenv=" env; next }
            { print }
        ' "$scratch/system.conf" > "$scratch/grub.conf"
        LD_LIBRARY_PATH="$mnt/fixture/lib" "$mnt/fixture/bin/rauc" \
            --conf "$scratch/grub.conf" --mount "$scratch/mount" status --output-format=shell
    }
    # A syntactically valid config with no env must never invent a primary.
    grub_status "$grub_dir/missing" > "$scratch/no-env" 2>&1 || :
    cat "$scratch/no-env"
    grep -F 'Failed getting primary slot: grub backend: grub-editenv failed with exit code:' "$scratch/no-env"
    if grep -Eq "^RAUC_BOOT_PRIMARY='rootfs\.[01]'$" "$scratch/no-env"; then exit 1; fi
    grub_status "$grub_dir/grubenv" > "$scratch/grub-result"
    cat "$scratch/grub-result"
    grep -Fx "RAUC_SYSTEM_BOOTED_BOOTNAME='$active'" "$scratch/grub-result"
    [ "$(grep -c '^RAUC_BOOT_PRIMARY=' "$scratch/grub-result")" -eq 1 ]
    grep -Fx "RAUC_BOOT_PRIMARY='$primary_name'" "$scratch/grub-result"
    (cd "$grub_dir" && sha256sum -c "$mnt/grubenv.sha256")
    umount "$esp_dir"
    printf 'RAUC_GRUB_STATUS_OK current=%s primary=%s\n' "$slot" "$primary"
fi
awk '/^MemAvailable:/ { print "RAUC_NATIVE_STATUS_" $0 }' /proc/meminfo
if [ -f "$mnt/expected-release" ]; then
    staged_slot=B
    if [ -f "$mnt/reverse-stage" ]; then staged_slot=A; fi
    [ "$slot" = "$staged_slot" ]
    if ! cmp /etc/nasfloe-rauc-staged "$mnt/expected-release"; then
        echo NASFLOE_RAUC_NATIVE_RELEASE_MISMATCH
        exit 1
    fi
    echo NASFLOE_RAUC_NATIVE_STAGED_IMAGE_BOOTED
fi
if [ -f "$mnt/trial-slot" ]; then
    # The independent fixture medium is read-only. This observer only reads
    # the GPT sibling and the active slot; it never changes GRUB or the state.
    [ "$(cat "$mnt/trial-slot")" = "$slot" ]
    disk_sequence=$(cat "$disk/diskseq")
    expected_digest=$(cat "$mnt/trial-root.sha256")
    printf '%s\n' "$expected_digest" | grep -Eq '^[0-9a-f]{64}$'
    actual_digest=$(sha256sum "$active") || exit 1
    if [ "${actual_digest%% *}" != "$expected_digest" ]; then
        echo NASFLOE_RAUC_NATIVE_ROOT_DIGEST_MISMATCH
        exit 1
    fi
    esp=
    for entry in "$disk"/*/partition; do
        [ -f "$entry" ] || continue
        [ "$(cat "$entry")" = 1 ] || continue
        [ -z "$esp" ] || exit 1
        esp=${entry%/partition}
    done
    [ -n "$esp" ] && [ -b "/dev/${esp##*/}" ]
    if [ "$(cat "$esp/start")" != "$(cat "$mnt/ESP.start")" ] ||
       [ "$(cat "$esp/size")" != "$(cat "$mnt/ESP.size")" ]; then
        echo NASFLOE_RAUC_NATIVE_ESP_MISMATCH
        exit 1
    fi
    esp_dev=$(cat "$esp/dev")
    [ "$(readlink -f "/sys/dev/block/$esp_dev")" = "$esp" ]
    esp_dir=$scratch/trial-esp
    mkdir "$esp_dir"
    mount -t vfat -o ro,nodev,nosuid,noexec "/dev/${esp##*/}" "$esp_dir"
    if ! awk -v m="$esp_dir" -v d="$esp_dev" '
        $5==m {n++; if ($3==d && $4=="/" && $6~/^ro(,|$)/)
            for(i=7;i+3<=NF;i++) if($i=="-" && $(i+1)=="vfat" && $(i+3)~/^ro(,|$)/) ok=1 }
        END {exit !(n==1 && ok)}' /proc/self/mountinfo; then
        umount "$esp_dir"
        exit 1
    fi
    result=$(
        grubenv=$esp_dir/EFI/BOOT/grubenv
        [ -f "$grubenv" ] && [ "$(wc -c < "$grubenv")" -eq 1024 ] &&
        awk -v current="$slot" -v prior="$inactive" \
            -v confirmation="$slot:$id:$(cat "$mnt/expected-release")" '
            NR==1 { if ($0!="# GRUB Environment Block") exit 1; next }
            /^#+$/ { if (++pad!=1) exit 1; next }
            /^# / { if (NR!=2 || pad) exit 1; next }
            {
                if (pad || !index($0,"=")) exit 1
                key=$0; sub(/=.*/, "", key); val=substr($0,length(key)+2)
                if (key !~ /^(ORDER|[AB]_(OK|TRY)|nasfloe_fixture_arm|nasfloe_confirmed)$/ || ++seen[key]!=1) exit 1
                data[key]=val
            }
            END {
                if (!pad || data["ORDER"]!=current " " prior ||
                    data[prior "_OK"]!="1" || data[prior "_TRY"]!="0" ||
                    data[current "_OK"]!="1" || data["nasfloe_fixture_arm"] !~ /^[1-9][0-9]*$/) exit 1
                if (data[current "_TRY"]=="1" && !seen["nasfloe_confirmed"])
                    print "NASFLOE_RAUC_NATIVE_TRIAL_OBSERVED"
                else if (data[current "_TRY"]=="0" && data["nasfloe_confirmed"]==confirmation)
                    print "NASFLOE_RAUC_NATIVE_ALREADY_CONFIRMED"
                else exit 1
            }' "$grubenv"
    ) || { umount "$esp_dir"; exit 1; }
    umount "$esp_dir"
    [ "$(awk '$5=="/" {n++;d=$3; o=$6} END {if(n!=1 || o !~ /^ro(,|$)/) exit 1; print d}' /proc/self/mountinfo)" = "$root_dev" ]
    [ "$(readlink -f "/sys/dev/block/$root_dev")" = "$root" ]
    [ "$(readlink -f "/sys/dev/block/$esp_dev")" = "$esp" ]
    [ "$(cat "$disk/diskseq")" = "$disk_sequence" ]
    case "$result" in
        NASFLOE_RAUC_NATIVE_TRIAL_OBSERVED|NASFLOE_RAUC_NATIVE_ALREADY_CONFIRMED) echo "$result" ;;
        *) exit 1 ;;
    esac
fi
if [ -f "$mnt/staged.sha256" ]; then
    . /etc/nasfloe-rauc-stage-test.sh
fi
umount "$mnt"
printf 'NASFLOE_RAUC_NATIVE_STATUS_OK current=%s inactive=%s\n' "$slot" "$inactive"
trap - EXIT
