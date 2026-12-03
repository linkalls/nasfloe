# Offline RAUC build lab

This is an opt-in configuration to test an updater in QEMU. No standard
Nasfloe profile enables it. It does not install anything on a host or guest,
start a service, or create a release or a trusted key.

The pinned Buildroot 2025.02.20 source packages RAUC 1.13. Its package
selects OpenSSL and GLib. The lab also requests libmount for GLib's mount
detection and GRUB target tools. A separate kernel fragment adds loop,
device-mapper verity, SquashFS with zlib, and SHA-256 without replacing
the normal native profile's kernel fragment. See [RAUC's integration
requirements](https://rauc.readthedocs.io/en/v1.13/integration.html).

Use the verified Buildroot source and a new output directory:

```sh
scripts/configure-rauc-lab.sh /path/to/buildroot-2025.02.20 "$PWD/out-rauc-lab"
make -C "$PWD/out-rauc-lab" rauc host-rauc linux
```

The host-side smoke test checks a trusted bundle, an unrelated signer and a
changed payload. It creates its own temporary certificates and files and
never runs an install. It needs OpenSSL, RAUC 1.13 and the matching SquashFS
commands on PATH. For the Buildroot host build:

```sh
PATH="$PWD/out-rauc-lab/host/bin:$PATH" python3 -B tests/rauc-bundle-lab.py
```

The build targets produce tools and a kernel, not an installer or a NAS
image. Passing the host test does not verify guest dm-verity or A/B recovery.
The diskless kernel probe is separate from the host bundle test. It uses the
same existing initramfs for a stock-kernel negative control and for a lab
kernel built with the fragment above:

```sh
python3 -B tests/rauc-kernel-probe.py \
  --stock-kernel /path/to/stock/bzImage --lab-kernel /path/to/lab/bzImage \
  --rootfs /path/to/stock/rootfs.cpio.gz --cc /path/to/target/x86_64-linux-gcc
```

It checks loop, SquashFS, SHA-256 and the registered kernel verity target via
a read-only device-mapper query. It attaches neither disks nor networking.
In the 256 MiB direct-boot regression on Linux 6.12.117, stock lacked loop
support and the lab exposed verity 1.10.0. The lab kernel was 6,775,808 bytes
versus 6,669,312 bytes stock. MemAvailable was 147,688 KiB in this specific
early initramfs probe, not a Nasfloe idle memory or installer measurement.
The probe does not mount a verity bundle, use an installed updater or
test any update state transition.

The on-target file verification fixture loads the actual Buildroot RAUC
binary, its dependent libraries and the target `unsquashfs` into a private
RAM-only test root. It needs a stock native initramfs built for the same
toolchain; no virtual disks, network interfaces or private signing keys are
attached to the guest. Build the host bundling tool and both target programs
before invoking the fixture:

```sh
make -C "$PWD/out-rauc-lab" host-rauc squashfs rauc
PATH="$PWD/out-rauc-lab/host/bin:$PATH" python3 -B tests/rauc-guest-bundle-lab.py \
  --kernel /path/to/stock/bzImage --rootfs /path/to/stock/rootfs.cpio.gz \
  --target "$PWD/out-rauc-lab/target"
```

This uses RAUC's file verification and extraction, not a kernel-backed bundle
mount or a call to `install`. In the 256 MiB direct-boot run, a trusted bundle
extracted to the expected SHA-256; an unrelated keyring and a changed
payload were both refused without creating a payload file. The unstripped
fixture added about 6.55 MiB compressed to stock initramfs. MemAvailable
after the checks was 132,108 KiB (not an installed system's idle RAM).
The successful isolated build used Buildroot 2025.02.20 with its existing
GCC 13.3/glibc toolchain as a preinstalled external toolchain; OpenMP is
available and native RPC is not. Neither default build configuration nor
on-device update behavior was changed.

Add `--verify-mount` and use the lab kernel rather than the stock one to
exercise RAUC's development-only `mount` command against the same bundle.
This mode allows only verity bundles and requests a complete dm-verity
precheck. It requires a read-only SquashFS mount backed by a device-mapper
device, checks the mounted payload's SHA-256 and unmounts it. It also checks
that a wrong signer or a corrupt data block leaves no bundle mounted. The
test has no update slots, physical disks, network or signing keys in the
guest and does not call `install`.

In the 256 MiB mount test, the stock kernel refused the authentic bundle at
`/dev/loop-control`; the lab kernel mounted it and reported 140,048 KiB
MemAvailable after the checks. This is a single measurement in the RAM-only
fixture, not an installed image's memory requirement.

The rebuilt lab kernel was also exercised separately in the native 256 MiB
OVMF A/B fixture, booting entirely from its GPT disk. The signed-stage and
trial harness checked the inactive-slot bytes, a B-only panic and automatic
reboot to A, and preservation of the existing state. That harness stages
with Nasfloe's test machinery, **not** with RAUC. These tests validate the
kernel and bundle path separately; they do not prove that RAUC can stage a
real Nasfloe update or safely change the boot choice.

Before considering a new update command:

1. Verify the target can accept a test-signed verity bundle offline and
   reject an untrusted signer or changed payload.
2. Exercise both A-to-B and B-to-A in a disposable UEFI VM, including a
   failed trial, interrupted staging and interrupted acknowledgement.
   RAUC's GRUB order and slot variables differ from the existing fixture.
3. Bind the chosen target to the uniquely verified inactive slot on the
   actual boot disk. Reject busy or ambiguous devices and compare staged
   bytes. Keep the state and user-data partitions outside the update slots.
4. Confirm the real settings schema and service health before marking an
   update good; demonstrate that rollback preserves user data and settings.
   Measure image size and memory before modifying any default profile.

No physical-disk installation, production update or Secure Boot support is
provided by this lab.
