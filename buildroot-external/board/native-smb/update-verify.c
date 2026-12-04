/* SPDX-License-Identifier: Apache-2.0 */
/* Offline inspection only; deliberately has no installer or mutable policy. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/fs.h>
#include <linux/magic.h>
#include <limits.h>
#include <nettle/eddsa.h>
#include <nettle/sha2.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/statvfs.h>
#include <sys/sysmacros.h>
#include <unistd.h>

static void reject(const char *reason)
{
    fprintf(stderr, "rejected: %s\n", reason);
    exit(1);
}

/* Inspect a pinned inode before opening it for I/O. In particular, do not
 * open a caller-supplied block device, symlink, or FIFO for reading. */
static int regular_fd(int path, uint64_t *size, int root_owned)
{
    struct stat st;
    if (path < 0 || fstat(path, &st) || !S_ISREG(st.st_mode) || st.st_size < 0)
        reject("expected regular file");
    if (root_owned && (st.st_uid != 0 || st.st_mode & (S_IWGRP | S_IWOTH)))
        reject("insecure installed policy permissions");
    char proc[64];
    snprintf(proc, sizeof(proc), "/proc/self/fd/%d", path);
    int fd = open(proc, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0 || close(path)) reject("cannot read input");
    *size = (uint64_t)st.st_size;
    return fd;
}

