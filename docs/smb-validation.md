# Opt-in SMB3 permissions fixture

The fixture boots a Debian kernel and Samba packages in QEMU with TCG. By
default the emulator has no NIC. Samba binds IPv4 loopback inside the guest,
and two smbclient identities connect there using SMB 3.1.1. The runner
creates the only guest disk as a disposable raw file in this checkout and
removes it with the temporary initramfs. It extracts packages without
running their maintainer scripts.

On the first boot Samba creates its credential database on ext4. The
writer uploads a random payload and renames it. Both clients read it back.
On each boot the test requires an explicit denial when an anonymous
session connects to the share, and logon failures for an unknown account
and a writer session using the reader password. The
reader can download the file but receives access-denied responses for
create, overwrite, rename and delete. The writer can create and delete a
separate file. The test verifies that the denied writes did not change the
payload or create extra files.

A new QEMU process boots the same initramfs and disk after a clean unmount
and poweroff. It reuses the persisted credential database, repeats the access
checks and downloads the renamed payload before attempting any writes. The
host requires both guest success markers and matching SHA-256 digests.

## Separate client guest

Pass `--remote-client` to boot a second Debian QEMU process as the client.
The guests have separate kernels, RAM and virtio NICs. QEMU inherits the
ends of a private Unix socket pair; there is no host TCP/UDP listener, tap
device, bridge, routable address or port forwarding. The client has no
block disk. It accesses the same SMB operations through TCP on the
isolated virtual Ethernet link with two account identities. Each boot
requires a matching digest from the server filesystem and the remote
download. The client is recreated for the second cold boot, so its local
state cannot hide a persistence failure on the server.

Separate host OSes, physical clients and concurrent client identities
are not covered. The two Debian guests share a test initramfs that holds
random disposable credentials, not a design for product credential provisioning.

## Run on an amd64 Debian host

Run from the repository root. These commands use a separate APT state and
an empty package status file so the download includes the guest dependency
closure. They rely on the host Debian archive keyring and download from the
signed trixie archive. Start with an empty fixture package cache when
refreshing dependencies. Reuse the downloaded packages to rerun the test.

```sh
fixture="$PWD/.cache/smb-fixture"
mkdir -p "$fixture"/lists/partial "$fixture"/archives/partial \
  "$fixture"/etc/apt/apt.conf.d "$fixture"/etc/apt/preferences.d \
  "$fixture"/etc/apt/sources.list.d "$fixture"/work
: > "$fixture/status"
printf '%s\n' 'deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://deb.debian.org/debian trixie main' \
  > "$fixture/etc/apt/sources.list"
cat > "$fixture/apt.conf" <<EOF
Dir::State "$fixture";
Dir::State::status "$fixture/status";
Dir::State::lists "$fixture/lists";
Dir::Cache "$fixture";
Dir::Cache::archives "$fixture/archives";
Dir::Etc "$fixture/etc/apt";
APT::Install-Recommends "false";
Acquire::Languages "none";
EOF
(
  export TMPDIR="$fixture/work" APT_CONFIG="$fixture/apt.conf"
  apt-get update &&
    apt-get --download-only --yes install samba smbclient qemu-system-x86 \
      seabios busybox-static linux-image-amd64 e2fsprogs
) &&
PYTHONDONTWRITEBYTECODE=1 python3 tests/qemu_smb.py
```

The runner also requires Python 3 and dpkg-deb. Serial logs are written
to `out/test-logs/smb-seed.log` and `out/test-logs/smb-verify.log`.
For the isolated remote variant, add `--remote-client` to the runner.
Its four logs are named `smb-remote-{seed,verify}-{server,client}.log`.

Both phases passed with Debian Samba 4.22.11, QEMU 10.0.13, Linux 6.12.117
and 512 MiB of configured RAM per guest (not peak usage).

The stock Nasfloe image uses musl. The pinned Buildroot release explicitly
excludes musl from its [Samba4 package](https://raw.githubusercontent.com/buildroot/buildroot/2025.02.20/package/samba4/Config.in).
This fixture measures standalone Samba behavior with Debian glibc packages.
The Nasfloe SMB gate still requires a backend integrated with the appliance,
persistent enrollment and configuration, and interoperability testing from
independent supported client platforms.
