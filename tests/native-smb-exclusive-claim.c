/* Test guest only: claims and an opt-in write to a disposable virtual disk. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/fs.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <sys/wait.h>
#include <unistd.h>
/* Older compiler headers lack this stable Linux ioctl. */
#ifndef BLKGETDISKSEQ
#define BLKGETDISKSEQ _IOR(0x12, 128, uint64_t)
#endif

#define CHECK(test) do { if (!(test)) { \
    fprintf(stderr, "FAIL line %d: %s (errno=%d)\n", __LINE__, #test, errno); \
    exit(EXIT_FAILURE); \
} } while (0)

static int claim(const char *path)
{
    return open(path, O_RDONLY | O_EXCL | O_NOFOLLOW | O_CLOEXEC);
}

struct identity {
    dev_t rdev;
    uint64_t seq;
    uint64_t size;
};

static int inspect_fd(int fd, struct identity *id)
{
    struct stat st;
    if (fstat(fd, &st) < 0 || !S_ISBLK(st.st_mode) ||
        ioctl(fd, BLKGETDISKSEQ, &id->seq) < 0 || id->seq == 0 ||
        ioctl(fd, BLKGETSIZE64, &id->size) < 0 || id->size == 0)
        return -1;
    id->rdev = st.st_rdev;
    return 0;
}

static int matches(const struct identity *expected, const struct identity *held)
{
    return expected->rdev == held->rdev && expected->seq == held->seq &&
           expected->size == held->size;
}

static int write_test_marker(const char *path, const struct identity *expected, const char *mountpoint)
{
    static const off_t offset = 4096;
    unsigned char marker[512], observed[sizeof(marker)];
    struct identity held;
    int readonly;
    int fd = open(path, O_RDWR | O_EXCL | O_NOFOLLOW | O_CLOEXEC);
    CHECK(fd >= 0);
    CHECK(inspect_fd(fd, &held) == 0);
    if (!matches(expected, &held)) {
        CHECK(close(fd) == 0);
        return -1;
    }
    CHECK(ioctl(fd, BLKROGET, &readonly) == 0 && !readonly);
    CHECK((uint64_t)offset + sizeof(marker) <= held.size);
    CHECK(mount(path, mountpoint, "ext4", MS_RDONLY, "noload") == -1 && errno == EBUSY);

    /* Nothing after admission reopens a device by path. A short write is
       failure, not success: normal update/recovery policy is not tested here. */
    memset(marker, 0xa5, sizeof(marker));
    CHECK(pwrite(fd, marker, sizeof(marker), offset) == (ssize_t)sizeof(marker));
    CHECK(fsync(fd) == 0);
    CHECK(pread(fd, observed, sizeof(observed), offset) == (ssize_t)sizeof(observed));
    CHECK(memcmp(marker, observed, sizeof(marker)) == 0 && close(fd) == 0);
    puts("held_writable_descriptor_readback=pass");
    return 0;
}

/* Only the VM harness installs this probe in the booted A filesystem.
 * It passes the inactive sibling established by the read-only status check. */
