#!/usr/bin/env python3
"""
ClipStage - back up clipstage.db (notes, details, use counts, audit log), the Archive databases and editors.json.

    python backup_db.py            writes  clipstage-, archive_meta-, archive-YYYY-MM-DD.db  (+ editors-YYYY-MM-DD.json)

Uses SQLite's online-backup API, so it is safe while the API is running. Keeps the newest
CLIPSTAGE_BACKUP_KEEP (default 14) days. Backup folder: CLIPSTAGE_BACKUP_DIR (default ./backups/db).
Point CLIPSTAGE_BACKUP_DIR at another disk or a NAS share for a real off-machine copy.
The nightly job runs this automatically.
"""
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import clipstage_dotenv  # noqa: F401  (loads .env)
import store
from clipstage_config import BASE_DIR, env_int


def copy_db(src: Path, dest: Path, name: str, day: str) -> None:
    target = dest / f"{name}-{day}.db"
    tmp = dest / f".{name}-{day}.db.tmp"
    tmp.unlink(missing_ok=True)
    con_src = sqlite3.connect(str(src))
    con_dst = sqlite3.connect(str(tmp))
    try:
        con_src.backup(con_dst)
    finally:
        con_dst.close()
        con_src.close()
    os.replace(tmp, target)
    print(f"Backup written: {target} ({target.stat().st_size:,} bytes)")


def main() -> int:
    dest = Path(os.environ.get("CLIPSTAGE_BACKUP_DIR") or (BASE_DIR / "backups" / "db"))
    keep = max(1, env_int("CLIPSTAGE_BACKUP_KEEP", 14))
    dest.mkdir(parents=True, exist_ok=True)
    day = time.strftime("%Y-%m-%d")
    # the Archive page keeps its own two databases
    sources = {
        "clipstage": Path(store.DB_PATH),
        "archive_meta": Path(os.environ.get("CLIPSTAGE_ARCHIVE_META") or BASE_DIR / "archive_meta.db"),
        "archive": Path(os.environ.get("CLIPSTAGE_ARCHIVE_DB") or BASE_DIR / "backend" / "archive.db"),
    }
    failed = 0
    for name, src in sources.items():
        if not src.exists():
            print(f"No database yet at {src} - skipped.")
            continue
        try:
            copy_db(src, dest, name, day)
        except (OSError, sqlite3.Error) as e:
            failed = 1
            print(f"Backup of {src} FAILED: {e}")
    editors = BASE_DIR / "editors.json"
    if editors.exists():
        shutil.copyfile(editors, dest / f"editors-{day}.json")
    for pattern in [f"{name}-*.db" for name in sources] + ["editors-*.json"]:
        for old in sorted(dest.glob(pattern))[:-keep]:
            old.unlink(missing_ok=True)
    return failed


if __name__ == "__main__":
    sys.exit(main())
