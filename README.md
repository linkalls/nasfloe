# Nasfloe OS

**Less overhead. More storage.** Minimal. Modular. Unlimited.

Nasfloe is an experimental, local-first NAS appliance based on Linux and
Buildroot, not a management layer on a general-purpose distribution. The
project's core will remain open source and free of artificial storage limits,
cloud accounts, telemetry, advertising, and license keys.

**Development prototype. Never run the fixtures against real storage.**
The development outputs are a kernel, a compressed initramfs and a
RAM-only UEFI boot image. There is no installer or persistent NAS yet.

## Build and verify

Use an x86-64 Linux build host. Install the
[Buildroot host prerequisites](https://buildroot.org/downloads/manual/manual.html#requirement)
and an x86-64 QEMU system emulator. No root privileges, physical disks, GitHub
Actions, or hosted compute are required to run the test.

```sh
./scripts/build-image.sh                       # out/images/{bzImage,rootfs.cpio.gz}
./scripts/build-uefi.sh                        # out/images/nasfloe-x86_64-uefi.img
# Inside the development VM (local, read-only): nasfloectl disks --json
./scripts/build-image.sh legal-info            # out/legal-info/
python3 -m unittest discover -s tests -p 'test_*.py'
python3 tests/qemu_boot.py --ram 64
python3 tests/qemu_raid1.py --ram 256
python3 tests/qemu_raid1.py --ram 128 --cut-rebuild
```

For an optional disk-boot check, use the non-Secure-Boot x86-64 OVMF code
and matching variables template installed on the build host:

```sh
python3 tests/qemu_uefi.py --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

The test boots a copy of the GPT disk through firmware, without using QEMU's
`-kernel` or `-initrd` options. Nothing is flashed, and the UEFI image is
not an installer or intended to preserve system settings.

The QEMU harness creates three disposable sparse files, never accepts block
devices, and does not give the guest a host network interface. Its test-only
initramfs member is not part of the base image. It creates RAID1 using Linux MD
and mdadm, formats ext4, writes a random payload, fails a member in software,
checks degraded reads and writes, replaces that member, waits for rebuild, and
boots a second VM with only the surviving and replacement disks. It compares
a SHA-256 checksum across the two boots; no real hot-unplug is implied.
Guest logs are written under `out/test-logs/`.
Use Python 3.11 or later for the host tests. If retaining an output directory
from a previous checkout, refresh the development config with
`./scripts/build-image.sh nasfloe_qemu_x86_64_defconfig` before rebuilding.

`--ram` accepts 64/128/256/512/1024/2048 MiB. The separate boot smoke test
uses stock init and isolated DHCP; the default root account is locked.
Passing the RAID fixture does not establish the idle RAM or SMB requirements.
The 128 MiB minimum, 64 MiB idle, and 100 MiB core are **targets**, not claims.
See [first measurements](docs/first-validation.md), [roadmap](ROADMAP.md),
and [architecture](docs/architecture.md).
[Product release gates](docs/product-readiness.md) separate verified behavior from work still needed before real use.
[UEFI validation](docs/uefi-validation.md) records the tested RAM configurations.
[RAID1 interruption](docs/raid1-interruption.md) describes the VM power-cut check.

The Nasfloe-authored source is Apache-2.0. Built images contain third-party
components under separate licenses; see [third-party compliance](docs/third-party.md).
