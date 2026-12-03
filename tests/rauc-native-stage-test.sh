# Source inside the disposable RAUC status observer only, after its two-path
# checks succeed. No production invocation, no activation or state migration.
stage_fixture() {
    if [ -f "$mnt/reverse-stage" ]; then
        [ "$slot" = B ] && [ "$inactive" = A ] && [ "$active" = "$b" ] && [ "$alt" = "$a" ] || return 1
        [ ! -f "$mnt/exclusive-busy-test" ] && [ ! -f "$mnt/interrupted-retry" ] || return 1
        target_part=2
    else
        [ "$slot" = A ] && [ "$inactive" = B ] && [ "$active" = "$a" ] && [ "$alt" = "$b" ] || return 1
        target_part=4
    fi
    cfg="$scratch/system.conf"
    grep -Fxq 'bootloader=noop' "$cfg"
    grep -Fxq 'activate-installed=false' "$cfg"
    grep -Fxq 'bundle-formats=verity' "$cfg"
    grep -Fxq 'perform-pre-check=true' "$cfg"
    hash_device() {
        h=$(sha256sum "$1") || return 1
        printf '%s\n' "${h%% *}"
    }
    install_fixture() {
        # Recheck the mounted identities, inactive capacity, target eligibility,
        # and the immutable A/B aliases before each attempted fixture install.
        [ "$(nasfloe-update-status)" = "$sys_status" ] || return 1
        [ "$(readlink -f "/dev/disk/by-partuuid/$a_id")" = "$a" ] || return 1
        [ "$(readlink -f "/dev/disk/by-partuuid/$b_id")" = "$b" ] || return 1
        [ "$(awk '$5=="/" {n++;d=$3} END {if(n!=1) exit 1; print d}' /proc/self/mountinfo)" = "$root_dev" ] ||
            return 1
        [ "$(find_part "$target_part" "$inactive")" = "$alt" ] || return 1
        [ ! -e "$scratch/mount/bundle/rootfs.ext4" ] || return 1
        run_rauc --keyring "$mnt/$1.pem" install "$mnt/$2.raucb"
    }
    if [ -f "$mnt/exclusive-busy-test" ]; then
        before=$(hash_device "/dev/${disk##*/}")
        b_dev=$(cat "$disk/${b##*/}/dev")
        disk_seq=$(cat "$disk/diskseq")
        [ "$b_dev" != "$root_dev" ]
        /usr/bin/nasfloe-rauc-claim-fixture --uefi-hold-test "$b" "$b_dev" "$disk_seq" > "$scratch/claim.log" &
        holder=$!
        trap 'kill "$holder" 2>/dev/null || :; wait "$holder" 2>/dev/null || :; echo NASFLOE_RAUC_NATIVE_STATUS_FAILED' EXIT
        attempts=0
        until grep -Fxq exclusive_claim_ready "$scratch/claim.log"; do
            kill -0 "$holder"
            [ "$attempts" -lt 50 ]
            attempts=$((attempts + 1))
            sleep 0.1
        done
        # Not the mounted-slot guard: the observation still admits the same
        # inactive B, and RAUC must reach the actual slot writer and see EBUSY.
        [ "$(nasfloe-update-status)" = "$sys_status" ]
        if install_fixture trusted trusted > "$scratch/exclusive.log" 2>&1; then exit 1; fi
        cat "$scratch/exclusive.log"
        grep -F "Failed to open output file/device $b failed: Device or resource busy" "$scratch/exclusive.log"
        kill -USR1 "$holder"
        wait "$holder"
        trap 'echo NASFLOE_RAUC_NATIVE_STATUS_FAILED' EXIT
        [ "$(nasfloe-update-status)" = "$sys_status" ]
        sync
        [ "$(hash_device "/dev/${disk##*/}")" = "$before" ]
        echo NASFLOE_RAUC_NATIVE_EXCLUSIVE_BUSY_REFUSED
        return 0
    fi
    if [ ! -f "$mnt/interrupted-retry" ]; then
        before=$(hash_device "/dev/${disk##*/}")
        mkdir "$scratch/busy"
        mount -t ext4 -o ro,noload "$alt" "$scratch/busy"
        busy=$(nasfloe-update-status)
        printf '%s\n' "$busy" | grep -Fxq 'inactive_slot_observation=unverified'
        if install_fixture trusted trusted > "$scratch/busy.log" 2>&1; then exit 1; fi
        [ ! -s "$scratch/busy.log" ]  # our fixture guard stopped before RAUC was invoked
        umount "$scratch/busy"
        echo NASFLOE_RAUC_NATIVE_STAGE_MOUNTED_GUARD_REFUSED
        if install_fixture unrelated trusted > "$scratch/untrusted.log" 2>&1; then exit 1; fi
        cat "$scratch/untrusted.log"
        grep -iq 'signature verification failed' "$scratch/untrusted.log"
        [ "$(hash_device "/dev/${disk##*/}")" = "$before" ]
        echo NASFLOE_RAUC_NATIVE_STAGE_UNTRUSTED
        if install_fixture trusted tampered > "$scratch/tampered.log" 2>&1; then exit 1; fi
        cat "$scratch/tampered.log"
        dmesg | grep -E 'device-mapper: verity: .*corrupted'
        [ "$(hash_device "/dev/${disk##*/}")" = "$before" ]
        echo NASFLOE_RAUC_NATIVE_STAGE_TAMPERED
    fi
    echo NASFLOE_RAUC_NATIVE_TRUSTED_INSTALL_START
    install_fixture trusted trusted
    [ "$(hash_device "$alt")" = "$(cat "$mnt/staged.sha256")" ]
    [ "$(nasfloe-update-status)" = "$sys_status" ]
    sync
    printf 'NASFLOE_RAUC_NATIVE_STAGE_OK bytes=83886080 sha256=%s\n' "$(cat "$mnt/staged.sha256")"
}
stage_fixture
