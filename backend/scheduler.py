"""Index and thumbnail times, set from the Manage page. Runs inside the API, on Mac and Windows."""
import json, os, re, subprocess, threading, time
from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import FileResponse
import store
import licensing
from accounts import require_admin
from clipstage_config import BASE_DIR, IS_WINDOWS, detached_popen_kwargs

FILE = BASE_DIR / "schedule.json"
router = APIRouter()
_lock = threading.Lock()
_procs: dict = {}


PAUSE = BASE_DIR / "schedule.paused"


def load():
    d = {"index": {"on": True, "time": "00:00", "last": ""}, "thumbs": {"on": True, "time": "00:00", "last": ""},
         "quick": {"on": True, "every": 5}, "mount": {"on": True, "every": 5}}
    try:
        d.update(json.loads(FILE.read_text()))
    except (OSError, ValueError):
        pass
    return d


def save(s):
    FILE.write_text(json.dumps(s, indent=2))


def indexing():
    try:
        s = json.loads((BASE_DIR / "index_status.json").read_text())
        return s.get("state") == "running" and time.time() - s.get("updated_at", 0) < 600
    except (OSError, ValueError):
        return False


def start(job, extra=(), trigger="scheduled"):
    import sys
    if job == "thumbs":
        cmd = [sys.executable, str(BASE_DIR / "backend" / "generate_thumbs.py"), "--limit",
               os.environ.get("CLIPSTAGE_THUMBS_LIMIT", "5000")]
    else:
        cmd = [sys.executable, str(BASE_DIR / "backend" / "indexer.py")] + (["--full", "--daily"] if job == "index" else [])
    cmd += list(extra)
    if job != "thumbs" and not IS_WINDOWS:
        try:
            with open(BASE_DIR / "indexer.log", "ab") as out:
                subprocess.run(["bash", "-c", ". ./mac/clipstage_env.sh && mount_volumes"],
                               cwd=str(BASE_DIR), stdout=out, stderr=out, timeout=60)
        except subprocess.TimeoutExpired:
            print("[scheduler] mounting volumes timed out", flush=True)
    logs = BASE_DIR / "logs"
    logs.mkdir(exist_ok=True)
    for old in sorted(logs.glob("*.log"))[:-400]:
        old.unlink(missing_ok=True)
    name = f"{time.strftime('%Y%m%d-%H%M%S')}-{job}.log"
    began = time.time()
    with open(logs / name, "ab") as log:
        proc = _procs[job] = subprocess.Popen(
            cmd, cwd=str(BASE_DIR), stdout=log, stderr=log, **detached_popen_kwargs(),
            env={**os.environ, "CLIPSTAGE_THUMBS": "0", "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1",
                 "CLIPSTAGE_TRIGGER": trigger, "CLIPSTAGE_RUNLOG": name})

    def record():   # thumbnails, and index runs that died before writing their own history line
        code = proc.wait()
        f = BASE_DIR / "run_history.jsonl"
        if job == "thumbs" or (code and name not in (f.read_text() if f.exists() else "")):
            with open(f, "a") as h:
                h.write(json.dumps({"started": began, "kind": job, "target": "all", "trigger": trigger,
                                    "state": "error" if code else "done", "log": name,
                                    "total": round(time.time() - began, 1)}) + "\n")
    threading.Thread(target=record, daemon=True).start()


def tick():
    with _lock:
        if PAUSE.exists() or not licensing.has("schedule"):
            return
        s, today, now = load(), time.strftime("%Y-%m-%d"), time.strftime("%H:%M")
        for job in ("index", "thumbs"):
            j = s[job]
            busy = indexing() or any(p.poll() is None for p in _procs.values())
            if j["on"] and j["last"] != today and now >= j["time"] and not busy:
                start(job)
                j["last"] = today
                save(s)


def quick():
    with _lock:
        if licensing.has("schedule") and not (PAUSE.exists() or indexing() or any(p.poll() is None for p in _procs.values())):
            start("quick", trigger="auto")


