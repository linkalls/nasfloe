# SPDX-License-Identifier: Apache-2.0
"""Host-only Nasfloe preflight. Paths to input files are supplied by the caller.

The public key (32 raw Ed25519 bytes), expected board and current release
counter must come from trusted local policy. The detached signature is raw.
Sign the exact ASCII manifest below, including its final LF. Release counters
are canonical unsigned decimal integers and must strictly increase. This
read-only CLI checks the bytes observed during this invocation. An installer
must separately guarantee that any later write uses those same immutable bytes.
"""
import argparse
import hashlib
import os
import re
import stat
import sys
from contextlib import contextmanager

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


MAX_IMAGE = 8 * 1024**3
COUNTER = r"(?:0|[1-9][0-9]{0,17})"
BOARD = r"[a-z0-9][a-z0-9_-]{0,63}"
MANIFEST = re.compile(
    rf"nasfloe-update-v1\nboard=({BOARD})\nrelease=({COUNTER})\n"
    rf"size=({COUNTER})\nsha256=([a-f0-9]{{64}})\n"
)


@contextmanager
def regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected regular file")
        yield stream


def bounded(path, limit):
    with regular(path) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("input exceeds size limit")
    return data


def verify_manifest(manifest, signature, public_key, expected_board, current_release):
    if not re.fullmatch(BOARD, expected_board) or not re.fullmatch(COUNTER, current_release):
        raise ValueError("invalid local board or release")
    if len(manifest) > 512 or len(signature) > 64 or len(public_key) > 32:
        raise ValueError("input exceeds size limit")
    key = Ed25519PublicKey.from_public_bytes(public_key)
    try:
        key.verify(signature, manifest)
    except InvalidSignature:
        raise ValueError("invalid signature") from None
    fields = MANIFEST.fullmatch(manifest.decode("ascii"))
    if fields is None:
        raise ValueError("invalid manifest")
    board, release, size_text, expected = fields.groups()
    if board != expected_board:
        raise ValueError("board mismatch")
    if int(release) <= int(current_release):
        raise ValueError("release must increase")
    size = int(size_text)
    if not 0 < size <= MAX_IMAGE:
        raise ValueError("invalid image size")
    return size, expected


def verify_contents(stream, size, expected):
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        chunk = stream.read(min(remaining, 1024**2))
        if not chunk:
            raise ValueError("truncated image")
        digest.update(chunk)
        remaining -= len(chunk)
    if stream.read(1):
        raise ValueError("trailing image data")
    if digest.hexdigest() != expected:
        raise ValueError("digest mismatch")


def verify(args):
    size, expected = verify_manifest(
        bounded(args.manifest, 512), bounded(args.signature, 64),
        bounded(args.public_key, 32), args.board, args.current,
    )
    with regular(args.image) as stream:
        if os.fstat(stream.fileno()).st_size != size:
            raise ValueError("image size mismatch")
        verify_contents(stream, size, expected)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("public-key", "board", "current", "manifest", "signature", "image"):
        parser.add_argument("--" + option, required=True)
    try:
        verify(parser.parse_args())
    except (ValueError, OSError) as error:
        print(f"rejected: {error}", file=sys.stderr)
        return 1
    print("preflight passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
