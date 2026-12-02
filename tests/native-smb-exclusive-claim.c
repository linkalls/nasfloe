/* Test guest only: exercise Linux block-device claims, never perform a write. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/fs.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

#define CHECK(test) do { if (!(test)) { \
    fprintf(stderr, "FAIL line %d: %s (errno=%d)\n", __LINE__, #test, errno); \
    exit(EXIT_FAILURE); \
} } while (0)

static int claim(const char *path)
{
    return open(path, O_RDONLY | O_EXCL | O_NOFOLLOW | O_CLOEXEC);
}

int main(void)
{
    const char *a = "/dev/vda1", *b = "/dev/vda2";
    struct stat before, held;
    uint64_t seq = 0, parent_seq = 0, size = 0;
    int parent, fd, status;
    pid_t child;

    CHECK(mount(a, "/a", "ext4", MS_RDONLY, "noload") == 0);
    CHECK(claim(a) == -1 && errno == EBUSY);
    CHECK(claim("/dev/vda") == -1 && errno == EBUSY);
    puts("mounted_slot_and_parent_busy=pass");

    CHECK(stat(b, &before) == 0 && S_ISBLK(before.st_mode));
    fd = claim(b);
    CHECK(fd >= 0);
    CHECK(fstat(fd, &held) == 0 && S_ISBLK(held.st_mode));
    CHECK(before.st_rdev == held.st_rdev);
    CHECK(ioctl(fd, BLKGETSIZE64, &size) == 0 && size == 16 * 1024 * 1024);
    CHECK(ioctl(fd, BLKGETDISKSEQ, &seq) == 0 && seq != 0);
    parent = open("/dev/vda", O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    CHECK(parent >= 0 && ioctl(parent, BLKGETDISKSEQ, &parent_seq) == 0);
    CHECK(parent_seq == seq && close(parent) == 0);
    printf("inactive_identity=pass diskseq=%" PRIu64 " size=%" PRIu64 "\n", seq, size);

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
    CHECK(umount("/b") == 0 && umount("/a") == 0);
    puts("mount_after_release=pass");
    return EXIT_SUCCESS;
}