def mount():
    if IS_WINDOWS:
        return
    with open(BASE_DIR / "mount.log", "wb") as out:
        code = subprocess.run(["bash", "-c", ". ./mac/clipstage_env.sh && mount_volumes"], cwd=str(BASE_DIR),
                              stdout=out, stderr=out, timeout=60).returncode
    if code:
        from indexer import alert
        alert("Mounting NAS volumes failed - see mount.log")


def run():
    last = {"quick": time.time(), "mount": 0}   # no quick pass at boot
    while True:
        try:
            s = load()
            for name, fn in (("mount", mount), ("quick", quick)):
                if s[name]["on"] and not PAUSE.exists() and time.time() - last[name] >= s[name]["every"] * 60:
                    last[name] = time.time()
                    fn()
            tick()
        except Exception as e:
            print(f"[scheduler] {e}", flush=True)
        time.sleep(20)


def begin():
    with _lock:
        if not FILE.exists():   # first start: do not run a job whose time already passed today
            s = load()
            for j in (s["index"], s["thumbs"]):
                if j["time"] <= time.strftime("%H:%M"):
                    j["last"] = time.strftime("%Y-%m-%d")
            save(s)
    threading.Thread(target=run, daemon=True).start()


@router.get("/manage")
def page():
    return FileResponse(BASE_DIR / "frontend" / "manage.html")


def view():
    s, today, now = load(), time.strftime("%Y-%m-%d"), time.strftime("%H:%M")
    tomorrow = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400))
    for j in (s["index"], s["thumbs"]):
        j["next"] = ("off" if not j["on"] else f"{tomorrow} {j['time']}" if j["last"] == today
                     else f"{today} {j['time']}" if now < j["time"] else "due now, waiting for the current job")
        if PAUSE.exists():
            j["next"] = "paused"
    s["paused"] = PAUSE.exists()
    return s


@router.get("/admin/schedule")
def get_schedule(admin=Depends(require_admin)):
    return view()


@router.post("/admin/schedule")
def set_schedule(payload: dict = Body(...), admin=Depends(require_admin)):
    with _lock:
        s = load()
        for job in ("index", "thumbs"):
            new = payload.get(job) or {}
            t = str(new.get("time", s[job]["time"]))
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
                raise HTTPException(422, "Time must be HH:MM")
            if t != s[job]["time"]:   # later today runs today; an earlier time starts tomorrow
                s[job]["last"] = time.strftime("%Y-%m-%d") if t <= time.strftime("%H:%M") else ""
            s[job].update(time=t, on=bool(new.get("on", s[job]["on"])))
        for job in ("quick", "mount"):
            new = payload.get(job) or {}
            every = str(new.get("every", s[job]["every"]))
            if not every.isdigit() or not 1 <= int(every) <= 1440:
                raise HTTPException(422, "Minutes must be 1 to 1440")
            s[job] = {"on": bool(new.get("on", s[job]["on"])), "every": int(every)}
        save(s)
    store.audit(admin.email, "schedule", json.dumps(payload)[:300])
    return s


def busy():
    return indexing() or any(p.poll() is None for p in _procs.values())


@router.post("/admin/run")
def run_now(payload: dict = Body(...), admin=Depends(require_admin)):
    from clipstage_config import SCAN_VOLUMES
    volumes, folder = [str(v) for v in payload.get("volumes") or []], str(payload.get("folder", "")).strip()
    if any(v not in SCAN_VOLUMES for v in volumes):
        raise HTTPException(422, "Unknown volume")
    extra = ["--folder", folder] if folder else ["--only", ",".join(volumes)] if volumes else []
    with _lock:
        if busy():
            raise HTTPException(409, "A job is already running")
        start("full", ["--full", *extra], "manual")
    store.audit(admin.email, "index-run", folder or ",".join(volumes) or "all")
    return {"ok": True}


