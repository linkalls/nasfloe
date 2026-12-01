// SPDX-License-Identifier: Apache-2.0
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/fs.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/sysmacros.h>
#include <sys/xattr.h>
#include <unistd.h>

static void reject(const char *reason)
{
    fprintf(stderr, "native-smb preflight: %s\n", reason);
    exit(1);
}

struct identity {
    struct stat st;
    unsigned long long mount_id;
};

static struct identity identity(int fd)
{
    struct identity result = {0};
    char path[64], *line = NULL;
    size_t length = 0;
    snprintf(path, sizeof(path), "/proc/self/fdinfo/%d", fd);
    FILE *info = fopen(path, "r");
    if (!info || fstat(fd, &result.st))
        reject("incomplete directory identity");
    while (getline(&line, &length, info) >= 0)
        if (sscanf(line, "mnt_id: %llu", &result.mount_id) == 1)
            break;
    if (ferror(info) || !result.mount_id)
        reject("mount ID unavailable");
    free(line);
    fclose(info);
    return result;
}

// Kernel mountinfo encodes whitespace in path fields as octal escapes.
static void check_mount(const struct identity *root)
{
    FILE *info = fopen("/proc/self/mountinfo", "r");
    if (!info)
        reject("mountinfo unavailable");
    char device[32], id[32];
    snprintf(device, sizeof(device), "%u:%u", major(root->st.st_dev), minor(root->st.st_dev));
    snprintf(id, sizeof(id), "%llu", root->mount_id);
    char *line = NULL;
    size_t size = 0;
    unsigned int mounts = 0, instances = 0;
    while (getline(&line, &size, info) >= 0) {
        char *fields[5], *cursor = line;
        for (size_t n = 0; n < 5; n++) {
            fields[n] = strsep(&cursor, " ");
            if (!fields[n] || !cursor)
                reject("malformed mountinfo");
        }
        if (!strcmp(fields[2], device))
            instances++;
        if (!strncmp(fields[4], "/data/", 6))
            reject("nested data mount");
        if (strcmp(fields[4], "/data"))
            continue;
        mounts++;
        char *separator = strstr(cursor, " - ");
        if (strcmp(fields[0], id) || strcmp(fields[2], device) || strcmp(fields[3], "/") ||
            !separator || strncmp(separator, " - ext4 ", 8))
            reject("wrong or obscured ext4 mount");
    }
    if (!feof(info) || ferror(info) || mounts != 1 || instances != 1)
        reject("missing mount or device alias");
    free(line);
    fclose(info);
}

// Accept direct whole disks only. Refuse partitioned media (including A/B
// system disks), software block stacks and disks with any active holders.
static void check_disk(const struct identity *root)
{
    char path[64];
    snprintf(path, sizeof(path), "/sys/dev/block/%u:%u", major(root->st.st_dev), minor(root->st.st_dev));
    char *resolved = realpath(path, NULL);
    if (!resolved || strncmp(resolved, "/sys/devices/", 13) ||
        !strncmp(resolved, "/sys/devices/virtual/", 21))
        reject("expected a direct block device");
    free(resolved);
    DIR *disk = opendir(path);
    if (!disk)
        reject("block device unavailable");
    struct stat st;
    if (!fstatat(dirfd(disk), "partition", &st, 0) || errno != ENOENT)
        reject("partitions are outside the data fixture");
    DIR *holders = fdopendir(openat(dirfd(disk), "holders", O_RDONLY | O_DIRECTORY));
    if (!holders)
        reject("cannot inspect block holders");
    struct dirent *entry;
    errno = 0;
    while ((entry = readdir(holders)))
        if (strcmp(entry->d_name, ".") && strcmp(entry->d_name, ".."))
            reject("device has a holder");
    if (errno)
        reject("cannot inspect block holders");
    closedir(holders);
    for (;;) {
        errno = 0;
        entry = readdir(disk);
        if (!entry) {
            if (errno)
                reject("cannot inspect disk partitions");
            break;
        }
        // Partition children are directories; skip the device's sysfs links.
        if (entry->d_type == DT_UNKNOWN)
            reject("unknown disk topology");
        if (entry->d_type != DT_DIR || entry->d_name[0] == '.')
            continue;
        char child[sizeof(entry->d_name) + sizeof("/partition")];
        snprintf(child, sizeof(child), "%s/partition", entry->d_name);
        if (!fstatat(dirfd(disk), child, &st, 0) || errno != ENOENT)
            reject("disk has partitions or unreadable topology");
    }
    closedir(disk);
}

static void check_directory(int dir, const char *name, unsigned int owner,
                            unsigned int mode, const struct identity *root)
{
    int fd = openat(dir, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0)
        reject("missing, symlinked or unexpected directory");
    struct identity st = identity(fd);
    if (st.mount_id != root->mount_id || st.st.st_mode != (S_IFDIR | mode) ||
        st.st.st_uid != owner || st.st.st_gid != owner)
        reject("unexpected directory attributes");
    long flags = 0;
    if (ioctl(fd, FS_IOC_GETFLAGS, &flags) || (flags & ~(FS_EXTENT_FL | FS_INDEX_FL)))
        reject("unexpected directory flags");
    if (flistxattr(fd, NULL, 0) != 0)
        reject("extended attributes or ACLs present or unreadable");
    close(fd);
}

int main(int argc, char **argv)
{
    if (argc != 2 || strcmp(argv[1], "/data"))
        reject("expected the exact mountpoint /data");
    int fd = open("/data", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0)
        reject("missing or symlinked /data");
    struct identity root = identity(fd);
    check_mount(&root);
    check_disk(&root);
    struct statvfs fs;
    const unsigned long flags = ST_NODEV | ST_NOSUID | ST_NOEXEC;
    if (fstatvfs(fd, &fs) || (fs.f_flag & flags) != flags)
        reject("unsafe mount flags");
    char label[FSLABEL_MAX] = {0};
    if (ioctl(fd, FS_IOC_GETFSLABEL, label) || strncmp(label, "NASFSMBTEST", sizeof(label)))
        reject("unexpected volume label");
    check_directory(fd, ".", 0, 0755, &root);
    check_directory(fd, "private", 0, 0700, &root);
    check_directory(fd, "share", 1200, 0755, &root);
    check_mount(&root);
    close(fd);
    puts("native-smb preflight: /data verified");
    return 0;
}
