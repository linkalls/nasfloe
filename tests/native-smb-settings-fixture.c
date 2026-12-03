/* SPDX-License-Identifier: Apache-2.0 */
/* Lab only: injected by the disposable native A/B fixture, never shipped. */
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <sqlite3.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef STATE
#define STATE "/run/nasfloe-state/"
#endif
#define V1 STATE "settings-v1.db"
#define TMP STATE "settings-v2.tmp"
#define V2 STATE "settings-v2.db"

static void fail(void)
{
    fputs("settings migration fixture failed\n", stderr);
    exit(1);
}

/* immutable skips locking and recovery. Restrict it to this lab's
 * quiescent, single-file rollback-journal format. Do not clean sidecars. */
static void require_standalone(const char *path)
{
    static const char *const suffixes[] = {"-wal", "-shm", "-journal"};
    struct stat st;
    for (size_t i = 0; i < sizeof suffixes / sizeof *suffixes; ++i) {
        char sidecar[sizeof STATE + 32];
        int n = snprintf(sidecar, sizeof sidecar, "%s%s", path, suffixes[i]);
        if (n < 0 || (size_t)n >= sizeof sidecar || lstat(sidecar, &st) == 0 || errno != ENOENT)
            fail();
    }
    unsigned char header[20];
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0 || fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_nlink != 1 ||
        read(fd, header, sizeof header) != (ssize_t)sizeof header ||
        memcmp(header, "SQLite format 3", 16) || header[18] != 1 || header[19] != 1 ||
        close(fd))
        fail();
}

static sqlite3 *readonly(const char *path, const char *uri)
{
    require_standalone(path);
    sqlite3 *db = NULL;
    if (sqlite3_open_v2(uri, &db, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI | SQLITE_OPEN_NOFOLLOW, NULL) != SQLITE_OK)
        fail();
    return db;
}

static void value(sqlite3 *db, const char *sql, const char *expected)
{
    sqlite3_stmt *stmt = NULL;
    if (sqlite3_prepare_v2(db, sql, -1, &stmt, NULL) != SQLITE_OK ||
        sqlite3_step(stmt) != SQLITE_ROW || sqlite3_column_type(stmt, 0) != SQLITE_TEXT ||
        sqlite3_column_bytes(stmt, 0) != (int)strlen(expected) ||
        memcmp(sqlite3_column_text(stmt, 0), expected, strlen(expected)) ||
        sqlite3_step(stmt) != SQLITE_DONE || sqlite3_finalize(stmt) != SQLITE_OK)
        fail();
}

static void run(sqlite3 *db, const char *sql)
{
    if (sqlite3_exec(db, sql, NULL, NULL, NULL) != SQLITE_OK) fail();
}

static void check(sqlite3 *db, int v2, const char *label)
{
    value(db, "PRAGMA integrity_check", "ok");
    value(db, "SELECT CAST(user_version AS TEXT) FROM pragma_user_version", v2 ? "2" : "1");
    value(db, v2 ? "SELECT setting_value FROM config WHERE id='volume_label'" :
                  "SELECT value FROM settings WHERE name='volume_label'", label);
    value(db, v2 ? "SELECT setting_value FROM config WHERE id='sharing_mode'" :
                  "SELECT value FROM settings WHERE name='sharing_mode'", "read-only");
    if (v2) {
        sqlite3_stmt *stmt = NULL;
        if (sqlite3_prepare_v2(db, "SELECT value FROM settings", -1, &stmt, NULL) != SQLITE_ERROR)
            fail(); /* The old reader really cannot use the new schema. */
    }
}

int main(int argc, char **argv)
{
    if (argc != 2) fail();
    int changed = !strcmp(argv[1], "check-v2-edited");
    if (!strcmp(argv[1], "check-v1") || !strcmp(argv[1], "check-v2") || changed) {
        int v2 = strcmp(argv[1], "check-v1") != 0;
        sqlite3 *db = readonly(v2 ? V2 : V1, v2 ? "file:" V2 "?immutable=1" : "file:" V1 "?immutable=1");
        check(db, v2, changed ? "edited-in-b" : "keep-me");
        return sqlite3_close(db) != SQLITE_OK;
    }
    if (!strcmp(argv[1], "edit-v2")) {
        require_standalone(V2);
        sqlite3 *db = NULL;
        if (sqlite3_open_v2(V2, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_NOFOLLOW, NULL) != SQLITE_OK)
            fail();
        check(db, 1, "keep-me");
        run(db, "PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL; BEGIN IMMEDIATE;"
                "UPDATE config SET setting_value='edited-in-b' WHERE id='volume_label'; COMMIT;");
        check(db, 1, "edited-in-b");
        return sqlite3_close(db) != SQLITE_OK;
    }
    if (strcmp(argv[1], "stage")) fail();
    sqlite3 *src = readonly(V1, "file:" V1 "?immutable=1"), *dst = NULL;
    check(src, 0, "keep-me");
    int fd = open(TMP, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0600);
    if (fd < 0 || close(fd) ||
        sqlite3_open_v2(TMP, &dst, SQLITE_OPEN_READWRITE | SQLITE_OPEN_NOFOLLOW, NULL) != SQLITE_OK)
        fail();
    sqlite3_backup *backup = sqlite3_backup_init(dst, "main", src, "main");
    if (!backup || sqlite3_backup_step(backup, -1) != SQLITE_DONE ||
        sqlite3_backup_finish(backup) != SQLITE_OK || sqlite3_close(src) != SQLITE_OK) fail();
    run(dst, "PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL; BEGIN IMMEDIATE;"
             "ALTER TABLE settings RENAME TO config;"
             "ALTER TABLE config RENAME COLUMN name TO id;"
             "ALTER TABLE config RENAME COLUMN value TO setting_value;"
             "PRAGMA user_version=2; COMMIT;");
    check(dst, 1, "keep-me");
    return sqlite3_close(dst) != SQLITE_OK;
}