static int write_uefi_test(const char *sibling, const char *sys_dev, const char *sys_seq)
{
    struct identity expected;
    char observed_dev[32], observed_seq[32];
    int fd = open(sibling, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    CHECK(fd >= 0 && inspect_fd(fd, &expected) == 0 && close(fd) == 0);
    CHECK(expected.size == UINT64_C(80) * 1024 * 1024);
    CHECK(snprintf(observed_dev, sizeof(observed_dev), "%u:%u",
                   major(expected.rdev), minor(expected.rdev)) < (int)sizeof(observed_dev));
    CHECK(snprintf(observed_seq, sizeof(observed_seq), "%" PRIu64, expected.seq)
          < (int)sizeof(observed_seq));
    CHECK(strcmp(sys_dev, observed_dev) == 0 && strcmp(sys_seq, observed_seq) == 0);
    CHECK(mount(sibling, "/run/nasfloe-claim-fixture", "ext4", MS_RDONLY, "noload") == 0);
    CHECK(open(sibling, O_RDWR | O_EXCL | O_NOFOLLOW | O_CLOEXEC) == -1 && errno == EBUSY);
    CHECK(umount("/run/nasfloe-claim-fixture") == 0);

    /* Mount refusal in write_test_marker uses a path that actually exists. */
    CHECK(write_test_marker(sibling, &expected, "/run/nasfloe-claim-fixture") == 0);
    return EXIT_SUCCESS;
}

/* RAUC lab contender: take no write access and release only on explicit
 * acknowledgement, or after a bounded wait. Never installed in the OS. */
static int hold_uefi_test(const char *sibling, const char *sys_dev, const char *sys_seq)
{
    struct identity held;
    char observed_dev[32], observed_seq[32];
    sigset_t release;
    const struct timespec deadline = { .tv_sec = 60 };
    CHECK(sigemptyset(&release) == 0 && sigaddset(&release, SIGUSR1) == 0);
    CHECK(sigprocmask(SIG_BLOCK, &release, NULL) == 0);
    int fd = claim(sibling);
    CHECK(fd >= 0 && inspect_fd(fd, &held) == 0);
    CHECK(held.size == UINT64_C(80) * 1024 * 1024);
    CHECK(snprintf(observed_dev, sizeof(observed_dev), "%u:%u",
                   major(held.rdev), minor(held.rdev)) < (int)sizeof(observed_dev));
    CHECK(snprintf(observed_seq, sizeof(observed_seq), "%" PRIu64, held.seq)
          < (int)sizeof(observed_seq));
    CHECK(strcmp(sys_dev, observed_dev) == 0 && strcmp(sys_seq, observed_seq) == 0);
    CHECK(puts("exclusive_claim_ready") >= 0 && fflush(stdout) == 0);
    CHECK(sigtimedwait(&release, NULL, &deadline) == SIGUSR1);
    CHECK(close(fd) == 0);
    return EXIT_SUCCESS;
}

int main(int argc, char **argv)
{
    const char *a = "/dev/vda1", *b = "/dev/vda2";
    struct identity expected, held;
    uint64_t parent_seq = 0;
    int parent, fd, status;
    pid_t child;
    int write_test = argc == 2 && strcmp(argv[1], "--write-test") == 0;

    if (argc == 5 && strcmp(argv[1], "--uefi-write-test") == 0)
        return write_uefi_test(argv[2], argv[3], argv[4]);

    if (argc == 5 && strcmp(argv[1], "--uefi-hold-test") == 0)
        return hold_uefi_test(argv[2], argv[3], argv[4]);

    CHECK(argc == 1 || write_test);

    CHECK(mount(a, "/a", "ext4", MS_RDONLY, "noload") == 0);
    CHECK(claim(a) == -1 && errno == EBUSY);
    CHECK(claim("/dev/vda") == -1 && errno == EBUSY);
    puts("mounted_slot_and_parent_busy=pass");

    /* Observe identity without claiming, then simulate a mount winning the race. */
    fd = open(b, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    CHECK(fd >= 0 && inspect_fd(fd, &expected) == 0 && close(fd) == 0);
    CHECK(expected.size == 16 * 1024 * 1024);
    CHECK(mount(b, "/b", "ext4", MS_RDONLY, "noload") == 0);
    CHECK(claim(b) == -1 && errno == EBUSY);
    if (write_test)
        CHECK(open(b, O_RDWR | O_EXCL | O_NOFOLLOW | O_CLOEXEC) == -1 && errno == EBUSY);
    CHECK(umount("/b") == 0);
    puts("late_mount_after_observation_rejected=pass");

    /* The other virtio disk is byte-for-byte identical, including FS UUIDs. */
    fd = claim("/dev/vdb2");
    CHECK(fd >= 0 && inspect_fd(fd, &held) == 0);
    CHECK(held.size == expected.size && held.rdev != expected.rdev &&
          held.seq != expected.seq && !matches(&expected, &held));
    CHECK(close(fd) == 0);
    puts("identical_clone_rejected=pass");

    fd = claim(b);
    CHECK(fd >= 0 && inspect_fd(fd, &held) == 0 && matches(&expected, &held));
    parent = open("/dev/vda", O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    CHECK(parent >= 0 && ioctl(parent, BLKGETDISKSEQ, &parent_seq) == 0);
    CHECK(parent_seq == held.seq && close(parent) == 0);
    printf("inactive_identity=pass diskseq=%" PRIu64 " size=%" PRIu64 "\n", held.seq, held.size);

    child = fork();
    CHECK(child >= 0);
    if (child == 0) {
        CHECK(close(fd) == 0);
        CHECK(claim(b) == -1 && errno == EBUSY);
        CHECK(mount(b, "/b", "ext4", MS_RDONLY, "noload") == -1 && errno == EBUSY);
        /* A claim is not a blanket barrier against non-exclusive raw opens. */
        int raw = open(b, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
        CHECK(raw >= 0 && close(raw) == 0);
        _exit(EXIT_SUCCESS);
    }
    CHECK(waitpid(child, &status, 0) == child && WIFEXITED(status) && WEXITSTATUS(status) == 0);
    puts("claim_blocks_competing_claim_and_mount_not_raw_open=pass");

    CHECK(close(fd) == 0);
    CHECK(mount(b, "/b", "ext4", MS_RDONLY, "noload") == 0);
    CHECK(umount("/b") == 0);
    puts("mount_after_release=pass");
    if (write_test) {
        CHECK(open(a, O_RDWR | O_EXCL | O_NOFOLLOW | O_CLOEXEC) == -1 && errno == EBUSY);
        CHECK(write_test_marker("/dev/vdb2", &expected, "/b") == -1);
        puts("writable_identical_clone_rejected=pass");
        CHECK(write_test_marker(b, &expected, "/b") == 0);
    }
    CHECK(umount("/a") == 0);
    return EXIT_SUCCESS;
}
