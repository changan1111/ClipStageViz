"""Archive actions: verified copy, approvals, delete, merge, storage, report."""
import csv, datetime as dt, hashlib, io, json, os, queue, shutil, sqlite3, subprocess, threading, time
from pathlib import Path
from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import Response, StreamingResponse
from accounts import Who, get_who
from fastapi.responses import FileResponse
from clipstage_config import FFMPEG, THUMB_DIR
import archive_preview as ap

router = APIRouter(prefix="/api/archive")
env = os.getenv
def root(k): return Path(env(f"CLIPSTAGE_ARCHIVE_{k}", f"/Volumes/{k}"))
Q, LOCK = queue.Queue(), threading.RLock()

def db(sql, *a):
    with LOCK:
        c = sqlite3.connect(env("CLIPSTAGE_ARCHIVE_DB", str(Path(__file__).parent / "archive.db")))
        c.row_factory = sqlite3.Row
        c.execute("CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY,kind,area,src,story,type,status,stamp,due,note)")
        c.execute("CREATE TABLE IF NOT EXISTS log(at,who,action,src,dst)")
        with c: cur = c.execute(sql, a); out = [dict(r) for r in cur.fetchall()] or cur.lastrowid
        c.close(); return out

def rows(sql, *a): r = db(sql, *a); return r if isinstance(r, list) else []
def log(who, action, src, dst=""): db("INSERT INTO log VALUES(?,?,?,?,?)", dt.datetime.now().isoformat(" ", "seconds"), who, action, str(src), str(dst))

def inside(area, rel):
    base = root(area).resolve(); p = (base / rel).resolve()
    if base not in p.parents or not p.is_file(): raise HTTPException(422, f"File not found in {area}: {rel}")
    return p

def stamp(p): s = p.stat(); return f"{s.st_size}:{s.st_mtime_ns}"

NOW, BATCH = {}, {}  # live progress, kept in memory
TRIES = {}  # job id -> automatic retries used

def already_copied(i, src):
    db("CREATE TABLE IF NOT EXISTS copies(job INTEGER PRIMARY KEY,stamp,dst)")
    for r in rows("SELECT * FROM copies WHERE job=?", i):
        dst = Path(r["dst"])
        if r["stamp"] == stamp(src) and dst.is_file() and dst.stat().st_size == src.stat().st_size:
            step("Checking original", src.stat().st_size); a = digest(src)
            step("Checking copy", src.stat().st_size)
            if digest(dst) == a: return dst

def retry_later(i, who, j, error):
    """Network and disk errors get up to 3 automatic tries. Changed files do not."""
    n = TRIES.get(i, 0) + 1
    if "changed" in str(error) or n > 3: return False
    TRIES[i] = n
    wait = float(env("CLIPSTAGE_ARCHIVE_RETRY_SECONDS", "180"))
    db("UPDATE jobs SET status='queued',note=? WHERE id=?", f"Retry {n} of 3 after: {error}", i)
    log(who, f"will retry ({n} of 3): {error}", j["src"])
    def again():
        if rows("SELECT 1 FROM jobs WHERE id=? AND status='queued'", i): enqueue(i, who)
    t = threading.Timer(wait, again); t.daemon = True; t.start()
    return True

def step(name, size):
    NOW.update(step=name, size=size, done=0)

def advance(n):
    NOW["done"] = NOW.get("done", 0) + n
    BATCH["work"] = BATCH.get("work", 0) + n

