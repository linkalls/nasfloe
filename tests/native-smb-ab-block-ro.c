// SPDX-License-Identifier: Apache-2.0
/* Test-only probe, injected into a disposable QEMU guest, never shipped. */
#include <fcntl.h>
#include <linux/fs.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc != 3 || (strcmp(argv[2], "0") && strcmp(argv[2], "1"))) return 2;
    int fd = open(argv[1], O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) { perror("open test device"); return 1; }
    int ro = argv[2][0] - '0';
    if (ioctl(fd, BLKROSET, &ro) < 0) { perror("BLKROSET fixture"); close(fd); return 1; }
    return close(fd) == 0 ? 0 : 1;
}
