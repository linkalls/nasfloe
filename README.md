<div align="center">
  <img src="docs/assets/nasfloe-hero.svg" alt="Nasfloe OS: Less overhead. More storage." width="1120" />
</div>

# Nasfloe OS

**A small, local-first Linux distribution for network storage.** Nasfloe starts with a minimal Buildroot system and uses Linux MD for RAID. It is a purpose-built appliance, not a management screen added to a general-purpose distro.

[Quick start](#quick-start) · [What's working](#whats-working) · [Architecture](docs/architecture.md) · [Roadmap](ROADMAP.md) · [Release gates](docs/product-readiness.md)

> [!WARNING]
> **Development preview.** Try it in QEMU with disposable disks. There is no user-facing installer, persistent appliance setup, or authenticated file sharing yet. Do not use it for important data.

## What's working

| Capability | Verified in QEMU |
| :--- | :--- |
| **UEFI disk boot** | **65.02 MiB** GPT image boots to the stock serial login prompt at **256 MiB** RAM. No direct kernel injection. |
| **Minimal system** | Stock init and isolated DHCP boot at **64 MiB** RAM via direct kernel boot. Linux reported **17,424 KiB MemAvailable** after startup in this test. |
| **RAID1 + ext4** | A virtual member fails; the surviving disk remains readable and writable. After a forced VM stop during rebuild, the array resumes, and either member alone can recover both synced test files; the original payload SHA-256 still matches. |
| **Read-only storage CLI** | See disks, backing devices for mounted volumes, missing RAID1 members, and rebuild progress. No disk writes or authorization to format. |

The [backup recovery fixture](docs/backup-validation.md) restores files, ext4 access rules and a user extended attribute without the original array. It is not a production backup feature.

These are virtual-machine results, not hardware or production guarantees. The RAM measurement is run-specific, not an idle-footprint claim. See the [boot measurements](docs/first-validation.md), [UEFI matrix](docs/uefi-validation.md), and [RAID1 interruption test](docs/raid1-interruption.md).

The [clean-install fixture](docs/installer-validation.md) checks cancellation, rejects a nonempty target, and boots the resulting virtual disk on its own. It is not a physical installer.

## Quick start

Use an x86-64 Linux host with the [Buildroot host prerequisites](https://buildroot.org/downloads/manual/manual.html#requirement), QEMU, and Python 3.11 or later. The tests run without root privileges or physical disks.

**1 · Build the development image**

```sh
./scripts/build-image.sh
```

**2 · Boot and test storage recovery**

```sh
python3 tests/qemu_boot.py --ram 64
python3 tests/qemu_raid1.py --ram 256
python3 tests/qemu_raid1.py --ram 128 --cut-rebuild
```

The RAID harness creates its own sparse disk files, disables guest networking, and injects a test-only init script. It never takes a host disk argument. The separate stock boot test uses isolated DHCP. Logs go to `out/test-logs/`.

<details>
<summary><strong>Boot the GPT image with UEFI</strong></summary>

```sh
./scripts/build-uefi.sh
python3 tests/qemu_uefi.py --ram 256 \
  --ovmf-code /path/to/OVMF_CODE.fd --ovmf-vars /path/to/OVMF_VARS.fd
```

Use the matching non-Secure-Boot x86-64 OVMF firmware and variables files installed on your host. The test boots a copy of `out/images/nasfloe-x86_64-uefi.img` without QEMU's direct kernel or initramfs injection. Nothing is flashed. The serial prompt is not administrator enrollment: the stock root account is locked.

</details>

<details>
<summary><strong>Storage CLI, local checks, and rebuilding an existing checkout</strong></summary>

From a privileged shell in a development guest that you control (the stock image has no enabled login):

```sh
nasfloectl disks --json
nasfloectl protection --json
nasfloectl raid --json
```

To query one live PCIe NVMe controller in an x86-64 Linux guest, pass its controller name and exact serial from the controller's sysfs `serial` attribute, omitting space padding. The QEMU fixture uses this command.

```sh
nasfloectl nvme-health --json nvme0 nasfloe-nvme-fixture
```

This one-shot command reads the 512-byte subsystem SMART / Health Information log with a two-second command timeout and retains asynchronous events. The report contains the controller name, device numbers and serial, plus the raw warning byte, the composite temperature in kelvins (zero is emitted as `null`), spare and wear percentages, and decimal strings for 128-bit counters. A failed query exits nonzero without a report. Run `python3 tests/qemu_nvme_health.py` after building the image to check the CLI against one disposable QEMU namespace.

On the Linux build host:

```sh
python3 -m unittest discover -s tests -p 'test_*.py'
./scripts/build-image.sh legal-info
```

If reusing an existing output directory after switching revisions, run `./scripts/build-image.sh nasfloe_qemu_x86_64_defconfig` before rebuilding. See [product readiness](docs/product-readiness.md) for what the storage reports can and cannot prove.

</details>

## What we're building toward

- **Local by design.** No mandatory cloud account, license keys, telemetry, ads, or artificial storage limits.
- **Data safety first.** Prefer established Linux storage tools. Test recovery before offering a write operation. RAID is not a backup.
- **A small core.** Keep optional services separate. Authenticated sharing, an installer, and independent backup and restore are still release work.

[Contribute](CONTRIBUTING.md) · [Report a security issue](SECURITY.md) · [Apache-2.0](LICENSE) · [Third-party software](docs/third-party.md)

The Apache-2.0 license covers Nasfloe-authored code; built images include components under their own licenses.