def digest(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while b := f.read(8 << 20): h.update(b); advance(len(b))
    return h.hexdigest()

def copy_bytes(src, dst):
    with open(src, "rb") as a, open(dst, "wb") as b:
        while x := a.read(8 << 20): b.write(x); advance(len(x))

def enqueue(i, who):
    j = rows("SELECT kind,stamp FROM jobs WHERE id=?", i)[0]
    if j["kind"] in ("archive", "copy"):
        with LOCK:
            if BATCH.get("done_n", 0) >= BATCH.get("n", 0): BATCH.clear()  # last batch finished
            for k, v in (("n", 1), ("total", int(j["stamp"].split(":")[0]))): BATCH[k] = BATCH.get(k, 0) + v
    Q.put((i, who))

def free(name):
    p, n = root("EDIT") / name, 1
    while p.exists():
        n += 1; p = root("EDIT") / f"{Path(name).stem}_{n:02d}{Path(name).suffix}"
    return p

def copy_verified(src, name):
    if not root("EDIT").is_dir(): raise OSError("EDIT is not mounted")
    before = stamp(src)
    part = root("EDIT") / f".{os.urandom(6).hex()}.part"
    try:
        size = src.stat().st_size
        step("Copying", size); copy_bytes(src, part)
        with open(part, "rb+") as f: os.fsync(f.fileno())
        step("Checking original", size); first = digest(src)
        step("Checking copy", size); second = digest(part)
        if first != second or stamp(src) != before: raise OSError("Copy does not match the source")
        with LOCK:
            dst = free(name); part.rename(dst)
        return dst
    finally:
        part.unlink(missing_ok=True)

def add(kind, area, src, story="", type="FILE", status="pending", due=""):
    if rows("SELECT 1 FROM jobs WHERE area=? AND src=? AND status IN('pending','queued','failed','waiting')", area, src): return
    return db("INSERT INTO jobs(kind,area,src,story,type,status,stamp,due,note) VALUES(?,?,?,?,?,?,?,?,'')",
              kind, area, src, story, type, status, stamp(inside(area, src)), due)

def queue_job(i, who):
    TRIES.pop(i, None)
    j = rows("SELECT * FROM jobs WHERE id=?", i)[0]
    if j["kind"] in ("archive", "copy") and j["status"] == "failed":
        try: db("UPDATE jobs SET stamp=? WHERE id=?", stamp(inside(j["area"], j["src"])), i)  # copy the file as it is now
        except (HTTPException, OSError): pass
    db("UPDATE jobs SET status='queued',note='' WHERE id=?", i); enqueue(i, who)

def run(i, who):
    j = rows("SELECT * FROM jobs WHERE id=?", i)[0]
    copying = j["kind"] in ("archive", "copy")
    if copying:
        BATCH.setdefault("started", time.time())
        NOW.update(file=j["src"], step="Starting", size=0, done=0)
    try:
        src = inside(j["area"], j["src"])
        if stamp(src) != j["stamp"]: raise OSError("File changed after it was listed")
        if j["kind"] in ("delete", "ingest"):
            src.unlink(); log(who, "deleted", src)
        else:
            name = src.name
            if j["type"]: name = ap.free_name(j["story"], src.suffix, set()).replace("FILE_", j["type"] + "_", 1)
            dst = already_copied(i, src)
            if dst: log(who, "reused verified copy", src, dst)
            else:
                dst = copy_verified(src, name); log(who, "copied and verified", src, dst)
                db("CREATE TABLE IF NOT EXISTS copies(job INTEGER PRIMARY KEY,stamp,dst)")
                db("INSERT OR REPLACE INTO copies VALUES(?,?,?)", i, j["stamp"], str(dst))
            if j["kind"] == "archive":
                if env("CLIPSTAGE_ARCHIVE_REMOVE", "off") == "on": src.unlink(); log(who, "removed original", src, dst)
                else: log(who, "original kept (removal is off)", src, dst)
        db("UPDATE jobs SET status='done' WHERE id=?", i)
    except Exception as e:
        if copying and retry_later(i, who, j, e): return
        db("UPDATE jobs SET status='failed',note=? WHERE id=?", str(e), i); log(who, f"failed: {e}", j["src"])
        if copying: BATCH["failed"] = BATCH.get("failed", 0) + 1
    finally:
        if copying:
            BATCH["done_n"] = BATCH.get("done_n", 0) + 1
            BATCH["done"] = BATCH.get("done", 0) + int(j["stamp"].split(":")[0])
            NOW.clear()

def copied(rel):
    return bool(rows("SELECT 1 FROM jobs WHERE kind='archive' AND area='PLAYOUT' AND src=? AND status='done' AND stamp=?", rel, stamp(inside("PLAYOUT", rel))))

def read_blaze():
    days = [dt.date.today() - dt.timedelta(n) for n in range(int(env("CLIPSTAGE_ARCHIVE_DAYS", "2")))]
    b = ap.Blaze(); return [c for d in days for c in b.clips(d)]

def save(found, who):
    db("CREATE TABLE IF NOT EXISTS info(file PRIMARY KEY,story,aired,why)")
    db("DELETE FROM info")  # only the latest result is listed
    for k in ("archive", "delete", "review"):
        for x in found[k]: db("INSERT OR REPLACE INTO info VALUES(?,?,?,?)", x["file"], x["story"], x["aired"], x.get("why", ""))
    for x in found["archive"]:
        if copied(x["file"]): continue
        i = add("archive", "PLAYOUT", x["file"], x["story"])
        if i and env("CLIPSTAGE_ARCHIVE_AUTO", "off") == "on": queue_job(i, "auto")
    for x in found["delete"]: add("delete", "PLAYOUT", x["file"], x["story"])
    log(who, "scan", "PLAYOUT"); ap.log("SCAN finished"); return found["review"]

def scan(who):  # all stages in one go: the nightly run
    clips = read_blaze()
    ap.log(f"SCAN Blaze done, {len(clips)} clips. Now reading {root('PLAYOUT')}")
    return save(ap.build(clips, root("PLAYOUT"), root("EDIT"), dt.datetime.now(dt.timezone.utc), list_media(root("PLAYOUT")), True), who)

STAGE, BUSY = {}, threading.Lock()  # results of stages 1 and 2, kept until the API restarts

SEEN = {}  # live count for stage 2

def list_media(top):
    found, said = [], time.time()
    SEEN.update(files=0, folders=0)
    def fail(e): ap.log(f"STAGE 2 cannot read a folder: {e}")
    for n, (folder, _, names) in enumerate(os.walk(top, onerror=fail), 1):
        found += [Path(folder, x) for x in names if not x.startswith(".") and Path(x).suffix.lower() in ap.MEDIA]
        SEEN.update(files=len(found), folders=n)
        if time.time() - said > 5:
            said = time.time(); ap.log(f"STAGE 2 so far: {n} folders, {len(found)} media files, now in {folder}")
    return sorted(found)

def stage(n, who):
    t0 = time.time()
    if n == 1:
        STAGE.clear(); STAGE["clips"] = read_blaze()
        unique = len({ap.key(ap.DEL.sub(" ", c["clip"])) for c in STAGE["clips"] if c["clip"].strip()})
        text = f"{unique} unique clips ({len(STAGE['clips'])} rundown entries) read from Blaze"
    elif n == 2:
        p = root("PLAYOUT")
        if not p.is_dir(): raise OSError(f"{p} is not mounted")
        STAGE["files"] = list_media(p)
        text = f"{len(STAGE['files'])} media files found in {p}"
    else:
        if "clips" not in STAGE or "files" not in STAGE: raise ValueError("Run stage 1 and stage 2 first")
        found = ap.build(STAGE["clips"], root("PLAYOUT"), root("EDIT"), dt.datetime.now(dt.timezone.utc), STAGE["files"], True)
        save(found, who)
        matched = sum(map(len, found.values()))
        text = f"{matched} files matched a clip: {len(found['archive'])} to archive, {len(found['delete'])} to delete, {len(found['review'])} held back; {len(STAGE['files']) - matched} files not in these rundowns"
    text += f" ({time.time() - t0:.0f}s)"
    ap.log(f"STAGE {n}: {text}"); return text

def may_copy(now=None):
    w = env("CLIPSTAGE_ARCHIVE_WINDOW", "").strip()  # e.g. 22:00-06:00, empty = any time
    if not w: return True
    a, b = (x.strip().zfill(5) for x in w.split("-"))
    t = (now or dt.datetime.now()).strftime("%H:%M")
    return a <= t < b if a < b else t >= a or t < b

def worker():
    held = set()
    while True:
        i, who = Q.get()
        try:
            j = rows("SELECT kind FROM jobs WHERE id=?", i)[0]
            if j["kind"] in ("archive", "copy") and not may_copy():
                Q.put((i, who)); held.add(i)
                if len(held) >= Q.qsize(): time.sleep(30); held.clear()
                continue
            run(i, who)
        except Exception as e: log(who, f"failed: {e}", f"job {i}")

def nightly():
    last = None
    while True:
        now = dt.datetime.now()
        if now.strftime("%H:%M") >= env("CLIPSTAGE_ARCHIVE_TIME", "23:00") and last != now.date():
            last = now.date()
            try: scan("nightly")
            except Exception as e: log("nightly", f"failed: {e}", "scan")
        time.sleep(60)

def start():
    if env("CLIPSTAGE_ARCHIVE_WINDOW", "").strip():  # copies held for the night survive a restart
        for j in rows("SELECT id FROM jobs WHERE status='queued' AND kind IN('archive','copy')"): enqueue(j["id"], "resumed")
        db("UPDATE jobs SET status='pending',note='Interrupted, approve again' WHERE status='queued' AND kind NOT IN('archive','copy')")
    else:
        db("UPDATE jobs SET status='pending',note='Interrupted, approve again' WHERE status='queued'")
    for f in (worker, nightly): threading.Thread(target=f, daemon=True).start()

def hod(who):
    names = [x.strip().lower() for x in env("CLIPSTAGE_ARCHIVE_HODS", "").split(",") if x.strip()]
    return who.email.lower() in names if names else who.is_admin

def files(area): return sorted((p for p in root(area).rglob("*") if p.suffix.lower() in ap.MEDIA and not p.name.startswith(".") and p.is_file()), key=lambda p: p.stat().st_mtime)

@router.get("/state")
def state(who: Who = Depends(get_who), ingest: int = 0):
    ap.log("PAGE building the file list"); t0 = time.time()
    disks = []
    for v in ("INGEST", "PLAYOUT", "EDIT", "EDIT2"):
        if root(v).is_dir():
            u = shutil.disk_usage(root(v)); pc = round(100 * u.used / u.total)
            disks.append({"name": v, "percent": pc, "warn": max([t for t in (70, 80, 90) if pc >= t], default=0)})
    db("CREATE TABLE IF NOT EXISTS info(file PRIMARY KEY,story,aired,why)")
    info = {r["file"]: r for r in rows("SELECT * FROM info")}
    jobs = rows("SELECT * FROM jobs ORDER BY id DESC")
    latest = {(j["area"], j["src"]): j for j in reversed(jobs)}
    def item(area, p):
        rel = str(p.relative_to(root(area))); j = latest.get((area, rel), {})
        x = info.get(rel, {}) if area == "PLAYOUT" else {}
        return {"modified": dt.date.fromtimestamp(p.stat().st_mtime).isoformat(), "file": rel, "gb": round(p.stat().st_size / 1e9, 3), "story": x.get("story") or j.get("story") or "",
                "aired": x.get("aired", ""), "why": x.get("why", ""), "id": j.get("id"), "kind": j.get("kind", ""),
                "status": j.get("status", ""), "due": j.get("due", ""), "note": j.get("note", ""),
                "name": ap.free_name(x.get("story") or j.get("story") or p.stem, p.suffix, set()) if area == "PLAYOUT" else p.name}
    out = {"hod": hod(who), "disks": disks, "today": dt.date.today().isoformat(), "window": env("CLIPSTAGE_ARCHIVE_WINDOW", ""),
            "playout": [item("PLAYOUT", p) for p in sorted((root("PLAYOUT") / r for r in set(info) | {j["src"] for j in jobs if j["area"] == "PLAYOUT"}), key=str) if p.is_file()],
            "ingest": [item("INGEST", p) for p in (files("INGEST") if ingest else
                       sorted((root("INGEST") / j["src"] for j in {j["src"]: j for j in jobs if j["area"] == "INGEST"}.values()), key=str)) if p.is_file()],
            "log": rows("SELECT * FROM log ORDER BY rowid DESC LIMIT 5000")}
    ap.log(f"PAGE ready: {len(out['playout'])} PLAYOUT and {len(out['ingest'])} INGEST files in {time.time() - t0:.0f}s")
    return out

@router.post("/scan")
def do_scan(who: Who = Depends(get_who)):
    try: return {"review": scan(who.email)}
    except Exception as e:
        ap.log(f"SCAN FAILED: {e}"); raise HTTPException(502, str(e))

@router.get("/stage-progress")
def stage_progress(who: Who = Depends(get_who)): return SEEN

@router.post("/stage/{n}")
def do_stage(n: int, who: Who = Depends(get_who)):
    if n not in (1, 2, 3): raise HTTPException(404, "Unknown stage")
    if not BUSY.acquire(blocking=False): raise HTTPException(409, "A stage is still running. Wait for it to finish.")
    try:
        ap.log(f"STAGE {n} started")
        return {"text": stage(n, who.email)}
    except Exception as e:
        ap.log(f"STAGE {n} FAILED: {e}"); raise HTTPException(502, str(e))
    finally: BUSY.release()

@router.post("/act")
def act(p: dict = Body(...), who: Who = Depends(get_who)):
    a, names, ids = p.get("action"), p.get("files", []), p.get("ids", [])
    kind = p.get("type", "FILE")
    if kind not in ("FILE", "FILE_ANI", "FILE_RAW"): raise HTTPException(422, "Unknown type")
    if a in ("approve", "reject"):
        for i in ids:
            found = rows("SELECT * FROM jobs WHERE id=? AND status IN('pending','failed','waiting')", i)
            if not found: continue
            j = found[0]
            if j["kind"] in ("delete", "ingest"):
                if not hod(who): raise HTTPException(403, "Only the HOD can approve or reject deletion")
                if j["due"] and j["due"] > dt.date.today().isoformat(): continue
            if a == "approve":
                if j["kind"] == "archive": db("UPDATE jobs SET type=? WHERE id=?", kind, i)
                queue_job(i, who.email)
            else:
                log(who.email, "rejected", j["src"])
                if j["kind"] == "delete":
                    db("UPDATE jobs SET kind='archive' WHERE id=?", i); queue_job(i, who.email)
                else: db("UPDATE jobs SET status='rejected' WHERE id=?", i)
    elif a == "retry":
        for j in rows("SELECT id FROM jobs WHERE status='failed' AND kind IN('archive','copy')"): queue_job(j["id"], who.email)
    elif a == "manual":
        story = p.get("story", "").strip()
        for n in names:
            i = add("archive", "PLAYOUT", n, story or Path(n).stem, kind)
            if i: queue_job(i, who.email)
    elif a == "raw":
        for n in names:
            i = add("copy", "INGEST", n, type="")
            if i: queue_job(i, who.email)
    elif a == "editdone":
        due = (dt.date.today() + dt.timedelta(int(env("CLIPSTAGE_ARCHIVE_INGEST_DAYS", "7")))).isoformat()
        for n in names:
            if add("ingest", "INGEST", n, status="waiting", due=due): log(who.email, f"edit done, due {due}", n)
    else: raise HTTPException(422, "Unknown action")
    return {"ok": True}

def signature(p):
    out = subprocess.run(["ffprobe", "-v", "error", "-of", "json", "-show_entries",
        "stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels:format=duration", str(p)], capture_output=True, text=True, check=True).stdout
    j = json.loads(out); return j["streams"], float(j["format"]["duration"])

def merge_files(paths, name, who):
    listing = root("EDIT") / f".{os.urandom(6).hex()}.txt"; part = listing.with_suffix(".part.mxf")
    try:
        info = [signature(p) for p in paths]
        if any(s != info[0][0] for s, _ in info): raise OSError("Clips have different formats; not merged")
        listing.write_text("".join("file '%s'\n" % str(p).replace("'", "'\\''") for p in paths))
        subprocess.run(["ffmpeg", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listing), "-map", "0:v", "-map", "0:a?", "-c", "copy", str(part)], check=True)
        if abs(signature(part)[1] - sum(d for _, d in info)) > 1: raise OSError("Merged length is wrong")
        with LOCK:
            dst = free(name + ".mxf"); part.rename(dst)
        log(who, "merged", ", ".join(p.name for p in paths), dst)
    except Exception as e: log(who, f"merge failed: {e}", ", ".join(p.name for p in paths))
    finally:
        listing.unlink(missing_ok=True); part.unlink(missing_ok=True)

