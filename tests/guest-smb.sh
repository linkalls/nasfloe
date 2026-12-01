#!/usr/bin/busybox sh
set -eu
umask 077
export PATH=/usr/bin:/usr/sbin
BB=/usr/bin/busybox
CONF=/nasfloe-test/smb-fixture.conf
MOUNT=/mnt/fixture

fail() {
    printf 'NASFLOE_SMB_FAILED %s\n' "$*"
    "$BB" poweroff -f
    exit 1
}

run() {
    "$@" || fail "$*"
}

for dir in proc sys dev run mnt; do
    run "$BB" mkdir -p "/$dir"
done
run "$BB" mount -t proc proc /proc
run "$BB" mount -t sysfs sysfs /sys
run "$BB" mount -t devtmpfs devtmpfs /dev
run "$BB" mount -t tmpfs tmpfs /run
run "$BB" mkdir -p "$MOUNT" /run/samba /run/smb-test /var/log/samba
run "$BB" chmod 0755 /mnt
run "$BB" mkdir -m 1777 /tmp
run "$BB" ip addr add 127.0.0.1/8 dev lo
run "$BB" ip link set lo up
phase=
role=loopback
address=127.0.0.1
for arg in $("$BB" cat /proc/cmdline); do
    case "$arg" in
        nasfloe_smb_role=*) role=${arg#nasfloe_smb_role=} ;;
        nasfloe_smb_phase=*) phase=${arg#nasfloe_smb_phase=} ;;
    esac
done

case "$phase" in seed|verify) ;; *) fail "invalid boot phase" ;; esac
case "$role" in
    loopback) ;;
    server|client)
        run /usr/sbin/modprobe virtio_net
        iface=
        for entry in /sys/class/net/*; do
            [ "$entry" = /sys/class/net/lo ] && continue
            [ -z "$iface" ] || fail "expected exactly one fixture NIC"
            iface=${entry##*/}
        done
        [ -n "$iface" ] || fail "fixture NIC missing"
        address=192.0.2.1
        local_address="$address"
        if [ "$role" = client ]; then local_address=192.0.2.2; fi
        run "$BB" ip addr add "$local_address/30" dev "$iface"
        run "$BB" ip link set "$iface" up
        if [ "$role" = server ]; then
            run "$BB" sed -i 's@interfaces = 127.0.0.1/8@interfaces = 192.0.2.1/30@' "$CONF"
        fi
        ;;
    *) fail "invalid fixture role" ;;
esac

if [ "$role" != client ]; then
    for module in virtio_pci virtio_blk crc32c_generic ext4; do
        run /usr/sbin/modprobe "$module"
    done
    set -- /sys/class/block/vd*
    [ "$#" -eq 1 ] && [ "$1" = /sys/class/block/vda ] && [ -b /dev/vda ] &&
        [ "$("$BB" cat /sys/class/block/vda/size)" = 131072 ] &&
        [ "$("$BB" cat /sys/class/block/vda/serial)" = nasfloe-smb-fixture ] ||
        fail "missing disposable test disk"

    case "$phase" in
        seed) run /usr/sbin/mke2fs -q -F -t ext4 /dev/vda ;;
        verify) ;;
        *) fail "invalid boot phase" ;;
    esac
    run "$BB" mount -t ext4 /dev/vda "$MOUNT"

    # Unix identities are baked into the fixture boot hook. Samba credentials
    # are created on the state disk only on the first boot.
    printf '%s\n' 'root:x:0:0:root:/root:/bin/sh' 'nobody:x:65534:65534:nobody:/:/bin/false' \
        'reader:x:1901:1901:reader:/:/bin/false' 'writer:x:1902:1902:writer:/:/bin/false' >/etc/passwd
    printf '%s\n' 'root:x:0:' 'nogroup:x:65534:' 'reader:x:1901:' 'writer:x:1902:' >/etc/group
    printf '%s\n' 'passwd: files' 'group: files' 'hosts: files' >/etc/nsswitch.conf
    run "$BB" ln -sf busybox /bin/sh
    if [ "$phase" = seed ]; then
        run "$BB" mkdir -m 0700 "$MOUNT/private" "$MOUNT/state"
        run "$BB" mkdir "$MOUNT/share"
        run "$BB" chown 1902:1902 "$MOUNT/share"
        run "$BB" chmod 0755 "$MOUNT/share"
        for account in reader writer; do
            password=$("$BB" sed -n 's/^password = //p' "/nasfloe-test/$account.auth")
            [ -n "$password" ] || fail "missing fixture credentials"
            printf '%s\n%s\n' "$password" "$password" |
                smbpasswd -c "$CONF" -s -a "$account" || fail "cannot provision $account"
        done
    else
        [ -s "$MOUNT/private/passdb.tdb" ] || fail "credential database missing after reboot"
    fi

    run smbd --version
    smbd --foreground --no-process-group --configfile="$CONF" --debug-stdout &
    server=$!
    if [ "$role" = server ]; then
        # The host sends this token over serial only after the remote guest
        # has shut down successfully. Samba stays available for all checks.
        IFS= read -r finish && [ "$finish" = fixture-finished ] || fail "missing host completion"
        checksum=$("$BB" sha256sum "$MOUNT/share/surviving")
        run "$BB" kill "$server"
        wait "$server" || true
        run "$BB" sync
        run "$BB" umount "$MOUNT"
        printf 'NASFLOE_SMB_OK %s %s\n' "$phase" "${checksum%% *}"
        run "$BB" poweroff -f
        exit 0
    fi
