"""ClipStage 1.0.16 - catalogue and indexer. Python 3.9+, standard library only, macOS and Windows."""
import argparse, os, re, sqlite3, time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

VERSION = "1.0.16"
VIDEO = {".mp4", ".mov", ".mxf", ".avi", ".mkv", ".m4v", ".mpg", ".mpeg", ".r3d", ".braw"}
EXCLUDE = {"@recycle", "#recycle", "@recently-snapshot", ".trashes", ".temporaryitems",
           "lost+found", "$recycle.bin", "system volume information"}
FCP_CACHE = {"render files", "transcoded media", "proxy media", "optimized media", "analysis files"}
THREADS = 16
VOLUMES = "EDIT,EDIT2,INGEST,PLAYOUT,DIGITAL,SHARE FOLDER,TRANSCODER"

SCHEMA = """
CREATE TABLE IF NOT EXISTS dirs(path TEXT PRIMARY KEY, vol TEXT, mtime INTEGER);
CREATE TABLE IF NOT EXISTS clips(id INTEGER PRIMARY KEY AUTOINCREMENT, vol TEXT, dir TEXT, name TEXT,
  size INTEGER, mtime INTEGER, missing REAL, note TEXT NOT NULL DEFAULT '', uses INTEGER NOT NULL DEFAULT 0,
  born REAL, UNIQUE(dir, name));
CREATE INDEX IF NOT EXISTS moved ON clips(name, size, mtime);
CREATE TABLE IF NOT EXISTS kept(id INTEGER PRIMARY KEY, name TEXT, size INTEGER, mtime INTEGER,
  note TEXT, uses INTEGER, removed REAL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS runs(started REAL, kind TEXT, seconds REAL, added INTEGER, missing INTEGER,
  purged INTEGER, failed INTEGER, failed_folders TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(path, note, tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS ai AFTER INSERT ON clips BEGIN
  INSERT INTO fts(rowid,path,note) VALUES(new.id,new.dir||'/'||new.name,new.note); END;
CREATE TRIGGER IF NOT EXISTS ad AFTER DELETE ON clips BEGIN DELETE FROM fts WHERE rowid=old.id; END;
CREATE TRIGGER IF NOT EXISTS au AFTER UPDATE OF dir, name, note ON clips BEGIN
  UPDATE fts SET path=new.dir||'/'||new.name, note=new.note WHERE rowid=new.id; END;
"""


def connect(path):
    db = sqlite3.connect(path, timeout=60)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


def setting(db, key, value=None, default=""):
    if value is not None:
        with db:
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))
        return value
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def reachable(root):
    try:
        with os.scandir(root) as it:
            return any(True for _ in it)
    except OSError:
        return False


def skipped(parent, name):
    low = name.lower()
    return (name.startswith(".") or low in EXCLUDE or low.endswith(".app")
            or (".fcpbundle" in parent.lower() and low in FCP_CACHE))


def really_gone(d):
    parent, name = d.rsplit("/", 1)
    try:
        return name not in os.listdir(parent)
    except FileNotFoundError:
        return True
    except OSError:
        return False


def list_dir(vol, d):
    for attempt in (1, 2):  # one retry for NAS timeouts
        files, subs = {}, []
        try:
            mtime = os.stat(d).st_mtime_ns
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        if not skipped(d, e.name):
                            subs.append(f"{d}/{e.name}")
                    elif not e.name.startswith(".") and os.path.splitext(e.name)[1].lower() in VIDEO:
                        try:
                            st = os.stat(e.path)
                            files[e.name] = (st.st_size, int(st.st_mtime))
                        except FileNotFoundError:
                            pass  # broken link
            return vol, d, mtime, files, subs, "ok"
        except OSError as e:
            if isinstance(e, FileNotFoundError) and really_gone(d):
                return vol, d, None, {}, [], "gone"
            time.sleep(attempt)
    return vol, d, None, {}, [], "error"