@router.post("/merge")
def merge(p: dict = Body(...), who: Who = Depends(get_who)):
    paths = sorted((inside("PLAYOUT", n) for n in p.get("files", [])), key=lambda x: x.stat().st_mtime)
    name = "".join(c for c in p.get("name", "") if c not in '\\/:*?"<>|').strip().lstrip(".")
    if len(paths) < 2 or not name: raise HTTPException(422, "Pick two or more clips and give a name")
    threading.Thread(target=merge_files, args=(paths, name, who.email), daemon=True).start()
    return {"ok": True}

@router.get("/report.csv")
def report(who: Who = Depends(get_who)):
    s = io.StringIO(); w = csv.writer(s); w.writerow(["Time", "User", "Action", "File", "Saved as"])
    for r in rows("SELECT * FROM log ORDER BY rowid"):
        w.writerow(["'" + v if str(v).startswith(("=", "+", "-", "@")) else v for v in r.values()])
    return Response("\ufeff" + s.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=archive-report.csv"})

PLAYERS = threading.Semaphore(2)  # previews convert video, so limit how many run at once

THUMBS = threading.BoundedSemaphore(3)  # ffmpeg processes at once, to go easy on the NAS

@router.get("/thumb")
def thumb(area: str, file: str, who: Who = Depends(get_who)):
    """One small frame, made the first time it is asked for, then cached on this machine."""
    if area not in ("PLAYOUT", "INGEST"): raise HTTPException(422, "Unknown folder")
    src = inside(area, file)
    if not src.is_file(): raise HTTPException(404, "File not found")
    folder = Path(THUMB_DIR) / "archive"
    out = folder / (hashlib.sha1(f"{src}|{src.stat().st_mtime}".encode()).hexdigest() + ".jpg")
    if not out.is_file():
        exe = FFMPEG or shutil.which("ffmpeg")
        if not exe: raise HTTPException(404, "FFmpeg is not installed")
        folder.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f"{out.stem}.{threading.get_ident()}.tmp")
        with THUMBS:
            for at in ("1", "0"):  # very short clips have no frame at 1 second
                try: subprocess.run([exe, "-v", "error", "-nostdin", "-ss", at, "-i", str(src), "-map", "0:v:0",
                                     "-frames:v", "1", "-vf", "scale=320:-2", "-y", "-f", "image2", str(tmp)],
                                    capture_output=True, timeout=30)
                except (OSError, subprocess.TimeoutExpired): break
                if tmp.is_file() and tmp.stat().st_size: os.replace(tmp, out); break
            tmp.unlink(missing_ok=True)
        if not out.is_file(): raise HTTPException(404, "No preview for this file")
    return FileResponse(str(out), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

@router.get("/play")
def play(area: str, file: str, part: str = "start", who: Who = Depends(get_who)):
    """Low-resolution preview made on the fly. Nothing is written or changed."""
    if area not in ("PLAYOUT", "INGEST"): raise HTTPException(422, "Unknown folder")
    src = inside(area, file)
    exe = shutil.which("ffmpeg")
    if not exe: raise HTTPException(503, "FFmpeg is not installed")
    if not PLAYERS.acquire(blocking=False): raise HTTPException(429, "Two previews are already playing")
    cmd = [exe, "-v", "error", "-nostdin"] + (["-sseof", "-15"] if part == "end" else []) + ["-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?", "-vf", "scale=640:-2", "-pix_fmt", "yuv420p", "-c:v", "libx264",
        "-preset", "ultrafast", "-crf", "30", "-c:a", "aac", "-ac", "2",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"]
    try: proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as e:
        PLAYERS.release(); raise HTTPException(503, str(e))

    def stream():
        try:
            while b := proc.stdout.read(64 << 10): yield b
        finally:
            proc.kill(); proc.wait(); PLAYERS.release()

    return StreamingResponse(stream(), media_type="video/mp4")

@router.get("/summary")
def summary(date: str = "", who: Who = Depends(get_who)):
    try: day = dt.date.fromisoformat(date) if date else dt.date.today()
    except ValueError: raise HTTPException(422, "Bad date")
    logs = rows("SELECT * FROM log WHERE at LIKE ? ORDER BY rowid", day.isoformat() + "%")
    def of(start): return [l for l in logs if l["action"].startswith(start)]
    copied = of("copied and verified")
    size = sum(Path(l["dst"]).stat().st_size for l in copied if Path(l["dst"]).is_file())
    users = {}
    for l in copied + of("deleted") + of("merged"):
        u = users.setdefault(l["who"], {"Copied": 0, "Deleted": 0, "Merged": 0})
        u["Copied" if l["action"].startswith("copied") else "Deleted" if l["action"] == "deleted" else "Merged"] += 1
    jobs = rows("SELECT kind,status,src,note FROM jobs WHERE status IN('pending','queued','waiting','failed')")
    def left(kind, *st): return sum(j["kind"] == kind and j["status"] in st for j in jobs)
    return {"date": day.isoformat(),
        "done": {"Files copied to EDIT": len(copied), "Size copied": f"{size / 1e9:.2f} GB", "Originals removed": len(of("removed original")),
                 "Files deleted": len(of("deleted")), "Merged files": len(of("merged")), "Deletions rejected": len(of("rejected")),
                 "Failures": len(of("failed")) + len(of("merge failed"))},
        "pending": {"Waiting for archive approval": left("archive", "pending"), "Copies queued": left("archive", "queued") + left("copy", "queued"),
                    "Waiting for HOD (DEL)": left("delete", "pending"), "Raw footage waiting (Edit done)": left("ingest", "waiting"),
                    "Failed, needs attention": sum(j["status"] == "failed" for j in jobs)},
        "users": users, "failed": [{"file": j["src"], "why": j["note"]} for j in jobs if j["status"] == "failed"]}

@router.get("/progress")
def progress(who: Who = Depends(get_who)):
    b, n = dict(BATCH), dict(NOW)
    if not b.get("n"): return {"active": False}
    order = ("Copying", "Checking original", "Checking copy")
    part = n.get("done", 0) / n["size"] if n.get("size") else 0
    k = order.index(n["step"]) if n.get("step") in order else 0
    current = n.get("size", 0) * (k + min(part, 1)) / 3
    left = max(3 * b["total"] - b.get("work", 0), 0)
    speed = b.get("work", 0) / max(time.time() - b["started"], 1) if "started" in b else 0
    return {"active": b.get("done_n", 0) < b["n"], "waiting": not may_copy(), "file": n.get("file", ""), "step": n.get("step", ""),
            "number": k + 1, "percent": round(100 * min(part, 1)), "files": b["n"], "finished": b.get("done_n", 0),
            "failed": b.get("failed", 0), "total_gb": round(b["total"] / 1e9, 2),
            "done_gb": round(min(b.get("done", 0) + current, b["total"]) / 1e9, 2),
            "seconds_left": round(left / speed) if speed and n else None}

import archive_files  # manual file manager
router.include_router(archive_files.router)
