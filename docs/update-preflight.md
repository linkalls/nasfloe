# Update preflight experiment

Nasfloe does not currently install updates from inside the OS. The
development host verifier, `tools/update_preflight.py`, demonstrates
rejecting invalid, mis-targeted, stale, or altered image inputs **before
any disk write**. It uses the host Python `cryptography` Ed25519 API; this is
not a new runtime dependency of the Nasfloe image.

The host supplies a trusted board identifier, the current release counter
and a trusted 32-byte raw Ed25519 public key. The 64-byte detached signature
covers the exact ASCII manifest, including the final newline:

```text
nasfloe-update-v1
board=qemu-x86_64
release=10
size=<decimal byte length>
sha256=<64 lowercase hex digits>
```

The release must strictly increase; an equal release is rejected too. The
verifier rejects unexpected fields and noncanonical numbers, then checks the
image length and streams its digest. The program opens only regular files
read-only and does not follow the final path component if it is a symlink.
Use this only in a trusted host directory. A successful check is not a
durable approval: it says nothing about a different or later-opened file.
The production installer must consume the same immutable verified bytes
and use a trusted key, board identity, and persistent release policy.

```sh
# Host only. Requires Python 3.11+ and cryptography.
python3 -B -c "from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey"
python3 -B -m unittest discover -s tests -p 'test_update_preflight.py' -v
```

This manifest is a development test format, not a promise of production
format compatibility. The product path should integrate an established
updater such as [RAUC](https://rauc.readthedocs.io/en/latest/basic.html).
An A/B install must verify the bundle before staging, write only the inactive
slot, limit trial boots, and mark a boot good only after real health checks.
User data and settings need separate treatment. Tests for lost power, failed
boot, repeated rollback, and settings compatibility remain prerequisites
for shipping updates. There are no shipped certificates, signed release
bundles, update partitions, boot counters, or OS update commands today.