static int regular(const char *name, uint64_t *size)
{
    return regular_fd(open(name, O_PATH | O_NOFOLLOW | O_CLOEXEC), size, 0);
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

static uint8_t key_nibble(char c)
{
    if (c >= '0' && c <= '9') return (uint8_t)(c - '0');
    if (c >= 'a' && c <= 'f') return (uint8_t)(c - 'a' + 10);
    reject("invalid installed key encoding");
    return 0;
}

static uint64_t mount_id(int fd)
{
    if (fd < 0) reject("installed policy absent or not part of the root mount");
    char name[64], line[128];
    snprintf(name, sizeof(name), "/proc/self/fdinfo/%d", fd);
    FILE *stream = fopen(name, "re");
    struct statfs fs;
    if (!stream || fstatfs(fileno(stream), &fs) || fs.f_type != PROC_SUPER_MAGIC)
        reject("cannot observe installed policy mount");
    while (fgets(line, sizeof(line), stream)) {
        uint64_t id;
        char extra;
        if (sscanf(line, "mnt_id: %" SCNu64 "%c", &id, &extra) == 2 && extra == '\n' && id) {
            if (fclose(stream)) reject("cannot observe installed policy mount");
            return id;
        }
    }
    reject("cannot observe installed policy mount");
    return 0;
}

/* The running image is the trust boundary, not writable persistent state.
 * Resolve each component on a pinned descriptor, and reject bind mounts
 * and other filesystems even if they show the same device number. */
static uint64_t installed_policy(uint8_t key[ED25519_KEY_SIZE])
{
    int root = open("/", O_PATH | O_DIRECTORY | O_CLOEXEC);
    struct statfs fs;
    struct statvfs flags;
    if (root < 0 || fstatfs(root, &fs) || fs.f_type != EXT4_SUPER_MAGIC ||
        fstatvfs(root, &flags) || !(flags.f_flag & ST_RDONLY))
        reject("installed policy requires a read-only ext4 root");
    const int dir_flags = O_PATH | O_NOFOLLOW | O_CLOEXEC | O_DIRECTORY;
    int etc = openat(root, "etc", dir_flags);
    uint64_t id = mount_id(root);
    if (mount_id(etc) != id) reject("installed policy absent or not part of the root mount");
    int path = openat(etc, "nasfloe-update-policy", O_PATH | O_NOFOLLOW | O_CLOEXEC);
    if (mount_id(path) != id || close(etc) || close(root))
        reject("installed policy absent or not part of the root mount");
    char policy[128];
    uint64_t size;
    int fd = regular_fd(path, &size, 1);
    if (size > sizeof(policy)) reject("installed policy too large");
    read_exact(fd, policy, (size_t)size);
    end_file(fd);
    const char *p = policy, *end = policy + size;
    static const char header[] = "nasfloe-native-policy-v1\nrelease=";
    static const char keyfield[] = "\npublic_key=";
    if ((size_t)(end-p) < sizeof(header)-1 || memcmp(p, header, sizeof(header)-1))
        reject("invalid installed policy");
    p += sizeof(header)-1;
    uint64_t current = decimal(&p, end);
    if (end-p != (ptrdiff_t)(sizeof(keyfield)-1+2*ED25519_KEY_SIZE+1) ||
        memcmp(p, keyfield, sizeof(keyfield)-1) || end[-1] != '\n')
        reject("invalid installed policy");
    p += sizeof(keyfield)-1;
    for (size_t i = 0; i < ED25519_KEY_SIZE; ++i)
        key[i] = (uint8_t)(16*key_nibble(p[2*i]) + key_nibble(p[2*i+1]));
    return current;
}

/* A local format observation, not a release policy. The caller compares
 * the actual pinned mount ID to the unique, full readonly sibling mount
 * it observed. Persistent state is not a trust anchor for this verifier. */
static int state_mount(const char *id_text, uint64_t *expected_id)
{
    const char *id = id_text, *id_end = id + strlen(id);
    uint64_t expected = decimal(&id, id_end);
    if (!expected || id != id_end) reject("invalid state mount ID");
    const int flags = O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC;
    int run = open("/run", flags);
    int state = run < 0 ? -1 : openat(run, "nasfloe-state", flags);
    struct statfs fs;
    struct statvfs vfs;
    struct stat st;
    if (state < 0 || fstatfs(state, &fs) || fs.f_type != EXT4_SUPER_MAGIC ||
        fstatvfs(state, &vfs) || !(vfs.f_flag & ST_RDONLY) ||
        fstat(state, &st) || st.st_uid || (st.st_mode & (S_IWGRP | S_IWOTH)) ||
        mount_id(state) != expected || mount_id(run) == expected)
        reject("unexpected state mount");
    if (close(run)) reject("cannot close state parent");
    *expected_id = expected;
    return state;
}

static int state_record_at(int state, uint64_t expected, const char *name, char *record, size_t limit)
{
    uint64_t size;
    int path = openat(state, name, O_PATH | O_NOFOLLOW | O_CLOEXEC);
    if (path < 0 && errno == ENOENT) return -1;
    if (path < 0 || mount_id(path) != expected) reject("unexpected state record mount");
    int fd = regular_fd(path, &size, 1);
    if (size > limit) reject("state record too large");
    read_exact(fd, record, (size_t)size);
    end_file(fd);
    return (int)size;
}

static int state_record(const char *id, const char *name, char *record, size_t limit)
{
    uint64_t expected;
    int state = state_mount(id, &expected);
    int n = state_record_at(state, expected, name, record, limit);
    if (close(state)) reject("cannot close state directory");
    return n;
}

static int observe_floor(const char *id_text)
{
    char record[64];
    int size = state_record(id_text, "update-floor", record, sizeof(record));
    if (size < 0) {
        puts("floor_record=absent");
        return 0;
    }
    static const char header[] = "nasfloe-native-floor-v1\nrelease=";
    const char *p = record, *end = record + size;
    literal(&p, end, header);
    uint64_t release = decimal(&p, end);
    if (!release || end - p != 1 || *p != '\n') reject("invalid floor record");
    printf("floor_record=observed\nobserved_floor_release=%" PRIu64 "\n", release);
    return 0;
}

static const char *hex_field(const char **p, const char *end, size_t n)
{
    const char *value = *p;
    if ((size_t)(end - value) < n) reject("truncated pending identity");
    int nonzero = 0;
    for (size_t i = 0; i < n; ++i) nonzero |= key_nibble(value[i]);
    if (!nonzero) reject("zero pending identity");
    *p += n;
    return value;
}

struct pending_identity {
    uint64_t release;
    char slot, sha[65], attempt[33];
};

static void parse_pending(const char *record, size_t size, struct pending_identity *pending)
{
    const char *p = record, *end = record + size;
    literal(&p, end, "nasfloe-native-pending-v1\nslot=");
    if (p == end || (*p != 'A' && *p != 'B')) reject("invalid pending slot");
    pending->slot = *p++;
    literal(&p, end, "\nrelease=");
    pending->release = decimal(&p, end);
    literal(&p, end, "\nsha256=");
    memcpy(pending->sha, hex_field(&p, end, 64), 64);
    pending->sha[64] = 0;
    literal(&p, end, "\nattempt=");
    memcpy(pending->attempt, hex_field(&p, end, 32), 32);
    pending->attempt[32] = 0;
    if (!pending->release || end - p != 1 || *p != '\n') reject("invalid pending record");
}

static int read_pending(const char *id, struct pending_identity *pending)
{
    char record[224];
    int size = state_record(id, "update-pending", record, sizeof(record));
    if (size < 0) return 0;
    parse_pending(record, (size_t)size, pending);
    return 1;
}

/* This binds the record's shape and claimed release/slot to the running
 * policy. It does not verify the candidate bytes or prove a trial boot. */
static int observe_pending(const char *id, const char *active)
{
    if (strcmp(active, "A") && strcmp(active, "B")) reject("invalid active slot");
    struct pending_identity pending;
    if (!read_pending(id, &pending)) {
        puts("pending_record=absent");
        return 0;
    }
    uint8_t key[ED25519_KEY_SIZE];
    uint64_t running = installed_policy(key);
    if (!running || (pending.slot == *active ? pending.release != running : pending.release <= running))
        reject("pending record does not match running policy");
    printf("pending_record=observed\nobserved_pending_slot=%c\n"
           "observed_pending_release=%" PRIu64 "\nobserved_pending_sha256=%s\n"
           "observed_pending_attempt=%s\n", pending.slot, pending.release, pending.sha, pending.attempt);
    return 0;
}

static void check_image_fd(int fd, uint64_t expected, const char *hex)
{
    struct sha256_ctx ctx;
    uint8_t chunk[32768], digest[SHA256_DIGEST_SIZE];
    sha256_init(&ctx);
    while (expected) {
        size_t n = expected > sizeof(chunk) ? sizeof(chunk) : (size_t)expected;
        read_exact(fd, chunk, n);
        sha256_update(&ctx, n, chunk);
        expected -= n;
    }
    char extra;
    if (read_retry(fd, &extra, 1)) reject("input length changed");
    sha256_digest(&ctx, SHA256_DIGEST_SIZE, digest);
    static const char alphabet[] = "0123456789abcdef";
    for (size_t i = 0; i < sizeof(digest); ++i)
        if (hex[2*i] != alphabet[digest[i] >> 4] ||
            hex[2*i+1] != alphabet[digest[i] & 15])
            reject("payload digest mismatch");
}

struct signed_image {
    uint64_t release, size;
    char sha[65];
};

static struct signed_image signed_image(const uint8_t key[ED25519_KEY_SIZE],
                                        const char *manifest, size_t len,
                                        const uint8_t signature[ED25519_SIGNATURE_SIZE])
{
    struct signed_image image;
    if (!ed25519_sha512_verify(key, len, (const uint8_t *)manifest, signature))
        reject("invalid signature");
    const char *p = manifest, *end = manifest + len;
    literal(&p, end, "nasfloe-update-v1\nboard=nasfloe-native-x86_64\nrelease=");
    image.release = decimal(&p, end);
    literal(&p, end, "\nsize=");
    image.size = decimal(&p, end);
    if (!image.size || image.size > UINT64_C(8)*1024*1024*1024) reject("invalid image size");
    literal(&p, end, "\nsha256=");
    if (end - p != 65 || p[64] != '\n') reject("invalid digest field");
    for (size_t i = 0; i < 64; ++i)
        if (!memchr("0123456789abcdef", (unsigned char)p[i], 16))
            reject("invalid digest field");
    memcpy(image.sha, p, 64);
    image.sha[64] = 0;
    return image;
}

/* The input remains owned by the caller and open at end of file. */
static uint64_t verify_candidate(const char *manifest_path, const char *sig_path,
                                 int fd, uint64_t actual,
                                 const uint8_t key[ED25519_KEY_SIZE],
                                 uint64_t current, uint64_t *length)
{
    uint8_t signature[ED25519_SIGNATURE_SIZE];
    char manifest[512];
    if (bounded(sig_path, signature, sizeof(signature)) != sizeof(signature))
        reject("invalid key or signature length");
    size_t len = bounded(manifest_path, manifest, sizeof(manifest));
    struct signed_image image = signed_image(key, manifest, len, signature);
    if (image.release <= current) reject("release must increase");
    if (actual != image.size) reject("payload size mismatch");
    check_image_fd(fd, image.size, image.sha);
    *length = image.size;
    return image.release;
}

static void partition_parent(dev_t dev, char parent[PATH_MAX], char expected)
{
    char link[64], file[PATH_MAX];
    snprintf(link, sizeof(link), "/sys/dev/block/%u:%u", major(dev), minor(dev));
    if (!realpath(link, parent) || strncmp(parent, "/sys/devices/", 13))
        reject("cannot resolve a live block partition");
    if (snprintf(file, sizeof(file), "%s/partition", parent) >= (int)sizeof(file))
        reject("partition path too long");
    char number[4];
    int d = open(file, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (d < 0 || read_retry(d, number, sizeof(number)) != 2 ||
        number[0] != expected || number[1] != '\n' || close(d))
        reject("unexpected partition number");
    *strrchr(parent, '/') = 0;
}

/* No inference about who wrote the pending record, attempt freshness, GRUB
 * selection, device-wide release floor, or firmware/key provenance. */
static int observe_booted_proof(const char *state_id, const char *active, const char *node)
{
    if (strcmp(active, "A") && strcmp(active, "B")) reject("invalid active slot");
    uint8_t key[ED25519_KEY_SIZE];
    uint64_t running = installed_policy(key);
    int root = open("/", O_PATH | O_DIRECTORY | O_CLOEXEC);
    uint64_t pinned_id;
    int state = state_mount(state_id, &pinned_id);
    struct stat ro, st, block;
    struct statfs rf;
    struct statvfs vf;
    if (root < 0 || fstat(root, &ro) || fstatfs(root, &rf) ||
        rf.f_type != EXT4_SUPER_MAGIC || fstatvfs(root, &vf) || !(vf.f_flag & ST_RDONLY) ||
        fstat(state, &st) || ro.st_dev == st.st_dev)
        reject("unexpected root or state");
    char root_disk[PATH_MAX], state_disk[PATH_MAX];
    partition_parent(ro.st_dev, root_disk, *active == 'A' ? '2' : '4');
    partition_parent(st.st_dev, state_disk, '3');
    if (strcmp(root_disk, state_disk)) reject("state is not on the booted slot's disk");
    struct pending_identity pending;
    char record[224];
    int record_len = state_record_at(state, pinned_id, "update-pending", record, sizeof(record));
    if (record_len < 0) reject("pending record absent");
    parse_pending(record, (size_t)record_len, &pending);
    if (pending.slot != *active || !running || pending.release != running)
        reject("no active pending release matching the running policy");
    char manifest[512];
    uint8_t sig[ED25519_SIGNATURE_SIZE];
    int n = state_record_at(state, pinned_id, "update-pending.manifest", manifest, sizeof(manifest));
    if (n < 0 || state_record_at(state, pinned_id, "update-pending.sig", (char *)sig, sizeof(sig)) != sizeof(sig))
        reject("pending signature material missing or incomplete");
    struct signed_image image = signed_image(key, manifest, (size_t)n, sig);
    if (image.release != running || strcmp(pending.sha, image.sha))
        reject("signed manifest does not match pending release and digest");

    int path = open(node, O_PATH | O_NOFOLLOW | O_CLOEXEC);
    if (path < 0 || fstat(path, &block) || !S_ISBLK(block.st_mode) || block.st_rdev != ro.st_dev)
        reject("expected the booted slot block device");
    char proc[64];
    snprintf(proc, sizeof(proc), "/proc/self/fd/%d", path);
    int fd = open(proc, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    uint64_t bytes;
    if (fd < 0 || close(path) || ioctl(fd, BLKGETSIZE64, &bytes) || bytes != image.size)
        reject("signed image must fill the complete booted slot");
    check_image_fd(fd, bytes, image.sha);
    /* Do not report a positive result if the proof inputs visibly changed
     * during the partition read. Agreement is not filesystem attestation. */
    char again[sizeof(manifest)];
    if (state_record_at(state, pinned_id, "update-pending", again, sizeof(record)) != record_len ||
        memcmp(again, record, (size_t)record_len) ||
        state_record_at(state, pinned_id, "update-pending.manifest", again, sizeof(manifest)) != n ||
        memcmp(again, manifest, (size_t)n) ||
        state_record_at(state, pinned_id, "update-pending.sig", again, sizeof(sig)) != (int)sizeof(sig) ||
        memcmp(again, sig, sizeof(sig)))
        reject("pending proof inputs changed during verification");
    if (close(fd) || close(root) || close(state)) reject("cannot close boot proof inputs");
    puts("booted_payload=verified_under_running_policy");
    return 0;
}

static dev_t parse_device(const char *text)
{
    const char *p = text, *end = text + strlen(text);
    uint64_t major_id = decimal(&p, end);
    if (p == end || *p++ != ':') reject("invalid block identity");
    uint64_t minor_id = decimal(&p, end);
    if (p != end || major_id > UINT32_MAX || minor_id > UINT32_MAX)
        reject("invalid block identity");
    return makedev((unsigned)major_id, (unsigned)minor_id);
}

/* Observe active block swap through procfs. A swapfile's backing is
 * intentionally not guessed. This is never permission to take a claim. */
static int observe_swap(const char *target_text, const char *disk_text)
{
    dev_t target = parse_device(target_text), disk = parse_device(disk_text);
    FILE *swaps = fopen("/proc/swaps", "re");
    struct statfs fs;
    char line[4096], path[4096], kind[32], extra;
    char header[5][16];
    if (!swaps || fstatfs(fileno(swaps), &fs) || fs.f_type != PROC_SUPER_MAGIC ||
        !fgets(line, sizeof(line), swaps) ||
        sscanf(line, "%15s %15s %15s %15s %15s %c", header[0], header[1],
               header[2], header[3], header[4], &extra) != 5 ||
        strcmp(header[0], "Filename") || strcmp(header[1], "Type") ||
        strcmp(header[2], "Size") || strcmp(header[3], "Used") ||
        strcmp(header[4], "Priority"))
        reject("cannot observe active swap");

    while (fgets(line, sizeof(line), swaps)) {
        unsigned long long size, used;
        long long priority;
        if (!strchr(line, '\n') ||
            sscanf(line, "%4095s %31s %llu %llu %lld %c",
                   path, kind, &size, &used, &priority, &extra) != 5 ||
            strcmp(kind, "partition") || strncmp(path, "/dev/", 5) || strchr(path, '\\'))
            reject("unresolved active swap");
        int fd = open(path, O_PATH | O_CLOEXEC);
        struct stat st;
        if (fd < 0 || fstat(fd, &st) || !S_ISBLK(st.st_mode) || close(fd))
            reject("unresolved active swap");
        if (st.st_rdev == target || st.st_rdev == disk)
            reject("active swap on inactive slot or its disk");
    }
    if (ferror(swaps) || fclose(swaps)) reject("cannot observe active swap");
    return 0;
}

int main(int argc, char **argv)
{
    if (argc == 5 && !strcmp(argv[1], "--observe-booted-proof")) return observe_booted_proof(argv[2], argv[3], argv[4]);
    if (argc == 4 && !strcmp(argv[1], "--observe-pending")) return observe_pending(argv[2], argv[3]);
    if (argc == 4 && !strcmp(argv[1], "--observe-swap")) return observe_swap(argv[2], argv[3]);
    if (argc == 3 && !strcmp(argv[1], "--observe-floor")) return observe_floor(argv[2]);
    if (argc == 2 && !strcmp(argv[1], "--installed-policy-status")) {
        uint8_t key[ED25519_KEY_SIZE];
        uint64_t release = installed_policy(key);
        printf("candidate_policy=running_image\nrunning_release=%" PRIu64 "\n", release);
        return 0;
    }
    int installed = argc == 5 && !strcmp(argv[1], "--installed");
    if (!(installed || (argc == 6 && argv[1][0] != '-'))) {
        fputs("usage: nasfloe-update-verify --installed-policy-status\n"
              "   or: nasfloe-update-verify --installed MANIFEST SIGNATURE PAYLOAD\n"
              "   or: nasfloe-update-verify LOCAL_PUBLIC_KEY CURRENT_RELEASE MANIFEST SIGNATURE PAYLOAD\n",
              stderr);
        return 2;
    }
    uint64_t current;
    uint8_t key[ED25519_KEY_SIZE];
    if (installed) {
        current = installed_policy(key);
    } else {
        const char *local = argv[2], *end = local + strlen(local);
        current = decimal(&local, end);
        if (local != end) reject("invalid current release");
        if (bounded(argv[1], key, sizeof(key)) != sizeof(key))
            reject("invalid key or signature length");
    }
    char **candidate = argv + (installed ? 2 : 3);
    uint64_t actual, size;
    int fd = regular(candidate[2], &actual);
    uint64_t release = verify_candidate(candidate[0], candidate[1], fd, actual,
                                        key, current, &size);
    if (close(fd)) reject("cannot close input");
    printf("candidate_bytes=verified\nrelease=%" PRIu64
           "\nsize=%" PRIu64 "\nupdate_apply=unavailable\n", release, size);
    return 0;
}