def under(column, d):
    return f"({column}=? OR ({column}>=? AND {column}<?))", (d, d + "/", d + "0")


def drop_tree(db, d, count):
    sql, args = under("dir", d)
    count["missing"] += db.execute(f"UPDATE clips SET missing=? WHERE missing IS NULL AND {sql}",
                                   (time.time(), *args)).rowcount
    sql, args = under("path", d)
    db.execute(f"DELETE FROM dirs WHERE {sql}", args)


def apply(db, result, count):
    vol, d, mtime, files, subs, state = result
    if state == "error":  # keep every clip; NULL mtime makes the next quick pass retry
        db.execute("INSERT OR REPLACE INTO dirs VALUES(?,?,NULL)", (d, vol))
        count["failed"].append(d)
        return
    if state == "gone":
        return drop_tree(db, d, count)
    old = {r["name"]: r for r in db.execute("SELECT * FROM clips WHERE dir=?", (d,))}
    for name, (size, mt) in files.items():
        r = old.get(name)
        if r is None:
            db.execute("INSERT INTO clips(vol,dir,name,size,mtime,born) VALUES(?,?,?,?,?,?)",
                       (vol, d, name, size, mt, time.time()))
            count["added"] += 1
        elif (r["size"], r["mtime"]) != (size, mt) or r["missing"]:
            db.execute("UPDATE clips SET size=?, mtime=?, missing=NULL WHERE id=?", (size, mt, r["id"]))
    for name, r in old.items():
        if name not in files and not r["missing"]:
            db.execute("UPDATE clips SET missing=? WHERE id=?", (time.time(), r["id"]))
            count["missing"] += 1
    sql, args = under("path", d)
    for row in db.execute(f"SELECT path FROM dirs WHERE {sql}", args).fetchall():
        if row[0] != d and row[0].rsplit("/", 1)[0] == d and row[0] not in subs:
            drop_tree(db, row[0], count)
    db.execute("INSERT OR REPLACE INTO dirs VALUES(?,?,?)", (d, vol, mtime))


def follow_moves(db):
    """A unique match on name, size and time keeps the old ID, note and use count."""
    new = db.execute("SELECT * FROM clips WHERE born>? AND missing IS NULL AND note='' AND uses=0",
                     (time.time() - 86400,)).fetchall()
    seen = {}
    for n in new:
        seen.setdefault((n["name"], n["size"], n["mtime"]), []).append(n)
    for key, rows in seen.items():
        where = "name=? AND size=? AND mtime=?"
        gone = db.execute(f"SELECT id FROM clips WHERE {where} AND missing IS NOT NULL", key).fetchall()
        kept = db.execute(f"SELECT * FROM kept WHERE {where}", key).fetchall()
        if len(rows) != 1 or len(gone) + len(kept) != 1:
            continue  # never guess
        n = rows[0]
        db.execute("DELETE FROM clips WHERE id=?", (n["id"],))
        if gone:
            db.execute("UPDATE clips SET vol=?, dir=?, missing=NULL WHERE id=?",
                       (n["vol"], n["dir"], gone[0]["id"]))
        else:
            k = kept[0]
            db.execute("INSERT INTO clips(id,vol,dir,name,size,mtime,note,uses) VALUES(?,?,?,?,?,?,?,?)",
                       (k["id"], n["vol"], n["dir"], *key, k["note"], k["uses"]))
            db.execute("DELETE FROM kept WHERE id=?", (k["id"],))


def held_volumes(db):
    """Volumes with suspiciously many missing clips: keep them until an admin approves."""
    limit = float(os.environ.get("CLIPSTAGE_PRUNE_MAX_PERCENT", "5"))
    allowed = setting(db, "allow_prune").split(",")
    rows = db.execute("SELECT vol, COUNT(*), COUNT(missing) FROM clips GROUP BY vol")
    return {v: gone for v, total, gone in rows if v not in allowed and gone > max(20, total * limit / 100)}


