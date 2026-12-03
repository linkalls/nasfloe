/* Test only; compiled and inserted only into the harness-created A slot. */
#define main nasfloe_claim_probe_main
#include "native-smb-exclusive-claim.c"
#undef main
#define main nasfloe_readonly_verifier_main
#include "../buildroot-external/board/native-smb/update-verify.c"
#undef main

static void copy_to_slot(int input, int slot, uint64_t size)
{
    uint8_t buf[32768], actual[sizeof(buf)];
    CHECK(lseek(input, 0, SEEK_SET) == 0);
    for (uint64_t offset = 0; offset < size;) {
        size_t amount = size - offset > sizeof(buf) ? sizeof(buf) : (size_t)(size - offset);
        read_exact(input, buf, amount);
        CHECK(pwrite(slot, buf, amount, (off_t)offset) == (ssize_t)amount);
        offset += amount;
    }
    CHECK(fsync(slot) == 0 && lseek(input, 0, SEEK_SET) == 0);
    for (uint64_t offset = 0; offset < size;) {
        size_t amount = size - offset > sizeof(buf) ? sizeof(buf) : (size_t)(size - offset);
        read_exact(input, buf, amount);
        CHECK(pread(slot, actual, amount, (off_t)offset) == (ssize_t)amount);
        CHECK(memcmp(buf, actual, amount) == 0);
        offset += amount;
    }
}

int main(int argc, char **argv)
{
    CHECK(argc == 7 || (argc == 8 && strcmp(argv[7], "--power-cut") == 0));
    const char *target = argv[1], *mountpoint = "/run/nasfloe-claim-fixture";
    uint8_t key[ED25519_KEY_SIZE];
    uint64_t size, payload_size;
    struct statvfs mount_info;
    struct identity held;
    int readonly;
    char dev[32], seq[32];

    /* Only the private harness supplies a matching key in the read-only A
       slot. Nor does the input image contain the trusted public key. */
    uint64_t release = installed_policy(key);
    int input = regular(argv[6], &payload_size);
    CHECK(fstatvfs(input, &mount_info) == 0 && (mount_info.f_flag & ST_RDONLY));
    CHECK(verify_candidate(argv[4], argv[5], input, payload_size, key, release, &size) == 2);
    CHECK(size == UINT64_C(80) * 1024 * 1024);

    int fd = open(target, O_RDWR | O_EXCL | O_NOFOLLOW | O_CLOEXEC);
    CHECK(fd >= 0 && inspect_fd(fd, &held) == 0 && held.size == size);
    CHECK(ioctl(fd, BLKROGET, &readonly) == 0 && readonly == 0);
    CHECK(snprintf(dev, sizeof(dev), "%u:%u", major(held.rdev), minor(held.rdev)) > 0);
    CHECK(snprintf(seq, sizeof(seq), "%" PRIu64, held.seq) > 0);
    CHECK(strcmp(dev, argv[2]) == 0 && strcmp(seq, argv[3]) == 0);
    CHECK(mount(target, mountpoint, "ext4", MS_RDONLY, "noload") == -1 && errno == EBUSY);

    if (argc == 8) {
        copy_to_slot(input, fd, size / 2);
        CHECK(printf("NASFLOE_NATIVE_SIGNED_GUEST_CUT_READY bytes=%" PRIu64 "\n", size / 2) > 0);
        CHECK(fflush(stdout) == 0);
        /* Hold the exclusive claim until the harness kills its VM. */
        for (;;)
            pause();
    }
    copy_to_slot(input, fd, size);
    CHECK(close(input) == 0 && close(fd) == 0);
    printf("NASFLOE_NATIVE_SIGNED_GUEST_COPY_OK bytes=%" PRIu64 "\n", size);
    return EXIT_SUCCESS;
}
