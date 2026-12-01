#!/bin/sh
# This hook is appended to disposable test initramfs images only.
set -eu
umask 077

fail() {
    echo "NATIVE_SMB_FAILED $1"
    if [ -f /tmp/native-smb-client.log ]; then tail -n 10 /tmp/native-smb-client.log; fi
    if [ -f /tmp/native-smb-server.log ]; then tail -n 10 /tmp/native-smb-server.log; fi
    for log in /var/log/samba/log.*; do
        if [ -f "$log" ]; then tail -n 8 "$log"; fi
    done
    poweroff -f
    exit 1
}
echo "NATIVE_SMB_STAGE init"
modprobe virtio_rng || fail "virtual random device"

client() {
    smbclient -t 5 //nasfloe/fixture -I "$address" -p 445 \
        --use-kerberos=off --client-protection=encrypt "$@"
}
wait_read() {
    n=0
    while [ "$n" -lt 40 ]; do
        if client -A /native-smb.auth -c 'get marker.txt /tmp/native-marker' >/tmp/native-smb-client.log 2>&1 &&
                [ "$(cat /tmp/native-marker)" = 'Nasfloe native SMB fixture' ]; then
            return 0
        fi
        n=$((n + 1))
        sleep 1
    done
    fail "authenticated read"
}
set -- /proc/net/tcp
if [ -f /proc/net/tcp6 ]; then set -- "$@" /proc/net/tcp6; fi
check_closed() {
    for name in smbd nmbd; do
        if pidof "$name" >/dev/null; then fail "unexpected daemon"; fi
    done
    if awk '$4 == "0A" && $2 ~ /:(01BD|008B)$/ {found=1} END {exit !found}' \
            "$@"; then fail "unexpected listening socket"; fi
}

case "$(cat /proc/cmdline)" in
    *native_smb_role=server*)
        check_closed "$@"
        if native-smb serve >/dev/null 2>&1; then fail "served before enrollment"; fi
        password=$(sed -n 's/^password = //p' /native-smb.auth)
        printf '%s\n%s\n' "$password" "$password" | native-smb enroll >/dev/null ||
            fail "enrollment"
        unset password
        check_closed "$@"
        address=127.0.0.1
        echo 'NATIVE_SMB_STAGE loopback'
        native-smb serve >/tmp/native-smb-server.log 2>&1 &
        server=$!
        wait_read
        # Verify the actual listener in the original guest configuration.
        awk '$4 == "0A" && $2 ~ /:01BD$/ {if ($2 == "0100007F:01BD") ok++; else bad++}
             END {exit !(ok == 1 && !bad)}' "$@" ||
            fail "unexpected loopback binding"
        kill "$server" || fail "stop loopback server"
        wait "$server" || true
        # The remote phase uses the socketpair NIC only, inside this guest.
        ip addr add 192.0.2.1/30 dev eth0 || fail "server interface"
        ip link set eth0 up || fail "bring test interface up"
        sed -i 's@interfaces = 127.0.0.1/8@interfaces = 192.0.2.1/30@' /etc/samba/smb.conf
        echo NATIVE_SMB_LOOPBACK_OK
        exec native-smb serve
        ;;
    *native_smb_role=client*)
        echo "NATIVE_SMB_STAGE client"
        ip addr add 192.0.2.2/30 dev eth0 || fail "client interface"
        ip link set eth0 up || fail "bring test interface up"
        address=192.0.2.1
        wait_read
        # Samba command-level failures can still return status zero.
        result=$(client -A /native-smb.auth -c 'put /tmp/native-marker unexpected' 2>&1) || true
        case "$result" in *NT_STATUS_ACCESS_DENIED*|*NT_STATUS_MEDIA_WRITE_PROTECTED*) ;; *) fail "read-only share";; esac
        result=$(client -U '%' -N -c ls 2>&1) || true
        case "$result" in *NT_STATUS_ACCESS_DENIED*|*NT_STATUS_LOGON_FAILURE*) ;; *) fail "anonymous access";; esac
        # No encryption requirement on this client: rejection must be at negotiation.
        result=$(smbclient -t 5 //nasfloe/fixture -I "$address" -p 445 -A /native-smb.auth \
            --option='client max protocol=SMB2_10' -c ls 2>&1) || true
        printf '%s\n' "$result" > /tmp/native-smb-client.log
        case "$result" in *"Protocol negotiation to server"*"failed: NT_STATUS_NOT_SUPPORTED"*) ;; *) fail "SMB2 negotiation";; esac
        echo NATIVE_SMB_CLIENT_OK
        poweroff -f
        ;;
    *) fail "missing role";;
esac
