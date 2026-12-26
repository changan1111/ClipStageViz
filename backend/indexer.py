"""ClipStage 1.0.0: scan with the new catalogue, then update the search index the screens use."""
import sqlite3
import json, os, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
import store, catalog, licensing
from clipstage_config import INDEX_STOP_FILE, BASE_DIR, SCAN_VOLUMES, VOLUMES_ROOT, clip_uid
from search_backend import get_backend, USER_FIELDS
from media import get_duration

STATUS = BASE_DIR / "index_status.json"


PROGRESS = {}
SCOPE = {}
HISTORY = BASE_DIR / "run_history.jsonl"


def status(state, message=""):
    STATUS.write_text(json.dumps({"state": state, "pid": os.getpid(), "updated_at": time.time(),
                                  "message": message, "progress": PROGRESS, **SCOPE}))


def alert(text):
    print("WARNING: " + text, flush=True)
    log = BASE_DIR / "alerts.jsonl"
    seen = log.read_text(encoding="utf-8").splitlines()[-200:] if log.exists() else []
    if any(json.loads(x)["text"] == text and time.time() - json.loads(x)["at"] < 86400 for x in seen):
        return
    with open(BASE_DIR / "alerts.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": time.time(), "text": text}) + "\n")
    if sys.platform == "darwin":
        import subprocess
        subprocess.run(["osascript", "-e", f"display notification {json.dumps(text)} with title \"ClipStage\""],
                       capture_output=True)


def snapshot():
    """Nightly copy of the catalogue and search databases (last one kept)."""
    import sqlite3
    out = BASE_DIR / "backups" / "index"
    out.mkdir(parents=True, exist_ok=True)
    for f in BASE_DIR.glob("*.db"):
        if f.name != "clipstage.db":
            src, dst = sqlite3.connect(f), sqlite3.connect(out / f.name)
            src.backup(dst)
            src.close()
            dst.close()


def healthy(path):
    import sqlite3
    try:
        c = sqlite3.connect(path)
        ok = c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        c.close()
        return ok
    except sqlite3.Error:
        return False


