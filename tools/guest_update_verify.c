/* SPDX-License-Identifier: Apache-2.0 */
/* Internal verifier for the disposable x86_64 guest preflight. */
#define _POSIX_C_SOURCE 200809L
#include <fcntl.h>
#include <openssl/evp.h>
#include <openssl/sha.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

enum { SLOT_BYTES = 16 * 1024 * 1024 };

static void fail(const char *reason)
{
    fprintf(stderr, "verification failed: %s\n", reason);
    exit(1);
}

/* fstat and consume the same descriptor. Nonblocking open also rejects FIFOs
 * without waiting for a writer. Bound allocation even for malformed media. */
static size_t read_file(int dir, const char *name, void *buf, size_t limit)
{
    int fd = openat(dir, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    struct stat st;
    if (fd < 0 || fstat(fd, &st) || !S_ISREG(st.st_mode) ||
        st.st_size < 0 || (size_t)st.st_size > limit)
        fail("missing, nonregular or oversized input");
    size_t length = (size_t)st.st_size;
    size_t total = 0;
    while (total < length) {
        ssize_t count = read(fd, (unsigned char *)buf + total, length - total);
        if (count <= 0) fail("incomplete input");
        total += (size_t)count;
    }
    char extra;
    if (read(fd, &extra, 1) != 0 || close(fd)) fail("input changed");
    return length;
}

static unsigned long release(const char *text)
{
    const char *end = text + strspn(text, "0123456789");
    if (*end != '\n' || end == text || end - text > 9 ||
        (text[0] == '0' && end != text + 1))
        fail("invalid release counter");
    return strtoul(text, NULL, 10);
}

int main(int argc, char **argv)
{
    if (argc != 6) fail("expected key, policy, running slot, inactive slot and bundle");
    const char *running = argv[3], *inactive = argv[4];
    if (!((!strcmp(running, "A") && !strcmp(inactive, "B")) ||
          (!strcmp(running, "B") && !strcmp(inactive, "A"))))
        fail("invalid slot pair");

    unsigned char key[32], sig[64];
    char policy[129] = {0}, manifest[513] = {0}, expected[513];
    size_t policy_len = read_file(AT_FDCWD, argv[2], policy, sizeof(policy)-1);
    int prefix = snprintf(expected, sizeof(expected), "nasfloe-state-v1\nslot=%s\nrelease=", running);
    if (strncmp(policy, expected, prefix)) fail("state does not match running slot");
    unsigned long current = release(policy + prefix);
    int n = snprintf(expected + prefix, sizeof(expected) - prefix, "%lu\n", current);
    if (policy_len != (size_t)(prefix + n) || memcmp(policy, expected, policy_len))
        fail("invalid committed policy");

    int dir = open(argv[5], O_DIRECTORY | O_RDONLY | O_NOFOLLOW);
    if (dir < 0) fail("missing bundle directory");
    size_t length = read_file(dir, "manifest", manifest, sizeof(manifest)-1);
    if (read_file(AT_FDCWD, argv[1], key, sizeof(key)) != sizeof(key) ||
        read_file(dir, "signature", sig, sizeof(sig)) != sizeof(sig))
        fail("invalid key or signature length");
    EVP_PKEY *pub = EVP_PKEY_new_raw_public_key(EVP_PKEY_ED25519, NULL, key, sizeof(key));
    EVP_MD_CTX *ctx = EVP_MD_CTX_new();
    if (!pub || !ctx || EVP_DigestVerifyInit(ctx, NULL, NULL, NULL, pub) != 1 ||
        EVP_DigestVerify(ctx, sig, sizeof(sig), (unsigned char *)manifest, length) != 1)
        fail("invalid signature");
    EVP_MD_CTX_free(ctx);
    EVP_PKEY_free(pub);

    prefix = snprintf(expected, sizeof(expected),
                      "nasfloe-guest-update-v1\nboard=qemu-x86_64\ntarget=%s\nrelease=", inactive);
    if (strncmp(manifest, expected, prefix)) fail("wrong target or board");
    unsigned long next = release(manifest + prefix);
    if (next <= current) fail("stale release");
    unsigned char *payload = malloc(SLOT_BYTES), hash[SHA256_DIGEST_LENGTH];
    if (!payload || read_file(dir, "slot.img", payload, SLOT_BYTES) != SLOT_BYTES)
        fail("incomplete slot");
    if (!SHA256(payload, SLOT_BYTES, hash)) fail("digest unavailable");
    free(payload);
    close(dir);

    char hex[2 * SHA256_DIGEST_LENGTH + 1];
    for (size_t i = 0; i < sizeof(hash); i++)
        snprintf(hex + 2*i, 3, "%02x", (unsigned int)hash[i]);
    n = snprintf(expected + prefix, sizeof(expected) - prefix,
                 "%lu\nsize=%d\nsha256=%s\n", next, SLOT_BYTES, hex);
    if (length != (size_t)(prefix + n) || memcmp(manifest, expected, length))
        fail("digest or canonical manifest mismatch");
    return 0;
}