fi

cd /run/smb-test || fail "cannot enter client directory"
client() {
    timeout_command="$1"
    shift
    "$BB" timeout 8 smbclient //FIXTURE/fixture -I "$address" -p 445 -s "$CONF" \
        --use-kerberos=off "$@" -c "$timeout_command"
}

# smbclient sometimes prints command errors while exiting successfully.
allow() {
    operation="$1"
    shift
    if ! output=$(client "$operation" "$@" 2>&1); then fail "$operation: $output"; fi
    case "$output" in *NT_STATUS_*) fail "$operation: $output" ;; esac
}
deny() {
    expected="$1"
    operation="$2"
    shift 2
    output=$(client "$operation" "$@" 2>&1) || true
    case "$output" in *"$expected"*) ;; *) fail "$operation: expected $expected, got $output" ;; esac
    printf 'NASFLOE_SMB_DENIED %s %s %s\n' "$phase" "$expected" "$operation"
}
reader() { allow "$1" -n reader-client -A /nasfloe-test/reader.auth; }
writer() { allow "$1" -n writer-client -A /nasfloe-test/writer.auth; }
deny_reader() {
    deny NT_STATUS_ACCESS_DENIED "$1" -n reader-client -A /nasfloe-test/reader.auth
}
read_attempt=0
until client ls -n writer-client -A /nasfloe-test/writer.auth >ready.log 2>&1; do
    read_attempt=$((read_attempt + 1))
    if [ "$read_attempt" -ge 20 ]; then fail "$("$BB" cat ready.log)"; fi
    run "$BB" sleep 1
done

# Check unauthenticated sessions before file operations, on both boots.
deny "tree connect failed: NT_STATUS_ACCESS_DENIED" ls -n anon-client -U '%' -N
deny NT_STATUS_LOGON_FAILURE ls -n unknown-client -U 'absent%fixture' -N
wrong=$("$BB" sed -n 's/^password = //p' /nasfloe-test/reader.auth)
printf 'username = writer\npassword = %s\n' "$wrong" >wrong.auth
deny NT_STATUS_LOGON_FAILURE ls -n writer-client -A wrong.auth

if [ "$phase" = seed ]; then
    run "$BB" dd if=/dev/urandom of=payload bs=4096 count=1 status=none
    writer 'put payload original'
    writer 'rename original surviving'
    reader 'get surviving reader-copy'
    run "$BB" cmp payload reader-copy
fi

reader 'get surviving baseline'
writer 'get surviving writer-copy'
run "$BB" cmp baseline writer-copy
deny NT_STATUS_OBJECT_NAME_NOT_FOUND 'get original missing-copy' -A /nasfloe-test/writer.auth
printf 'replacement\n' >attempt
deny_reader 'put attempt unauthorized'
deny_reader 'put attempt surviving'
deny_reader 'rename surviving renamed-by-reader'
deny_reader 'del surviving'
reader 'get surviving after-denials'
run "$BB" cmp baseline after-denials
for name in unauthorized renamed-by-reader; do
    deny NT_STATUS_OBJECT_NAME_NOT_FOUND "get $name missing-copy" -A /nasfloe-test/writer.auth
done
writer 'put attempt disposable'
writer 'del disposable'
deny NT_STATUS_OBJECT_NAME_NOT_FOUND 'get disposable missing-copy' -A /nasfloe-test/writer.auth

checksum=$("$BB" sha256sum baseline)
if [ "$role" = loopback ]; then
    run "$BB" kill "$server"
    wait "$server" || true
    run "$BB" sync
    run "$BB" umount "$MOUNT"
fi
printf 'NASFLOE_SMB_OK %s %s\n' "$phase" "${checksum%% *}"
run "$BB" poweroff -f