def sync(db):
    """Copy catalogue changes into the search index; notes follow moved files."""
    db.execute("CREATE TABLE IF NOT EXISTS synced(cid INTEGER PRIMARY KEY, uid TEXT, size INTEGER, mtime INTEGER)")
    backend = get_backend(120)
    backend.setup()
    old = {r["cid"]: r for r in db.execute("SELECT * FROM synced")}
    user, docs, rows, gone, live = store.all_user_rows(), [], [], [], set()
    meta = store._conn()
    for c in db.execute("SELECT * FROM clips WHERE missing IS NULL"):
        path = f"{c['dir']}/{c['name']}"
        uid, prev = clip_uid(path), old.get(c["id"])
        live.add(c["id"])
        if prev and (prev["uid"], prev["size"], prev["mtime"]) == (uid, c["size"], c["mtime"]):
            continue
        if prev and prev["uid"] != uid:      # moved or renamed
            with meta:
                meta.execute("UPDATE OR REPLACE clip_meta SET clip_id=?, path=? WHERE clip_id=?",
                             (uid, path, prev["uid"]))
            user = store.all_user_rows()
            gone.append(prev["uid"])
        rel = c["dir"][len(f"{VOLUMES_ROOT.as_posix()}/{c['vol']}"):].strip("/")
        top = rel.split("/")[0] if rel else c["vol"]
        doc = {"id": uid, "filename": c["name"], "path": path, "size_mb": round(c["size"] / 1048576, 2),
               "date": time.strftime("%Y-%m-%d", time.localtime(c["mtime"])), "category": top,
               "volume": c["vol"], "folder": top, "ext": os.path.splitext(c["name"])[1][1:].upper(),
               "duration": "", "probed": False}
        u = user.get(uid) or {}
        doc.update({k: u[k] for k in USER_FIELDS if u.get(k)})
        doc.update(use_count=int(u.get("use_count") or 0), hidden=bool(u.get("hidden")))
        docs.append(doc)
        rows.append((c["id"], uid, c["size"], c["mtime"]))
    held = catalog.held_volumes(db)
    keep = {r[0] for r in db.execute("SELECT id, vol FROM clips") if r[1] in held}
    stale = [cid for cid in old if cid not in live and cid not in keep]
    gone += [old[cid]["uid"] for cid in stale]
    backend.delete_ids(gone)
    for i in range(0, len(docs), 500):
        if backend.upsert(docs[i:i + 500]):
            raise RuntimeError("search index write failed")
        with db:
            db.executemany("INSERT OR REPLACE INTO synced VALUES(?,?,?,?)", rows[i:i + 500])
    with db:
        db.executemany("DELETE FROM synced WHERE cid=?", [(cid,) for cid in stale])
    PROGRESS.update(phase="reading durations")
    # also pick up clips an earlier run added but never reached (stopped, restarted or crashed)
    queued = {d["id"] for d in docs}
    idx = sqlite3.connect(str(backend.path), timeout=60)
    try:
        docs += [{"id": i, "path": p} for i, p in idx.execute(
            "SELECT id, path FROM docs WHERE duration='' AND probed=0") if i not in queued]
    finally:
        idx.close()
    probe_start = time.time()
    # durations last, so clips are already searchable; a limited batch per run
    def probe(d):
        duration, definitive = get_duration(d["path"])
        return {"id": d["id"], "duration": duration, "probed": definitive}
    top = max(1, int(os.environ.get("CLIPSTAGE_PROBE_THREADS") or 8))
    workers, n = top, 0
    while n < len(docs) and not INDEX_STOP_FILE.exists():
        batch = docs[n:n + 200]
        with ThreadPoolExecutor(workers) as pool:
            results = list(pool.map(probe, batch))
        found = [p for p in results if p["duration"]]
        read = [p for p in results if p["probed"]]      # unreadable ones too, so they aren't retried
        if read:
            backend.update_many(read)
        n += len(batch)
        workers = max(1, workers // 2) if len(found) < len(batch) * 0.7 else min(top, workers + 1)
        PROGRESS.update(probed=n, to_probe=len(docs), workers=workers)
    return time.time() - probe_start


def main():
    if not licensing.features():
        sys.exit("ClipStage is not activated")
    a = sys.argv
    only = [v for i, x in enumerate(a) if x == "--only" and i + 1 < len(a) for v in a[i + 1].split(",")]
    folder = a[a.index("--folder") + 1] if "--folder" in a else None
    roots = {v: f"{VOLUMES_ROOT.as_posix()}/{v}" for v in SCAN_VOLUMES if not only or v in only}
    SCOPE.update(scope=f"folder {folder}" if folder else ", ".join(roots) if only else "All volumes",
                 volumes=list(roots))
    db = catalog.connect(str(BASE_DIR / "catalog.db"))
    INDEX_STOP_FILE.unlink(missing_ok=True)
    finished = threading.Event()

    def beat():
        while not finished.is_set():
            status("running")
            finished.wait(10)
    t = threading.Thread(target=beat, daemon=True)
    t.start()
    state, message = "error", ""
    started, times = time.time(), {}
    PROGRESS.update(phase="scanning", started=started)
    try:
        catalog.scan(db, roots, full="--full" in a or "--prune" in a, folder=folder, daily="--daily" in a, stop=INDEX_STOP_FILE.exists, progress=PROGRESS.update)
        times["scan"] = time.time() - started
        PROGRESS.update(phase="updating search")
        mark = time.time()
        times["durations"] = sync(db)
        times["search"] = time.time() - mark - times["durations"]
        if "--daily" in a:
            import subprocess
            if subprocess.run([sys.executable, str(BASE_DIR / "backend" / "backup_db.py")]).returncode:
                alert("clipstage.db backup failed")
            try:
                snapshot()
            except Exception as e:
                alert(f"Index snapshot failed: {e}")
            catalog.setting(db, "allow_prune", "")
            for f in [*BASE_DIR.glob("*.db"), *(BASE_DIR / "backups").rglob("*.db")]:
                if not healthy(f):
                    alert(f"Database check failed: {f.name}")
        for v, gone in catalog.held_volumes(db).items():
            alert(f"{v}: {gone} clips look missing, more than the safety limit. Not removed. Check the NAS.")
        for v, p in roots.items():
            if not catalog.reachable(p):
                alert(f"{v} is not mounted or is empty")
        if PROGRESS.get("failed"):
            alert(f"{PROGRESS['failed']} folders could not be read")
        state = "stopped" if INDEX_STOP_FILE.exists() else "done"
    except BaseException as e:
        message = str(e)
        alert("Index failed: " + message)
        raise
    finally:
        finished.set()
        t.join()
        status(state, message)
        kind = "daily" if "--daily" in a else "folder" if folder else "full" if "--full" in a or "--prune" in a else "quick"
        row = {"trigger": os.environ.get("CLIPSTAGE_TRIGGER", "manual"),
               "log": os.environ.get("CLIPSTAGE_RUNLOG", ""), "started": started, "kind": kind, "target": folder or ",".join(only) or "all", "state": state,
               "total": round(time.time() - started, 1), **{k: round(v, 1) for k, v in times.items()},
               "added": PROGRESS.get("added", 0), "failed": PROGRESS.get("failed", 0), "message": message}
        old = HISTORY.read_text().splitlines() if HISTORY.exists() else []
        quick = [x for x in old if '"trigger": "auto"' in x][-300:]
        keep = set(quick + [x for x in old if '"trigger": "auto"' not in x][-500:])
        old = [x for x in old if x in keep]
        HISTORY.write_text("\n".join(old + [json.dumps(row)]) + "\n")
        print(time.strftime("%Y-%m-%d %H:%M:%S"), json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
