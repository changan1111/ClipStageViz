"""Restore notes and accounts from a backup. Stop ClipStage first.  python restore.py backups/db/FILE.db"""
import sys as _s, pathlib as _p; _s.path.insert(0, str(_p.Path(__file__).resolve().parent.parent / "backend"))
import shutil, sys, time
from pathlib import Path
from indexer import healthy

HERE = Path(__file__).resolve().parent.parent
src = Path(sys.argv[1]) if len(sys.argv) == 2 else None
if not src or not src.is_file() or not healthy(src):
    sys.exit("Give a healthy backup file from backups/db")
db = HERE / "clipstage.db"
if db.exists():
    shutil.copy2(db, HERE / f"clipstage.before-restore-{int(time.time())}.bak")
for extra in ("clipstage.db-wal", "clipstage.db-shm"):
    (HERE / extra).unlink(missing_ok=True)
shutil.copy2(src, db)
print("Restored. Start ClipStage again.")
