#!/usr/bin/env python3
"""Check the lab SQLite reader against standalone and ambiguous snapshots."""
import argparse
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("build", type=Path, help="local native Buildroot output directory")
    args = p.parse_args()
    host = args.build.resolve() / "host"
    source = Path(__file__).with_name("native-smb-settings-fixture.c").resolve()
    with tempfile.TemporaryDirectory(prefix="nasfloe-settings-host-") as temp:
        work = Path(temp)
        v1 = work / "settings-v1.db"
        v2 = work / "settings-v2.db"
        cli = work / "probe"
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        f'-DSTATE="{work}/"', "-I", host / "include",
                        source, host / "lib/libsqlite3.a", "-lm", "-o", cli],
                       check=True, timeout=30)

        def check(command, expected, label):
            before = {f.name: f.read_bytes() for f in work.iterdir()
                      if f.is_file() and f != cli}
            result = subprocess.run([cli, command], capture_output=True, timeout=5)
            if (result.returncode == 0) != expected:
                raise RuntimeError(f"{label}: unexpected {result.returncode}: {result.stderr!r}")
            after = {f.name: f.read_bytes() for f in work.iterdir()
                     if f.is_file() and f != cli}
            if before != after:
                raise RuntimeError(f"{label}: read-only probe changed bytes")
            print(f"NASFLOE_SETTINGS_PREFLIGHT_OK {label}", flush=True)

        with closing(sqlite3.connect(v1)) as db:
            db.executescript("""
                CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO settings VALUES ('volume_label','keep-me'),('sharing_mode','read-only');
                PRAGMA user_version=1;
            """)
        check("check-v1", True, "standalone-v1")
        subprocess.run([cli, "stage"], check=True, timeout=5)
        (work / "settings-v2.tmp").rename(v2)
        check("check-v2", True, "standalone-v2")
        for ext in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(v1) + ext)
            sidecar.write_bytes(b"pending lab sidecar")
            check("check-v1", False, f"existing{ext}")
            sidecar.unlink()
        copy = work / "original.db"
        v1.rename(copy)
        v1.symlink_to(copy)
        check("check-v1", False, "main-symlink")
        v1.unlink()
        sidecar = Path(str(v1) + "-journal")
        sidecar.symlink_to(work / "absent")
        shutil.copyfile(copy, v1)
        check("check-v1", False, "dangling-journal-symlink")
        sidecar.unlink()
        with closing(sqlite3.connect(v1)) as db:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            db.execute("UPDATE settings SET value='latest-wal' WHERE name='volume_label'")
            db.commit()
            check("check-v1", False, "live-sqlite-wal")
            # A copy of a WAL-mode main file may lose committed frames.
            # Even without companion files it is not a standalone snapshot.
            main_only = work / "main-only"
            main_only.write_bytes(v1.read_bytes())
        main_only.replace(v1)
        check("check-v1", False, "wal-main-file-alone")


if __name__ == "__main__":
    main()