def purge(db, held=()):
    """Delete missing clips; hold notes and use counts for 30 days in case they return."""
    db.execute("INSERT OR REPLACE INTO kept SELECT id,name,size,mtime,note,uses,? FROM clips "
               "WHERE missing IS NOT NULL AND (note<>'' OR uses>0)", (time.time(),))
    db.execute("DELETE FROM kept WHERE removed<?", (time.time() - 30 * 86400,))
    marks = ",".join("?" * len(held))
    return db.execute(f"DELETE FROM clips WHERE missing IS NOT NULL AND vol NOT IN ({marks})", list(held)).rowcount


def changed(row):
    try:
        return row["mtime"] is None or os.stat(row["path"]).st_mtime_ns != row["mtime"]
    except FileNotFoundError:
        return True
    except OSError:
        return False


def scan(db, roots, full=False, folder=None, daily=False, stop=lambda: False, progress=lambda **k: None):
    lock = sqlite3.connect(db.execute("PRAGMA database_list").fetchone()[2] + ".lock", timeout=1)
    try:
        lock.execute("BEGIN EXCLUSIVE")  # one run at a time; released even after a crash
    except sqlite3.OperationalError:
        lock.close()
        raise SystemExit("Another index run is in progress")
    started, count = time.time(), {"added": 0, "missing": 0, "purged": 0, "failed": []}
    try:
        live = {v: p for v, p in roots.items() if reachable(p)}
        for v in roots.keys() - live.keys():
            print(f"skipped {v}: not mounted or empty", flush=True)
        known = {r["path"]: r for r in db.execute("SELECT * FROM dirs") if r["vol"] in live}
        with ThreadPoolExecutor(THREADS) as pool:
            if folder:
                folder = folder.replace("\\", "/").rstrip("/")
                todo = [(v, folder) for v, p in live.items() if folder == p or folder.startswith(p + "/")]
                if not todo:
                    raise SystemExit("That folder is not inside a mounted volume")
                full = True
            elif full:
                todo = list(live.items())
            else:
                rows = list(known.values())
                todo = [(r["vol"], r["path"]) for r, c in zip(rows, pool.map(changed, rows)) if c]
                todo += [(v, p) for v, p in live.items() if p not in known]
                recent = db.execute("SELECT DISTINCT vol, dir FROM clips WHERE mtime>?", (started - 3600,))
                todo += [(r[0], r[1]) for r in recent if r[0] in live]
            todo = list(dict.fromkeys(todo))
            queued, pending, limit, done_count = {d for _, d in todo}, set(), THREADS, 0
            while todo or pending:
                if stop():
                    todo.clear()
                    daily = False          # never delete after a partial run
                    if not pending:
                        break
                while todo and len(pending) < limit:
                    pending.add(pool.submit(list_dir, *todo.pop()))
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for f in done:
                    res = f.result()
                    if not reachable(live[res[0]]):
                        count["failed"].append(res[1])
                        continue
                    # slow down when the NAS struggles, recover gradually
                    limit = max(2, limit // 2) if res[5] == "error" else min(THREADS, limit + 1)
                    with db:
                        apply(db, res, count)
                    for sub in res[4]:
                        if sub not in queued and (full or sub not in known):
                            queued.add(sub)
                            todo.append((res[0], sub))
                    done_count += 1
                    progress(folders=done_count, waiting=len(todo) + len(pending),
                             added=count["added"], failed=len(count["failed"]))
                    if done_count % 1000 == 0:
                        print(f"  {done_count} folders, {count['added']} new clips", flush=True)
        with db:
            follow_moves(db)
            if daily:
                count["purged"] = purge(db, held_volumes(db))
            db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?)",
                       (started, "daily" if daily else "folder" if folder else "full" if full else "quick",
                        time.time() - started, count["added"], count["missing"], count["purged"],
                        len(count["failed"]), "\n".join(count["failed"][:200])))
    finally:
        lock.close()
    print(f"done in {time.time() - started:.1f}s: {count['added']} added, {count['missing']} missing, "
          f"{count['purged']} deleted, {len(count['failed'])} folders failed", flush=True)


