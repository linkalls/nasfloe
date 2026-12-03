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
