/* SPDX-License-Identifier: Apache-2.0 */
/* Offline inspection only; deliberately has no installer or persistent policy. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <nettle/eddsa.h>
#include <nettle/sha2.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static void reject(const char *reason)
{
    fprintf(stderr, "rejected: %s\n", reason);
    exit(1);
}

/* Inspect a pinned inode before opening it for I/O. In particular, do not
 * open a caller-supplied block device, symlink, or FIFO for reading. */
static int regular(const char *name, uint64_t *size)
{
    int path = open(name, O_PATH | O_NOFOLLOW | O_CLOEXEC);
    struct stat st;
    if (path < 0 || fstat(path, &st) || !S_ISREG(st.st_mode) || st.st_size < 0)
        reject("expected regular file");
    char proc[64];
    snprintf(proc, sizeof(proc), "/proc/self/fd/%d", path);
    int fd = open(proc, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0 || close(path)) reject("cannot read input");
    *size = (uint64_t)st.st_size;
    return fd;
}

static ssize_t read_retry(int fd, void *buf, size_t length)
{
    ssize_t n;
    do { n = read(fd, buf, length); } while (n < 0 && errno == EINTR);
    if (n < 0) reject("input read failed");
    return n;
}

static void read_exact(int fd, void *buf, size_t length)
{
    for (size_t done = 0; done < length;) {
        ssize_t n = read_retry(fd, (uint8_t *)buf + done, length - done);
        if (!n) reject("truncated input");
        done += (size_t)n;
    }
}

static void end_file(int fd)
{
    char c;
    if (read_retry(fd, &c, 1) || close(fd)) reject("input length changed");
}

static size_t bounded(const char *name, void *buf, size_t limit)
{
    uint64_t size;
    int fd = regular(name, &size);
    if (size > limit) reject("input exceeds size limit");
    read_exact(fd, buf, (size_t)size);
    end_file(fd);
    return (size_t)size;
}

static void literal(const char **p, const char *end, const char *prefix)
{
    size_t n = strlen(prefix);
    if ((size_t)(end - *p) < n || memcmp(*p, prefix, n))
        reject("malformed manifest or wrong board");
    *p += n;
}

static uint64_t decimal(const char **p, const char *end)
{
    const char *start = *p;
    uint64_t out = 0;
    while (*p < end && **p >= '0' && **p <= '9') {
        if (*p - start == 18) reject("invalid decimal");
        out = out * 10 + (uint64_t)(**p - '0');
        ++*p;
    }
    if (*p == start || (*start == '0' && *p - start != 1))
        reject("invalid decimal");
    return out;
}

static void check_image(const char *name, uint64_t expected, const char *hex)
{
    uint64_t actual;
    int fd = regular(name, &actual);
    if (actual != expected) reject("payload size mismatch");
    struct sha256_ctx ctx;
    uint8_t chunk[32768], digest[SHA256_DIGEST_SIZE];
    sha256_init(&ctx);
    while (expected) {
        size_t n = expected > sizeof(chunk) ? sizeof(chunk) : (size_t)expected;
        read_exact(fd, chunk, n);
        sha256_update(&ctx, n, chunk);
        expected -= n;
    }
    end_file(fd);
    sha256_digest(&ctx, SHA256_DIGEST_SIZE, digest);
    static const char alphabet[] = "0123456789abcdef";
    for (size_t i = 0; i < sizeof(digest); ++i)
        if (hex[2*i] != alphabet[digest[i] >> 4] ||
            hex[2*i+1] != alphabet[digest[i] & 15])
            reject("payload digest mismatch");
}

int main(int argc, char **argv)
{
    if (argc != 6 || argv[1][0] == '-') {
        fputs("usage: nasfloe-update-verify LOCAL_PUBLIC_KEY CURRENT_RELEASE MANIFEST SIGNATURE PAYLOAD\n", stderr);
        return 2;
    }
    const char *local = argv[2], *end = local + strlen(local);
    uint64_t current = decimal(&local, end);
    if (local != end) reject("invalid current release");
    char manifest[512];
    uint8_t key[ED25519_KEY_SIZE], signature[ED25519_SIGNATURE_SIZE];
    if (bounded(argv[1], key, sizeof(key)) != sizeof(key) ||
        bounded(argv[4], signature, sizeof(signature)) != sizeof(signature))
        reject("invalid key or signature length");
    size_t len = bounded(argv[3], manifest, sizeof(manifest));
    if (!ed25519_sha512_verify(key, len, (const uint8_t *)manifest, signature))
        reject("invalid signature");

    const char *p = manifest;
    end = manifest + len;
    literal(&p, end, "nasfloe-update-v1\nboard=nasfloe-native-x86_64\nrelease=");
    uint64_t release = decimal(&p, end);
    if (release <= current) reject("release must increase");
    literal(&p, end, "\nsize=");
    uint64_t size = decimal(&p, end);
    if (!size || size > UINT64_C(8)*1024*1024*1024) reject("invalid image size");
    literal(&p, end, "\nsha256=");
    if (end - p != 65 || p[64] != '\n') reject("invalid digest field");
    for (size_t i = 0; i < 64; ++i)
        if (!memchr("0123456789abcdef", (unsigned char)p[i], 16))
            reject("invalid digest field");
    check_image(argv[5], size, p);
    printf("candidate_bytes=verified\nrelease=%" PRIu64
           "\nsize=%" PRIu64 "\nupdate_apply=unavailable\n", release, size);
    return 0;
}