@router.post("/admin/stop")
def stop_now(payload: dict = Body(default={}), admin=Depends(require_admin)):
    """Stops running jobs only; the app keeps serving. pause=True also holds every schedule."""
    from clipstage_config import INDEX_STOP_FILE
    if payload.get("pause"):
        PAUSE.touch()
    elif not busy():
        raise HTTPException(409, "No job is running")
    INDEX_STOP_FILE.touch()
    running = [(k, p) for k, p in _procs.items() if p.poll() is None]

    def force():
        try:                       # a run started by the scheduler service
            first = json.loads((BASE_DIR / "index_status.json").read_text())
            time.sleep(30)
            now = json.loads((BASE_DIR / "index_status.json").read_text())
            if now["state"] == "running" and now["pid"] == first["pid"]:
                os.kill(now["pid"], 9)
        except (OSError, ValueError, KeyError):
            pass
        for k, p in running:
            try:
                p.wait(1 if k == "thumbs" else 30)
            except subprocess.TimeoutExpired:
                p.kill()
    threading.Thread(target=force, daemon=True).start()
    store.audit(admin.email, "index-stop", "paused" if payload.get("pause") else "")
    return {"ok": True}


@router.post("/admin/resume")
def resume(admin=Depends(require_admin)):
    PAUSE.unlink(missing_ok=True)
    return {"ok": True}


@router.post("/admin/approve-prune")
def approve(payload: dict = Body(...), admin=Depends(require_admin)):
    import catalog
    volume = str(payload.get("volume", ""))
    db = catalog.connect(str(BASE_DIR / "catalog.db"))
    catalog.setting(db, "allow_prune", volume)
    store.audit(admin.email, "approve-prune", volume)
    return {"ok": True}


@router.get("/admin/preview-cleanup")
def preview(admin=Depends(require_admin)):
    """Dry run: what the next daily run would remove. Changes nothing."""
    import catalog
    db = catalog.connect(str(BASE_DIR / "catalog.db"))
    held = catalog.held_volumes(db)
    rows = db.execute("SELECT vol, COUNT(*) FROM clips WHERE missing IS NOT NULL GROUP BY vol").fetchall()
    return {"items": [{"volume": r[0], "missing": r[1], "held": r[0] in held} for r in rows]}


@router.get("/admin/health-summary")
def health(admin=Depends(require_admin)):
    import shutil, catalog
    from clipstage_config import SCAN_VOLUMES, VOLUMES_ROOT
    beat = BASE_DIR / "engine.heartbeat"
    db = catalog.connect(str(BASE_DIR / "catalog.db"))
    return {"scheduler": beat.exists() and time.time() - beat.stat().st_mtime < 180,
            "clips": db.execute("SELECT COUNT(*) FROM clips WHERE missing IS NULL").fetchone()[0],
            "disk_free_gb": round(shutil.disk_usage(BASE_DIR).free / 1e9, 1),
            "ffmpeg": bool(shutil.which("ffmpeg")),
            "volumes": {v: catalog.reachable(VOLUMES_ROOT / v) for v in SCAN_VOLUMES}}


@router.get("/admin/activity")
def activity(log: str = "indexer", auto: int = 0, admin=Depends(require_admin)):
    from clipstage_config import SCAN_VOLUMES

    def tail(name, size=30000):
        try:
            with open(BASE_DIR / name, "rb") as f:
                f.seek(max(0, f.seek(0, 2) - size))
                return f.read().decode("utf-8", "replace")
        except OSError:
            return ""
    try:
        now = json.loads((BASE_DIR / "index_status.json").read_text())
    except (OSError, ValueError):
        now = {}
    runs = []
    for line in tail("run_history.jsonl", 200000).splitlines()[::-1]:
        try:
            r = json.loads(line)
            if auto or r.get("trigger") != "auto":
                runs.append(r)
        except ValueError:
            pass
    return {"running": busy(), "now": now, "runs": runs[:50], "schedule": view(), "alerts": tail("alerts.jsonl", 4000).splitlines()[-8:], "volumes": SCAN_VOLUMES,
            "log": tail("logs/" + log if re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-z]+\.log", log)
                        else "api.log" if log == "api" else "indexer.log")}
