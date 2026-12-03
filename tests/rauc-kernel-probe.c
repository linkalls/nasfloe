// SPDX-License-Identifier: Apache-2.0
#include <fcntl.h>
#include <linux/dm-ioctl.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

/* This probe only lists dm targets. It cannot create or mutate a mapping. */
int main(void) {
    union { struct dm_ioctl head; unsigned char bytes[16384]; } b = {0};
    b.head.version[0] = DM_VERSION_MAJOR;
    b.head.data_size = sizeof(b);
    b.head.data_start = sizeof(b.head);
    int fd = open("/dev/mapper/control", O_RDONLY | O_CLOEXEC);
    if (fd < 0) { perror("open dm control"); return 2; }
    int result = ioctl(fd, DM_LIST_VERSIONS, &b);
    close(fd);
    if (result < 0) { perror("list dm targets"); return 3; }
    if ((b.head.flags & DM_BUFFER_FULL_FLAG) || b.head.data_size > sizeof(b) ||
        b.head.data_start < sizeof(b.head) || b.head.data_start > b.head.data_size) return 4;
    size_t p = b.head.data_start;
    while (b.head.data_size - p >= sizeof(struct dm_target_versions)) {
        struct dm_target_versions h;
        memcpy(&h, b.bytes + p, sizeof(h));
        size_t span = h.next ? h.next : b.head.data_size - p;
        if (span <= sizeof(h) || span > b.head.data_size - p) return 4;
        const char *name = (const char *)(b.bytes + p + sizeof(h));
        const char *end = memchr(name, 0, span - sizeof(h));
        if (!end) return 4;
        if (!strcmp(name, "verity")) {
            printf("DM_VERITY %u.%u.%u\n", h.version[0], h.version[1], h.version[2]);
            return 0;
        }
        if (!h.next) break;
        p += h.next;
    }
    return 5;
}