def search(db, roots, text, limit=50, order="c.mtime DESC"):
    """Words in any order, matching any part of the path or note."""
    words = text.split()
    if not words:
        return []
    long = [w for w in words if len(w) >= 3]
    where, args = ["c.missing IS NULL"], []
    if long:
        where.append("fts MATCH ?")
        args.append(" AND ".join('"' + w.replace('"', '""') + '"' for w in long))
    for w in (w for w in words if len(w) < 3):
        where.append("(fts.path LIKE ? OR fts.note LIKE ?)")
        args += [f"%{w}%"] * 2
    rows = db.execute(f"SELECT c.* FROM fts JOIN clips c ON c.id=fts.rowid WHERE {' AND '.join(where)} "
                      f"ORDER BY {order} LIMIT ?", (*args, limit)).fetchall()
    out = []
    for r in rows:
        path = f"{r['dir']}/{r['name']}"
        try:
            os.stat(path)
            out.append((r["id"], path))
        except FileNotFoundError:
            if reachable(roots.get(r["vol"], "")):
                with db:
                    db.execute("UPDATE clips SET missing=? WHERE id=?", (time.time(), r["id"]))
        except OSError:
            out.append((r["id"], path))  # NAS busy: cannot tell, so keep it
    return out


def service(db, roots, every):
    """Quick pass every few minutes; full pass and clean-up daily at the saved time."""
    if not setting(db, "last_daily"):
        setting(db, "last_daily", time.strftime("%Y-%m-%d"))
    while True:
        today = time.strftime("%Y-%m-%d")
        due = setting(db, "last_daily") != today and time.strftime("%H:%M") >= setting(db, "daily_time", default="00:00")
        try:
            scan(db, roots, full=due, daily=due)
            if due:
                setting(db, "last_daily", today)
        except (Exception, SystemExit) as e:
            print(f"run failed: {e}", flush=True)
        time.sleep(every * 60)


def main():
    ap = argparse.ArgumentParser(description=f"ClipStage {VERSION} indexer")
    ap.add_argument("command", choices=["quick", "full", "daily", "service", "set-time", "search", "history"])
    ap.add_argument("text", nargs="*")
    ap.add_argument("--db", default="clipstage_v1.db")
    ap.add_argument("--root", default="C:/Volumes" if os.name == "nt" else "/Volumes")
    ap.add_argument("--volumes", default=VOLUMES)
    ap.add_argument("--folder", help="index one folder and everything under it")
    ap.add_argument("--every", type=int, default=5, help="minutes between quick passes")
    a = ap.parse_args()
    base = a.root.replace("\\", "/").rstrip("/")
    roots = {v.strip(): f"{base}/{v.strip()}" for v in a.volumes.split(",") if v.strip()}
    db = connect(a.db)
    if a.command == "search":
        t = time.time()
        hits = search(db, roots, " ".join(a.text))
        for cid, path in hits:
            print(cid, path)
        print(f"{len(hits)} results in {time.time() - t:.2f}s")
    elif a.command == "set-time":
        if not a.text or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", a.text[0]):
            raise SystemExit("usage: set-time HH:MM")
        print("daily run at", setting(db, "daily_time", a.text[0]))
    elif a.command == "history":
        for r in db.execute("SELECT * FROM runs ORDER BY started DESC LIMIT 10"):
            print(time.strftime("%d %b %H:%M", time.localtime(r["started"])), r["kind"], f"{r['seconds']:.0f}s",
                  f"+{r['added']} missing {r['missing']} deleted {r['purged']} failed {r['failed']}")
    elif a.command == "service":
        service(db, roots, a.every)
    else:
        scan(db, roots, full=a.command != "quick", folder=a.folder, daily=a.command == "daily")


if __name__ == "__main__":
    main()
