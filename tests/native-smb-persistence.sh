#!/bin/sh
# Test-only hook. This file is never included in the shipped image.
set -eu
umask 077

failed() {
    echo "NASFSMB_PERSIST_FAILED ${1:-unexpected command failure}"
    for log in /tmp/nasfsmb-result /tmp/nasfsmb-server /var/log/samba/log.*; do
        if [ -f "$log" ]; then tail -n 12 "$log"; fi
    done
    poweroff -f
    exit 1
}
trap 'failed' EXIT
case "$(cat /proc/cmdline)" in
    *nasfsmb_test=server-seed*) role=server; phase=seed ;;
    *nasfsmb_test=server-verify*) role=server; phase=verify ;;
    *nasfsmb_test=client-seed*) role=client; phase=seed ;;
    *nasfsmb_test=client-verify*) role=client; phase=verify ;;
    *) failed "unknown fixture phase" ;;
esac
modprobe virtio_rng
check_closed() {
    if pidof smbd nmbd >/dev/null; then failed "unexpected daemon"; fi
    if awk '$4 == "0A" && $2 ~ /:(01BD|008B)$/ {found=1} END {exit !found}' /proc/net/tcp; then
        failed "unexpected listener"
    fi
}
finish() {
    echo "NASFSMB_PERSIST_OK $role $phase"
    trap - EXIT
    poweroff -f
}
server() {
    check_closed
    dev=/dev/vda
    if grep -qw nasfsmb_disk_root=1 /proc/cmdline; then
        awk '$2 == "/" && $3 == "ext4" && $4 ~ /^ro(,|$)/ {found=1} END {exit !found}' /proc/mounts ||
            failed "system root is not readonly ext4"
        dev=/dev/vdb
    fi
    [ "$(cat "/sys/class/block/${dev##*/}/serial")" = nasfloe-smb-test ] || failed "wrong disk"
    label=$(blkid "$dev") || failed "unreadable volume label"
    case "$label" in *' LABEL="NASFSMBTEST"'*) ;; *) failed "wrong volume label" ;; esac
    [ -d /data ] || mkdir /data
    mount -t ext4 -o nosuid,nodev,noexec "$dev" /data
    chmod 0755 /data
    addgroup -g 1200 nasfwriter
    adduser -D -H -s /bin/false -u 1200 -G nasfwriter nasfwriter
    [ "$(id -u nasfwriter):$(id -g nasfwriter)" = 1200:1200 ] || failed "writer identity"
    mkdir -p /run/native-smb/state /run/native-smb/locks /var/log/samba
    sed -e 's@/run/native-smb/private@/data/private@g' \
        -e 's@127.0.0.1/8@192.0.2.1/30@' \
        -e 's@/srv/native-smb@/data/share@' \
        -e 's/valid users = nasfsmb$/valid users = nasfsmb nasfwriter\n    write list = nasfwriter/' \
        /etc/samba/smb.conf > /run/native-smb/persistence.conf
    if [ "$phase" = seed ]; then
        [ ! -e /data/private ] && [ ! -e /data/share ] || failed "fixture was not blank"
        mkdir -m 0700 /data/private
        mkdir -m 0755 /data/share
        chown nasfwriter:nasfwriter /data/share
        for user in nasfsmb nasfwriter; do
            password=$(sed -n 's/^password = //p' "/nasfsmb-$user.auth")
            [ -n "$password" ]
            printf '%s\n%s\n' "$password" "$password" |
                smbpasswd -c /run/native-smb/persistence.conf -s -a "$user"
            unset password
        done
    else
        [ -s /data/private/passdb.tdb ] && [ -s /data/private/secrets.tdb ] ||
            failed "account databases did not persist"
        [ -f /data/share/payload.bin ] || failed "data did not persist"
        [ "$(ls -nd /data/share | awk '{print $3 ":" $4}')" = 1200:1200 ] || failed "owner did not persist"
        [ ! -e /data/share/unauthorized ] || failed "unexpected file from prior boot"
    fi
    check_closed
    ip addr add 192.0.2.1/30 dev eth0
    ip link set eth0 up
    smbd --configfile=/run/native-smb/persistence.conf --foreground >/tmp/nasfsmb-server 2>&1 &
    pid=$!
    for _ in $(seq 1 175); do
        if [ -f "/data/share/done-$phase" ]; then break; fi
        kill -0 "$pid" || failed "smbd exited"
        sleep 1
    done
    [ -f "/data/share/done-$phase" ] || failed "client did not complete"
    cmp -s /nasfsmb-data /data/share/payload.bin || failed "server payload mismatch"
    [ ! -e /data/share/unauthorized ] || failed "reader wrote a file"
    printf "NASFSMB_PERSIST_SHA "; sha256sum /data/share/payload.bin
    grep -E "^(MemTotal|MemAvailable):" /proc/meminfo
    sleep 1
    # Retain the real volume state while ensuring a clean unmount.
    kill "$pid"
    wait "$pid" || true
    sync
    umount /data
}
smb() {
    user=$1
    shift
    smbclient -t 5 //nasfloe/fixture -I 192.0.2.1 -p 445 --use-kerberos=off \
        --client-protection=encrypt -A "/nasfsmb-$user.auth" "$@"
}
client() {
    ip addr add 192.0.2.2/30 dev eth0
    ip link set eth0 up
    [ -r /nasfsmb-data ] || failed "fixture payload is unreadable"
    if [ "$phase" = seed ]; then
        command='put /nasfsmb-data payload.bin'
        user=nasfwriter
    else
        command='get payload.bin /tmp/nasfsmb-payload'
        user=nasfsmb
    fi
    ok=
    for _ in $(seq 1 35); do
        if smb "$user" -c "$command" >/tmp/nasfsmb-result 2>&1 &&
                ! grep -q 'NT_STATUS_' /tmp/nasfsmb-result; then
            ok=1
            break
        fi
        sleep 1
    done
    [ "$ok" = 1 ] || failed "authenticated ${phase}"
    smb nasfsmb -c 'get payload.bin /tmp/nasfsmb-payload' >/tmp/nasfsmb-result 2>&1
    cmp -s /nasfsmb-data /tmp/nasfsmb-payload || failed "remote payload mismatch"
    printf "NASFSMB_PERSIST_SHA "; sha256sum /tmp/nasfsmb-payload
    smb nasfsmb -c 'put /nasfsmb-data unauthorized' >/tmp/nasfsmb-result 2>&1 || true
    grep -Eq 'NT_STATUS_(ACCESS_DENIED|MEDIA_WRITE_PROTECTED)' /tmp/nasfsmb-result ||
        failed "reader was not denied"
    # A successful final write proves the writer can still use the share on both boots.
    printf '%s\n' "$phase" >/tmp/nasfsmb-done
    smb nasfwriter -c "put /tmp/nasfsmb-done pending-$phase; rename pending-$phase done-$phase" >/tmp/nasfsmb-result 2>&1
    ! grep -q 'NT_STATUS_' /tmp/nasfsmb-result || failed "writer completion"
}
"$role"
finish
