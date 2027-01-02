"""Manual file manager for the Archive page: browse a volume, move and rename files. Never overwrites."""
import ctypes, datetime as dt, errno, hashlib, os, re, shutil, sqlite3, subprocess, sys, threading, time
from pathlib import Path
from types import SimpleNamespace
from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import FileResponse
from accounts import Who, get_who
from clipstage_config import FFMPEG, THUMB_DIR
import archive_preview as ap

router = APIRouter(prefix="/fm")
LOCK, THUMBS = threading.Lock(), threading.BoundedSemaphore(3)
MEDIA = ap.MEDIA | {".wav", ".mp3", ".jpg", ".jpeg", ".png"}

def volumes():
    names = os.getenv("CLIPSTAGE_SCAN_VOLUMES", "EDIT,INGEST,PLAYOUT").split(",")
    return [v.strip() for v in names if v.strip()]

def inside(volume, rel=""):
    if volume not in volumes(): raise HTTPException(422, "Unknown volume")
    base = Path(os.getenv("CLIPSTAGE_ARCHIVE_" + volume, "/Volumes/" + volume)).resolve()
    if not base.is_dir(): raise HTTPException(503, f"{volume} is not mounted")
    p = (base / rel).resolve()
    if p != base and base not in p.parents: raise HTTPException(422, "Path is outside the volume")
    return p

def allowed(who, *paths):
    """Admin may change anything. Others only inside folders granted to them."""
    from archive_ops import hod
    if hod(who): return
    mine = [r[0] for r in db("SELECT folder FROM grants WHERE email=?", (who.email.lower(),))]
    def covered(p):
        parts = [x for x in p.replace("\\", "/").split("/") if x]
        return ".." not in parts and "." not in parts and any("/".join(parts).startswith(g + "/") for g in mine)
    if not (paths and all(covered(p) for p in paths)):
        raise HTTPException(403, "You do not have permission to change files here")

def guard(who, volume, rel, folder=False):
    """Editors cannot move, rename or trash inside protected folders. folder=True: rel is itself a folder."""
    if who.is_admin: return
    names = os.getenv("CLIPSTAGE_PROTECTED_FOLDERS", "onair,on-air,playout,ingest,live")
    names = {n.strip().casefold() for n in names.split(",") if n.strip()}
    path, base = inside(volume, rel), inside(volume)
    parts = list(path.relative_to(base).parts)
    if not folder: parts = parts[:-1]
    elif path.is_dir():  # also a folder that holds a protected one
        parts += [d for _, dirs, _ in os.walk(path) for d in dirs]
    hit = next((p for p in parts if p.casefold() in names), None)
    if hit: raise HTTPException(403, f"'{hit}' is a protected folder; ask an admin")

def source(volume, rel):
    p = inside(volume, rel)
    if not p.is_file(): raise HTTPException(404, "File not found")
    if time.time() - p.stat().st_mtime < 120: raise HTTPException(409, "File changed in the last 2 minutes; it may still be copying")
    return p

def free(target, src):
    """Refuse if the name is taken, ignoring letter case. A case-only rename of src itself is fine."""
    for other in target.parent.iterdir():
        if other.name.casefold() == target.name.casefold() and not os.path.samefile(other, src):
            raise HTTPException(409, f"{target.name} already exists there; nothing was changed")

def digest(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while block := f.read(8 << 20): h.update(block)
    return h.hexdigest()

def unlocked(volume, *rels):
    """Refuse to change a clip that someone has open for editing in Search."""
    import store
    ids = {search_id(volume, rel)[0]: rel for rel in rels}
    keys = list(ids)
    for i in range(0, len(keys), 500):
        for lock in store.conflicts(keys[i:i + 500], ""):
            name = ids[lock["clip_id"]].rsplit("/", 1)[-1]
            raise HTTPException(409, f"{lock['editor']} is editing {name}; nothing was changed")

# "This system or share cannot do an exclusive rename" (a NAS over SMB may answer this way)
NO_EXCL = {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}

def native_rename(src, target):
    """Rename that the OS itself refuses if the target exists. Returns 0 or an error number."""
    a, b = os.fsencode(src), os.fsencode(target)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "darwin": failed = libc.renamex_np(a, b, 4)  # RENAME_EXCL
        else: failed = libc.renameat2(-100, a, -100, b, 1)              # RENAME_NOREPLACE
    except (AttributeError, OSError): return errno.ENOSYS
    return ctypes.get_errno() if failed else 0

def rename_new(src, target):
    """Rename that never replaces something another workstation has just created."""
    taken = HTTPException(409, f"{target.name} already exists there; nothing was changed")
    if os.name == "nt" or (target.exists() and os.path.samefile(src, target)):  # Windows refuses by itself; case-only rename
        os.rename(src, target); return
    err = native_rename(src, target)
    if not err: return
    if err == errno.EEXIST: raise taken
    if err not in NO_EXCL: raise OSError(err, os.strerror(err))
    if src.is_dir():  # a folder rename can only ever replace an empty folder
        if target.exists(): raise taken
        os.rename(src, target); return
    try: open(target, "xb").close()  # claim the name first: fails if anyone else has it
    except FileExistsError: raise taken
    try: os.rename(src, target)
    except OSError:
        try:
            if target.stat().st_size == 0: target.unlink()  # only our empty placeholder
        except OSError: pass
        raise

def relocate(src, target):
    try: rename_new(src, target); return
    except OSError as e:
        if e.errno != errno.EXDEV: raise
    # another volume: copy, check the copy, and only then remove the original
    part = target.with_name(f".{target.name}.part")
    before, h = src.stat(), hashlib.sha256()
    try:
        with open(src, "rb") as a, open(part, "xb") as b:
            while block := a.read(8 << 20): h.update(block); b.write(block)
            b.flush(); os.fsync(b.fileno())
        after = src.stat()
        if digest(part) != h.hexdigest() or (after.st_size, after.st_mtime) != (before.st_size, before.st_mtime):
            raise HTTPException(500, "Copy did not match the original; the original was kept")
        free(target, src); rename_new(part, target)
    finally:
        part.unlink(missing_ok=True)
    src.unlink()

def hist(who, action, detail):
    try: db("INSERT INTO history VALUES(?,?,?,?)", (dt.datetime.now().strftime("%d-%m-%Y %H:%M"), who.email, action, detail))
    except Exception as e: ap.log(f"HISTORY not saved: {e}")  # never fail a file action over this

def change(who, what, src, target):
    record = f"{who.email} {what}: {src} -> {target}"
    try:
        free(target, src); ap.log(f"FILE start {record}"); relocate(src, target); ap.log(f"FILE done {record}"); hist(who, what, f"{src} -> {target}")
    except HTTPException: raise
    except OSError as e:
        ap.log(f"FILE FAILED {record}: {e}"); raise HTTPException(500, f"{what} failed: {e.strerror or e}")

@router.get("/list")
def listing(volume: str = "", dir: str = "", who: Who = Depends(get_who)):
    if not volume: return {"volumes": volumes()}
    folder, dirs, files = inside(volume, dir), [], []
    if not folder.is_dir(): raise HTTPException(404, "Folder not found")
    with os.scandir(folder) as entries:
        for e in entries:
            if e.name.startswith("."): continue
            try:
                if e.is_dir(follow_symlinks=False): dirs.append(e.name)
                elif e.is_file(follow_symlinks=False) and Path(e.name).suffix.lower() in MEDIA:
                    s = e.stat(); files.append({"name": e.name, "size": s.st_size, "time": s.st_mtime})
            except OSError: continue
    return {"dirs": sorted(dirs, key=str.casefold), "files": files}

@router.post("/move")
def move(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who, f"{body.get('volume', '')}/{body.get('file', '')}", f"{body.get('to_volume', '')}/{body.get('to_dir', '')}/_")
    guard(who, body.get("volume", ""), body.get("file", ""))
    guard(who, body.get("to_volume", ""), f"{body.get('to_dir', '')}/_".lstrip("/"))
    with LOCK:
        src = source(body.get("volume", ""), body.get("file", ""))
        folder = inside(body.get("to_volume", ""), body.get("to_dir", ""))
        if not folder.is_dir(): raise HTTPException(404, "Destination folder not found")
        if folder == src.parent: raise HTTPException(409, "The file is already in that folder")
        unlocked(body["volume"], body["file"])
        change(who, "move", src, folder / src.name)
        reindex(body["volume"], body["file"], body["to_volume"], folder / src.name)
        follow(body["volume"], body["file"], body["to_volume"], folder / src.name)
    return {"ok": True}

@router.post("/rename")
def rename(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who, f"{body.get('volume', '')}/{body.get('file', '')}")
    name = str(body.get("name", "")).strip()
    guard(who, body.get("volume", ""), body.get("file", ""))
    with LOCK:
        src = source(body.get("volume", ""), body.get("file", ""))
        if not name or name.startswith(".") or any(c in name for c in '\\/:*?"<>|'):
            raise HTTPException(422, "That name has characters that are not allowed")
        if Path(name).suffix.lower() != src.suffix.lower(): raise HTTPException(422, f"Keep the {src.suffix} extension")
        unlocked(body["volume"], body["file"])
        change(who, "rename", src, src.with_name(name))
        reindex(body["volume"], body["file"], body["volume"], src.with_name(name))
        follow(body["volume"], body["file"], body["volume"], src.with_name(name))
    return {"ok": True}

@router.get("/thumb")
def thumb(volume: str, file: str, who: Who = Depends(get_who)):
    src = inside(volume, file)
    if not src.is_file() or not (exe := FFMPEG or shutil.which("ffmpeg")): raise HTTPException(404, "No preview")
    out = Path(THUMB_DIR) / "archive" / (hashlib.sha1(f"{src}|{src.stat().st_mtime}".encode()).hexdigest() + ".jpg")
    if not out.is_file():
        out.parent.mkdir(parents=True, exist_ok=True)
        with THUMBS:
            for at in ("1", "0"):
                try: subprocess.run([exe, "-v", "error", "-nostdin", "-ss", at, "-i", str(src), "-frames:v", "1",
                                     "-vf", "scale=320:-2", "-y", str(out)], capture_output=True, timeout=30)
                except (OSError, subprocess.TimeoutExpired): break
                if out.is_file(): break
        if not out.is_file(): raise HTTPException(404, "No preview")
    return FileResponse(str(out), media_type="image/jpeg")

INDEX = {}  # volume -> {"files": [(name, relative path)], "done": bool, "error": str}

def entry(rel): return (rel.rsplit("/", 1)[-1].casefold(), rel)

def scan(volume, state):
    found, folders = state["files"], state.setdefault("dirs", [])
    try:
        base = inside(volume)
        for folder, dirs, names in os.walk(base):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            prefix = Path(folder).relative_to(base).as_posix()
            folders.extend(d if prefix == "." else f"{prefix}/{d}" for d in dirs)
            found.extend(entry(n if prefix == "." else f"{prefix}/{n}") for n in names
                         if not n.startswith(".") and os.path.splitext(n)[1].lower() in MEDIA)
    except (OSError, HTTPException) as e:
        state["error"] = str(getattr(e, "detail", e))
    state.update(done=True, at=time.time())

def rescan_behind(volume, old):
    """Reads the volume again while the old listing stays on screen."""
    fresh = {"files": [], "done": False, "error": ""}
    scan(volume, fresh)
    if not fresh["error"] and INDEX.get(volume) is old: INDEX[volume] = fresh
    else: old.update(at=time.time(), busy=False, seeded=False)

def reindex(volume, rel, to_volume, target):
    old = INDEX.get(volume)
    if old: old["files"] = [x for x in old["files"] if x[1] != rel]
    new = INDEX.get(to_volume)
    if new: new["files"] = new["files"] + [entry(target.relative_to(inside(to_volume)).as_posix())]

TYPES = ("HL", "TAG", "DIST", "BREATH")

def parse(rel):
    """(yyyy-mm-dd, story type) read from the folder and file names."""
    name = rel.rsplit("/", 1)[-1].rsplit(".", 1)[0].upper()
    m = re.search(r"(?:^|/)(\d{2})-(\d{2})-(\d{4})(?=/)", rel) or re.match(r"(\d{2})(\d{2})(\d{4}|\d{2})(?!\d)", name)
    date = ""
    if m:
        try: date = dt.date(int(m[3]) + (2000 if len(m[3]) == 2 else 0), int(m[2]), int(m[1])).isoformat()
        except ValueError: pass
    m = None if date else re.search(r"(?:^|/)(\d{4})/(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*[ _/-]*(\d{1,2})(?=/)", rel, re.I)
    if m:
        try: date = dt.date(int(m[1]), "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split().index(m[2].upper()) + 1, int(m[3])).isoformat()
        except ValueError: pass
    words = re.split(r"[^A-Z]+", name)
    return date, next((w for w in words if w in TYPES), "Other")

@router.get("/all")
def everything(pick: str = "", q: str = "", kind: str = "", sort: str = "new", limit: int = 90, offset: int = 0,
               folder: str = "", start: str = "", end: str = "", story: str = "",
               rescan: int = 0, starred: int = 0, find: str = "", who: Who = Depends(get_who)):
    chosen = [v for v in pick.split(",") if v in volumes()]
    if os.getenv("CLIPSTAGE_ARCHIVE_SOURCE") == "index" and search_app():
        return from_index(chosen, q, kind, sort, limit, offset, folder, start, end, story, starred, find, who)
    for v in chosen:
        if v not in INDEX or (rescan and INDEX[v]["done"]):
            ready = None if rescan else seed(v)
            if ready: INDEX[v] = ready; continue
            INDEX[v] = {"files": [], "done": False, "error": ""}
            threading.Thread(target=scan, args=(v, INDEX[v]), daemon=True).start()
    for v in chosen:
        state = INDEX[v]
        if state["done"] and not state.get("busy") and time.time() - state.get("at", 0) > 120:
            state["busy"] = True
            threading.Thread(target=rescan_behind, args=(v, state), daemon=True).start()
    words, hits, tree = q.casefold().split(), [], {}
    mine = set(db("SELECT volume, file FROM favclips WHERE email=?", (who.email,))) if starred else set()
    for v in chosen:
        for name, rel in list(INDEX[v]["files"]):
            if kind and not name.endswith("." + kind): continue
            if not all(w in rel.casefold() for w in words): continue
            if starred and (v, rel) not in mine: continue
            d, st = parse(rel)
            if (start and d < start) or (end and (not d or d > end)): continue
            parts = rel.split("/")[:-1]
            for i in range(len(parts)):
                key = v + "/" + "/".join(parts[:i + 1]); tree[key] = tree.get(key, 0) + 1
            if folder and not f"{v}/{rel}".startswith(folder + "/"): continue
            hits.append((d, st, name, rel, v))
    if not (q or kind or starred or start or end):  # empty folders, when nothing is filtered
        for v in chosen:
            for d in list(INDEX[v].get("dirs", [])):
                tree.setdefault(f"{v}/{d}", 0)
    stories = {}
    for h in hits: stories[h[1]] = stories.get(h[1], 0) + 1
    hits = [h for h in hits if not story or h[1] == story]
    hits.sort(key=lambda h: h[2])
    if sort != "name": hits.sort(key=lambda h: h[0], reverse=sort == "new")
    limit, offset = max(1, min(limit, 500)), max(0, offset)
    if find:
        at = next((i for i, h in enumerate(hits) if f"{h[4]}/{h[3]}" == find), None)
        if at is not None: offset = at // limit * limit
    def row(h):
        d, st, _, rel, v = h
        try: s = os.stat(os.path.join(inside(v), rel)); size, t = s.st_size, s.st_mtime
        except (OSError, HTTPException): size, t = 0, 0
        return {"volume": v, "file": rel, "size": size, "time": t, "date": d, "story": st}
    return {"state": {v: {"count": len(x["files"]), "done": x["done"] and not x.get("seeded"), "error": x["error"]} for v, x in INDEX.items()},
            "total": len(hits), "files": [row(h) for h in hits[offset:offset + limit]], "tree": tree,
            "stories": stories, "offset": offset}

@router.get("/info")
def info(volume: str, file: str, who: Who = Depends(get_who)):
    src, exe = inside(volume, file), FFMPEG or shutil.which("ffmpeg")
    if not src.is_file() or not exe: raise HTTPException(404, "No details")
    try: return {"duration": duration(exe, src)}
    except (OSError, subprocess.TimeoutExpired): raise HTTPException(404, "No details")

PREVIEW = threading.Lock()

FULL = threading.Lock()  # one full-length conversion at a time; quick previews are not held up
BUILDING, FAILED = set(), {}
DUPES = {"running": False, "done": 0, "total": 0, "groups": [], "errors": 0, "finished": ""}

def preview_path(src, full):
    name = hashlib.sha1(f"{src}|{src.stat().st_mtime}".encode()).hexdigest()
    return Path(THUMB_DIR) / "preview" / (name + ("_full" if full else "") + ".mp4")

def build_full(src, key):
    try: proxy(src, True)
    except Exception as e: FAILED[key] = str(getattr(e, "detail", e))
    finally: BUILDING.discard(key)

def sample(p, size):
    """Start, middle and end of a file. Different samples mean different files."""
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for at in (0, max(0, size // 2 - 524288), max(0, size - 1048576)):
            f.seek(at); h.update(f.read(1048576))
    return h.hexdigest()

def known_digest(p):
    st = p.stat()
    rows = db("SELECT digest FROM hashes WHERE path=? AND size=? AND mtime=?", (str(p), st.st_size, st.st_mtime_ns))
    if rows: return rows[0][0]
    value = digest(p)
    db("REPLACE INTO hashes VALUES(?,?,?,?)", (str(p), st.st_size, st.st_mtime_ns, value))
    return value

def find_dupes(chosen):
    try:
        sizes = {}
        for v in chosen:
            base = inside(v)
            for folder, dirs, names in os.walk(base):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for n in names:
                    p = Path(folder) / n
                    if n.startswith(".") or p.suffix.lower() not in MEDIA or p.is_symlink(): continue
                    try: size = p.stat().st_size
                    except OSError: DUPES["errors"] += 1; continue
                    if size: sizes.setdefault(size, []).append((v, p.relative_to(base).as_posix(), p))
        same = [(size, g) for size, g in sizes.items() if len(g) > 1]
        DUPES["total"] = sum(len(g) for _, g in same)
        for size, g in same:
            samples, hashes = {}, {}
            for item in g:
                try: samples.setdefault(sample(item[2], size), []).append(item)
                except OSError: DUPES["errors"] += 1
            for alike in samples.values():
                if len(alike) < 2: DUPES["done"] += 1; continue
                for v, rel, p in alike:
                    try: hashes.setdefault(known_digest(p), []).append({"volume": v, "file": rel})
                    except OSError: DUPES["errors"] += 1
                    DUPES["done"] += 1
            DUPES["groups"] += [{"size": size, "files": f} for f in hashes.values() if len(f) > 1]
    finally:
        DUPES.update(running=False, finished=dt.datetime.now().strftime("%d-%m-%Y %H:%M"))

def proxy(src, full=False):
    """Browser-playable copy (first 5 minutes, or all of it when full) kept in THUMB_DIR; the original is only read."""
    exe = FFMPEG or shutil.which("ffmpeg")
    if not exe: raise HTTPException(404, "FFmpeg not found")
    folder = Path(THUMB_DIR) / "preview"; folder.mkdir(parents=True, exist_ok=True)
    out = preview_path(src, full)
    with (FULL if full else PREVIEW):
        if not out.is_file():
            for old in folder.glob("*.mp4"):
                if time.time() - old.stat().st_mtime > 7 * 86400: old.unlink(missing_ok=True)
            tmp = out.with_suffix(".part.mp4")
            try:
                r = subprocess.run([exe, "-v", "error", "-nostdin", "-i", str(src), *([] if full else ["-t", "300"]), "-map", "0:v:0", "-map", "0:a:0?",
                    "-vf", "yadif,scale=640:-2", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-ac", "2", "-movflags", "+faststart", "-y", str(tmp)], capture_output=True, timeout=14400 if full else 600)
                if r.returncode == 0: os.replace(tmp, out)
            except (OSError, subprocess.TimeoutExpired): pass
            finally: tmp.unlink(missing_ok=True)
        if not out.is_file(): raise HTTPException(404, "Could not make a preview")
    return out

FIELDS = ("description", "tags", "reporter", "location")
META_DB = Path(os.getenv("CLIPSTAGE_ARCHIVE_META") or Path(__file__).resolve().parent.parent / "archive_meta.db")

def db(sql, args=()):
    con = sqlite3.connect(META_DB, timeout=10)
    try:
        with con:
            con.execute(f"CREATE TABLE IF NOT EXISTS meta(volume, file, {', '.join(FIELDS)}, PRIMARY KEY(volume, file))")
            con.execute("CREATE TABLE IF NOT EXISTS favs(email, folder, PRIMARY KEY(email, folder))")
            con.execute("CREATE TABLE IF NOT EXISTS favclips(email, volume, file, PRIMARY KEY(email, volume, file))")
            con.execute("CREATE TABLE IF NOT EXISTS binned(volume, path, email, PRIMARY KEY(volume, path))")
            con.execute("CREATE TABLE IF NOT EXISTS history(at, email, action, detail)")
            con.execute("CREATE TABLE IF NOT EXISTS queue(id INTEGER PRIMARY KEY, mode, volume, file, to_volume, to_dir, email, admin, status, note, at)")
            con.execute("CREATE TABLE IF NOT EXISTS approvals(id INTEGER PRIMARY KEY, kind, volume, path, stamp, email, status, note, at)")
            con.execute("CREATE TABLE IF NOT EXISTS grants(email, folder, PRIMARY KEY(email, folder))")
            con.execute("CREATE TABLE IF NOT EXISTS hashes(path PRIMARY KEY, size, mtime, digest)")
            return con.execute(sql, args).fetchall()
    finally: con.close()

# Clip details live in the Search store, so Search and Archive show the same thing.
SHARED = {"description": ("description", 1000), "tags": ("tags_custom", 500),
          "reporter": ("reporter", 200), "location": ("location", 200)}

def search_id(volume, file):
    from clipstage_config import VOLUMES_ROOT, clip_uid
    path = f"{VOLUMES_ROOT.as_posix()}/{volume}/{file}"
    return clip_uid(path), path

def details(volume, file):
    import store
    uid = search_id(volume, file)[0]
    row = store.get_many([uid]).get(uid)
    if row and row["meta_updated_at"]: return {k: row[col] for k, (col, _) in SHARED.items()}
    old = db(f"SELECT {', '.join(FIELDS)} FROM meta WHERE volume=? AND file=?", (volume, file))  # typed in Archive before sharing
    now = dict(zip(FIELDS, old[0] if old else [""] * len(FIELDS)))
    if row: now.update({k: row[col] for k, (col, _) in SHARED.items() if row[col]})
    return now

def save_details(who, volume, file, values):
    import store
    uid, path = search_id(volume, file)
    columns = {col: str(values.get(k, ""))[:size] for k, (col, size) in SHARED.items()}
    store.set_meta(uid, columns, who.email, path)
    store.audit(who.email, "meta", uid)
    api = sys.modules.get("api")  # the running app; it also updates the Search index straight away
    if api: api._mirror(uid, columns)

def move_details(volume, file, to_volume, to_file):
    import store
    uid, path = search_id(to_volume, to_file)
    c = store._conn()
    with c: c.execute("UPDATE OR REPLACE clip_meta SET clip_id=?, path=? WHERE clip_id=?", (uid, path, search_id(volume, file)[0]))

def search_app():
    return sys.modules.get("api")  # only present inside the running app

def index_move(volume, file, to_volume, to_file):
    api = search_app()
    if not api: return
    try:
        old_id = search_id(volume, file)[0]
        old = api.backend.get(old_id)
        if not old: return
        uid, path = search_id(to_volume, to_file)
        top = to_file.split("/")[0] if "/" in to_file else to_volume
        api.backend.upsert([{**old, "id": uid, "path": path, "volume": to_volume, "folder": top, "category": top,
                             "filename": to_file.rsplit("/", 1)[-1]}])
        api.backend.delete_ids([old_id])
    except Exception as e: ap.log(f"Search not updated, the next index run will: {e}")

def index_hide(volume, file, hidden=None):
    api = search_app()
    if not api: return
    import store
    uid = search_id(volume, file)[0]
    if hidden is None: hidden = bool((store.get_many([uid]).get(uid) or {}).get("hidden"))
    api._mirror(uid, {"hidden": hidden})

def seed(volume):
    """First listing straight from the Search index, so the page does not wait for a NAS walk."""
    api = search_app()
    if not api: return None
    try:
        from clipstage_config import VOLUMES_ROOT
        root = f"{VOLUMES_ROOT.as_posix()}/{volume}/"
        rows = api.backend._c().execute("SELECT path FROM docs WHERE volume=? AND hidden=0", (volume,)).fetchall()
        files = [entry(r[0][len(root):]) for r in rows if r[0].startswith(root) and Path(r[0]).suffix.lower() in MEDIA]
    except Exception as e:
        ap.log(f"Index listing not used: {e}"); return None
    return {"files": files, "dirs": [], "done": True, "error": "", "at": 0, "seeded": True} if files else None

def from_index(chosen, q, kind, sort, limit, offset, folder, start, end, story, starred, find, who):
    """The same page of results, searched, filtered and paged inside the Search index itself.
    Nothing is held in memory and the NAS is only asked about the clips on screen."""
    from clipstage_config import VOLUMES_ROOT
    base = f"{VOLUMES_ROOT.as_posix()}/"
    limit, offset = max(1, min(limit, 500)), max(0, offset)
    stories, counts, tree, rows, total = {}, {v: 0 for v in chosen}, {}, [], 0
    if chosen:
        con = search_app().backend._c()
        rel = lambda path, volume: path[len(base) + len(volume) + 1:]
        con.create_function("a_rel", 2, rel)
        con.create_function("a_has", 2, lambda path, word: word in path.casefold())
        con.create_function("a_date", 2, lambda path, indexed: parse(path[len(base):])[0] or indexed or "")
        con.create_function("a_story", 1, lambda path: parse(path.rsplit("/", 1)[-1])[1])
        con.create_function("a_dir", 1, lambda path: path[len(base):].rsplit("/", 1)[0])
        marks = ",".join("?" * len(chosen))
        for v, n in con.execute(f"SELECT volume, COUNT(*) FROM docs WHERE hidden=0 AND volume IN ({marks}) GROUP BY volume", chosen):
            counts[v] = n
        where, args = [f"hidden=0 AND volume IN ({marks})"], list(chosen)
        for word in q.casefold().split():
            where.append("a_has(a_rel(path, volume), ?)"); args.append(word)
        if kind: where.append("lower(ext)=?"); args.append(kind.lower())
        if starred:
            mine = [f"{base}{v}/{f}" for v, f in db("SELECT volume, file FROM favclips WHERE email=?", (who.email,))]
            where.append(f"path IN ({','.join('?' * len(mine)) or 'NULL'})"); args += mine
        if start: where.append("a_date(path, date) >= ?"); args.append(start)
        if end: where.append("a_date(path, date) BETWEEN '0' AND ?"); args.append(end)
        for d, n in con.execute(f"SELECT a_dir(path) d, COUNT(*) FROM docs WHERE {' AND '.join(where)} GROUP BY d", args):
            parts = d.split("/")
            for i in range(1, len(parts)):
                key = "/".join(parts[:i + 1]); tree[key] = tree.get(key, 0) + n
        if folder:  # a range, not LIKE, so % and _ in folder names are ordinary characters
            where.append("path >= ? AND path < ?"); args += [f"{base}{folder}/", f"{base}{folder}0"]
        for st, n in con.execute(f"SELECT a_story(path) s, COUNT(*) FROM docs WHERE {' AND '.join(where)} GROUP BY s", args):
            stories[st] = n
        if story: where.append("a_story(path)=?"); args.append(story)
        cond = " AND ".join(where)
        total = con.execute(f"SELECT COUNT(*) FROM docs WHERE {cond}", args).fetchone()[0]
        by_name = "filename COLLATE NOCASE, path"
        order = by_name if sort == "name" else f"a_date(path, date) {'DESC' if sort == 'new' else 'ASC'}, {by_name}"
        if find:
            at = con.execute(f"SELECT n FROM (SELECT path, ROW_NUMBER() OVER (ORDER BY {order}) - 1 n FROM docs WHERE {cond}) WHERE path=?",
                             args + [base + find]).fetchone()
            if at: offset = at[0] // limit * limit
        page = con.execute(f"SELECT volume, path, date FROM docs WHERE {cond} ORDER BY {order} LIMIT ? OFFSET ?", args + [limit, offset])
        for v, path, indexed in page.fetchall():
            file = rel(path, v)
            try: st = os.stat(os.path.join(inside(v), file)); size, when = st.st_size, st.st_mtime
            except (OSError, HTTPException): size, when = 0, 0
            rows.append({"volume": v, "file": file, "size": size, "time": when,
                         "date": parse(path[len(base):])[0] or indexed or "", "story": parse(file)[1]})
    return {"state": {v: {"count": n, "done": True, "error": ""} for v, n in counts.items()},
            "total": total, "files": rows, "tree": tree, "stories": stories, "offset": offset}

def follow(volume, file, to_volume, target):
    """Keep the details with a file that was renamed or moved."""
    db("UPDATE OR REPLACE meta SET volume=?, file=? WHERE volume=? AND file=?",
       (to_volume, target.relative_to(inside(to_volume)).as_posix(), volume, file))
    to_file = target.relative_to(inside(to_volume)).as_posix()
    move_details(volume, file, to_volume, to_file)
    index_move(volume, file, to_volume, to_file)
    db("UPDATE OR REPLACE favclips SET volume=?, file=? WHERE volume=? AND file=?",
       (to_volume, target.relative_to(inside(to_volume)).as_posix(), volume, file))

@router.get("/meta")
def get_meta(volume: str, file: str, who: Who = Depends(get_who)):
    return details(volume, file)

@router.post("/meta")
def set_meta(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who, f"{body.get('volume', '')}/{body.get('file', '')}")
    volume, file = body.get("volume", ""), body.get("file", "")
    if not inside(volume, file).is_file(): raise HTTPException(404, "File not found")
    save_details(who, volume, file, body)
    hist(who, "details edited", f"{volume}/{file}")
    return {"ok": True}

@router.post("/bulkmeta")
def bulk_meta(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who, *(f"{x.get('volume', '')}/{x.get('file', '')}" for x in body.get("files", [])))
    new = {k: str(body.get(k, "")).strip()[:2000] for k in FIELDS if str(body.get(k, "")).strip()}
    if not new: raise HTTPException(422, "Nothing to set")
    done = 0
    for item in body.get("files", []):
        volume, file = str(item.get("volume", "")), str(item.get("file", ""))
        if not inside(volume, file).is_file(): continue
        save_details(who, volume, file, {**details(volume, file), **new})
        hist(who, "tag", f"{volume}/{file}: " + ", ".join(f"{k}={v}" for k, v in new.items()))
        done += 1
    return {"done": done}

@router.post("/fullpreview")
def full_preview(body: dict = Body(...), who: Who = Depends(get_who)):
    src = inside(str(body.get("volume", "")), str(body.get("file", "")))
    if not src.is_file() or src.suffix.lower() not in {".mxf", ".mov"}: raise HTTPException(404, "No full preview for this file")
    if preview_path(src, True).is_file(): return {"ready": True}
    key = str(src)
    if key in FAILED: raise HTTPException(500, FAILED.pop(key))
    if key not in BUILDING:
        BUILDING.add(key)
        threading.Thread(target=build_full, args=(src, key), daemon=True).start()
    return {"ready": False}

@router.post("/dupes")
def start_dupes(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who)
    chosen = [v for v in body.get("volumes", []) if v in volumes()]
    if not chosen: raise HTTPException(422, "Tick a volume first")
    with LOCK:
        if not DUPES["running"]:
            DUPES.update(running=True, done=0, total=0, groups=[], errors=0, finished="")
            threading.Thread(target=find_dupes, args=(chosen,), daemon=True).start()
    return DUPES

@router.get("/dupes")
def dupes_status(who: Who = Depends(get_who)):
    allowed(who)
    return DUPES

@router.get("/favs")
def get_favs(who: Who = Depends(get_who)):
    return {"favs": [r[0] for r in db("SELECT folder FROM favs WHERE email=? ORDER BY folder", (who.email,))]}

@router.post("/favs")
def set_fav(body: dict = Body(...), who: Who = Depends(get_who)):
    folder = str(body.get("folder", ""))[:1000]
    if not folder: raise HTTPException(422, "No folder given")
    sql = "INSERT OR IGNORE INTO favs VALUES(?,?)" if body.get("on") else "DELETE FROM favs WHERE email=? AND folder=?"
    db(sql, (who.email, folder))
    return get_favs(who)

@router.get("/stars")
def get_stars(who: Who = Depends(get_who)):
    return {"stars": [f"{v}|{f}" for v, f in db("SELECT volume, file FROM favclips WHERE email=?", (who.email,))]}

@router.post("/stars")
def set_star(body: dict = Body(...), who: Who = Depends(get_who)):
    volume, file = str(body.get("volume", "")), str(body.get("file", ""))[:1000]
    if not volume or not file: raise HTTPException(422, "No clip given")
    sql = "INSERT OR IGNORE INTO favclips VALUES(?,?,?)" if body.get("on") else "DELETE FROM favclips WHERE email=? AND volume=? AND file=?"
    db(sql, (who.email, volume, file))
    return get_stars(who)

TRASH = ".clipstage_trash"

@router.get("/trash")
def trashed(volume: str, who: Who = Depends(get_who)):
    allowed(who)
    root, items = inside(volume) / TRASH, []
    by = dict(db("SELECT path, email FROM binned WHERE volume=?", (volume,)))
    for folder, _, names in os.walk(root):
        for n in names:
            path = (Path(folder) / n).relative_to(root).as_posix()
            if not n.startswith(".") and "/" in path:
                stamp, file = path.split("/", 1)
                items.append({"path": path, "file": file, "when": stamp[:17], "by": by.get(path, "")})
    return {"items": sorted(items, key=lambda x: x["path"], reverse=True)[:500]}

@router.post("/restore")
def restore(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who)
    volume, path = str(body.get("volume", "")), str(body.get("path", ""))
    with LOCK:
        root, src = inside(volume) / TRASH, inside(volume, f"{TRASH}/{path}")
        if root not in src.parents or not src.is_file(): raise HTTPException(404, "File not found in trash")
        rel = src.relative_to(root).as_posix().split("/", 1)[-1]
        target = inside(volume, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        change(who, "restore", src, target)
        reindex(volume, rel, volume, target)
        index_hide(volume, rel)
    return {"ok": True}

@router.post("/empty_trash")
def empty_trash(body: dict = Body(...), who: Who = Depends(get_who)):
    """Permanently deletes what is in this volume's trash. Cannot be undone."""
    allowed(who)
    volume, count, failed = str(body.get("volume", "")), 0, 0
    only = body.get("paths")  # None means everything; a list means just those
    if only is not None: only = {str(x) for x in only}
    with LOCK:
        base = inside(volume)
        root = base / TRASH
        if root.is_symlink(): raise HTTPException(409, "The trash folder is a link; nothing was deleted")
        for folder, dirs, names in os.walk(root, topdown=False):
            for n in names:
                p = Path(folder) / n
                if only is not None and p.relative_to(root).as_posix() not in only: continue
                rel = p.relative_to(root).as_posix().split("/", 1)[-1]
                try: p.unlink()
                except OSError as e: failed += 1; ap.log(f"FILE delete FAILED {who.email}: {p}: {e}"); continue
                count += 1; ap.log(f"FILE delete {who.email}: {p}"); hist(who, "permanent delete", str(p))
                if not (base / rel).exists():
                    for table in ("meta", "favclips"): db(f"DELETE FROM {table} WHERE volume=? AND file=?", (volume, rel))
            for d in dirs:
                try: (Path(folder) / d).rmdir()
                except OSError: pass
    return {"deleted": count, "failed": failed}

def admin_only(who):
    if not who.is_admin: raise HTTPException(403, "Only an admin can set folder access")

@router.get("/grants")
def get_grants(who: Who = Depends(get_who)):
    admin_only(who)
    return {"grants": [{"email": e, "folder": f} for e, f in db("SELECT email, folder FROM grants ORDER BY email, folder")]}

@router.post("/grants")
def set_grants(body: dict = Body(...), who: Who = Depends(get_who)):
    """Replaces one user's folder list. An empty list removes their access."""
    admin_only(who)
    email = str(body.get("email", "")).strip().lower()
    folders = {str(f).strip().strip("/") for f in body.get("folders", []) if str(f).strip().strip("/")}
    if not email: raise HTTPException(422, "Enter the user's email")
    for f in folders:
        volume, _, rel = f.partition("/")
        if ".." in rel.split("/") or not inside(volume, rel).is_dir(): raise HTTPException(422, f"Folder not found: {f}")
    db("DELETE FROM grants WHERE email=?", (email,))
    for f in folders: db("INSERT INTO grants VALUES(?,?)", (email, f))
    hist(who, "folder access", f"{email}: {', '.join(sorted(folders)) or 'none'}")
    return get_grants(who)

@router.get("/status")
def status(who: Who = Depends(get_who)):
    allowed(who)
    rows = []
    for v in volumes():
        row = {"volume": v}
        try:
            base = inside(v)
            use = shutil.disk_usage(base)
            count, size, oldest = 0, 0, None
            for folder, _, names in os.walk(base / TRASH):
                for n in names:
                    p = Path(folder) / n
                    try: size += p.stat().st_size
                    except OSError: continue
                    count += 1
                    try: when = dt.datetime.strptime(p.relative_to(base / TRASH).parts[0][:10], "%Y-%m-%d").date()
                    except ValueError: continue
                    oldest = min(oldest or when, when)
            row.update(total=use.total, free=use.free, trash_count=count, trash_size=size,
                       oldest_days=(dt.date.today() - oldest).days if oldest else 0)
        except (OSError, HTTPException) as e: row["error"] = str(getattr(e, "detail", e))
        rows.append(row)
    ffmpeg = False
    exe = FFMPEG or shutil.which("ffmpeg")
    if exe:
        try: ffmpeg = subprocess.run([exe, "-version"], capture_output=True, timeout=15).returncode == 0
        except (OSError, subprocess.TimeoutExpired): pass
    previews = 0
    for p in (Path(THUMB_DIR) / "preview").glob("*.mp4"):
        try: previews += p.stat().st_size
        except OSError: pass
    return {"volumes": rows, "ffmpeg": ffmpeg, "preview_size": previews}

@router.get("/history")
def history(q: str = "", who: Who = Depends(get_who)):
    allowed(who)
    like = f"%{q.strip()}%"
    rows = db("SELECT at, email, action, detail FROM history WHERE email LIKE ? OR action LIKE ? OR detail LIKE ? ORDER BY rowid DESC LIMIT 300", (like, like, like))
    return {"items": [dict(zip(("at", "email", "action", "detail"), r)) for r in rows]}

def real_folder(volume, rel):
    """A folder inside a volume that may be changed: never the volume itself or a hidden folder."""
    parts = rel.split("/")
    if not all(parts) or any(x.startswith(".") for x in parts): raise HTTPException(422, "That folder cannot be changed")
    folder = inside(volume, rel)
    if not folder.is_dir() or folder.is_symlink(): raise HTTPException(404, "Folder not found")
    return folder

def files_in(folder):
    found = [Path(f) / n for f, _, names in os.walk(folder) for n in names]
    if any(dt.datetime.now().timestamp() - p.stat().st_mtime < 120 for p in found):
        raise HTTPException(409, "A file in this folder changed in the last 2 minutes. Try again shortly.")
    return found

def move_folder(who, what, src, target):
    try: rename_new(src, target)
    except OSError as e: raise HTTPException(500, f"{what} failed: {e.strerror or e}")
    ap.log(f"FILE {what} {who.email}: {src} -> {target}")
    hist(who, what, f"{src} -> {target}")

@router.post("/renamedir")
def rename_dir(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who, f"{body.get('volume', '')}/{body.get('dir', '')}")
    volume, rel, name = str(body.get("volume", "")), str(body.get("dir", "")), str(body.get("name", "")).strip()
    if not name or name.startswith(".") or any(c in name for c in '\\/:*?"<>|'):
        raise HTTPException(422, "That name has characters that are not allowed")
    guard(who, volume, rel, True)
    with LOCK:
        src = real_folder(volume, rel)
        files_in(src)
        free_new(src.parent / name)
        inner = [p.relative_to(src).as_posix() for p in files_in(src)]
        unlocked(volume, *(f"{rel}/{x}" for x in inner))
        move_folder(who, "rename folder", src, src.parent / name)
        new = "/".join(rel.split("/")[:-1] + [name])
        for x in inner:
            move_details(volume, f"{rel}/{x}", volume, f"{new}/{x}")
            index_move(volume, f"{rel}/{x}", volume, f"{new}/{x}")
        old, cut = rel + "/", len(rel) + 1
        for table in ("meta", "favclips"):
            db(f"UPDATE OR REPLACE {table} SET file = ? || substr(file, ?) WHERE volume=? AND substr(file, 1, ?)=?",
               (new + "/", cut + 1, volume, cut, old))
        was, now = f"{volume}/{rel}", f"{volume}/{new}"
        db("UPDATE OR REPLACE favs SET folder = ? || substr(folder, ?) WHERE folder=? OR substr(folder, 1, ?)=?",
           (now, len(was) + 1, was, len(was) + 1, was + "/"))
        index = INDEX.get(volume)
        if index:
            index["files"] = [entry(new + "/" + x[1][cut:]) if x[1].startswith(old) else x for x in index["files"]]
            index["dirs"] = [new + d[len(rel):] if d == rel or d.startswith(old) else d for d in index.get("dirs", [])]
    return {"dir": new}

@router.post("/trashdir")
def trash_dir(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who, f"{body.get('volume', '')}/{body.get('dir', '')}")
    volume, rel = str(body.get("volume", "")), str(body.get("dir", ""))
    guard(who, volume, rel, True)
    if not who.is_admin: return ask(who, "folder", volume, rel)
    with LOCK:
        src = real_folder(volume, rel)
        found = files_in(src)
        unlocked(volume, *(f"{rel}/{p.relative_to(src).as_posix()}" for p in found))
        bin_root = inside(volume) / TRASH
        stamp = bin_root / dt.datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
        target = stamp / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        move_folder(who, "trash folder", src, target)
        for p in found: index_hide(volume, f"{rel}/{p.relative_to(src).as_posix()}", True)
        for p in found:
            db("REPLACE INTO binned VALUES(?,?,?)", (volume, (target / p.relative_to(src)).relative_to(bin_root).as_posix(), getattr(who, "asked", who.email)))
        index = INDEX.get(volume)
        if index:
            index["files"] = [x for x in index["files"] if not x[1].startswith(rel + "/")]
            index["dirs"] = [d for d in index.get("dirs", []) if d != rel and not d.startswith(rel + "/")]
    return {"files": len(found)}

@router.post("/mkdir")
def mkdir(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who, "/".join(str(body.get(k, "")) for k in ("volume", "dir", "name")))
    name = str(body.get("name", "")).strip()
    if not name or name.startswith(".") or any(c in name for c in '\\/:*?"<>|'):
        raise HTTPException(422, "That name has characters that are not allowed")
    with LOCK:
        parent = inside(str(body.get("volume", "")), str(body.get("dir", "")))
        if not parent.is_dir(): raise HTTPException(404, "Folder not found")
        free_new(parent / name)
        try: (parent / name).mkdir()
        except OSError as e: raise HTTPException(500, f"New folder failed: {e.strerror or e}")
        ap.log(f"FILE mkdir {who.email}: {parent / name}")
        hist(who, "new folder", str(parent / name))
        index = INDEX.get(str(body.get("volume", "")))
        if index: index.setdefault("dirs", []).append((parent / name).relative_to(inside(str(body.get("volume", "")))).as_posix())
    return {"ok": True}

@router.get("/download")
def download(volume: str, file: str, who: Who = Depends(get_who)):
    src = inside(volume, file)
    if not src.is_file() or src.suffix.lower() not in MEDIA: raise HTTPException(404, "File not found")
    return FileResponse(str(src), filename=src.name)

@router.post("/copy")
def copy(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who, f"{body.get('to_volume', '')}/{body.get('to_dir', '')}/_")
    with LOCK:
        src = source(body.get("volume", ""), body.get("file", ""))
        folder = inside(body.get("to_volume", ""), body.get("to_dir", ""))
        if not folder.is_dir(): raise HTTPException(404, "Destination folder not found")
        target = folder / src.name
        free_new(target)
        part = folder / f".{src.name}.part"
        try:
            with open(src, "rb") as a, open(part, "xb") as b:
                shutil.copyfileobj(a, b, 8 << 20); b.flush(); os.fsync(b.fileno())
            if digest(part) != digest(src): raise HTTPException(500, "Copy did not match the original")
            free_new(target); rename_new(part, target)
        except OSError as e: raise HTTPException(500, f"Copy failed: {e.strerror or e}")
        finally: part.unlink(missing_ok=True)
        ap.log(f"FILE copy {who.email}: {src} -> {target}")
        hist(who, "copy", f"{src} -> {target}")
        new = INDEX.get(body["to_volume"])
        if new: new["files"] = new["files"] + [entry(target.relative_to(inside(body["to_volume"])).as_posix())]
    return {"ok": True}

def free_new(target):
    if any(o.name.casefold() == target.name.casefold() for o in target.parent.iterdir()):
        raise HTTPException(409, f"{target.name} already exists there; nothing was changed")

@router.post("/trash")
def trash(body: dict = Body(...), who: Who = Depends(get_who)):
    """Moves into a hidden folder on the same volume. Nothing is deleted."""
    allowed(who, f"{body.get('volume', '')}/{body.get('file', '')}")
    volume, file = body.get("volume", ""), body.get("file", "")
    guard(who, volume, file)
    if not who.is_admin: return ask(who, "file", volume, file)
    with LOCK:
        src = source(volume, file)
        unlocked(volume, file)
        folder = inside(volume) / ".clipstage_trash" / dt.datetime.now().strftime("%Y-%m-%d_%H%M%S_%f") / Path(file).parent
        folder.mkdir(parents=True, exist_ok=True)
        change(who, "trash", src, folder / src.name)
        db("REPLACE INTO binned VALUES(?,?,?)", (volume, (folder / src.name).relative_to(inside(volume) / ".clipstage_trash").as_posix(), getattr(who, "asked", who.email)))
        index_hide(volume, file, True)
        old = INDEX.get(volume)
        if old: old["files"] = [x for x in old["files"] if x[1] != file]
    return {"ok": True}

FRAMES = 12

def duration(exe, src):
    log = subprocess.run([exe, "-nostdin", "-i", str(src)], capture_output=True, text=True, errors="replace", timeout=30).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", log)
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0

@router.get("/scrub")
def scrub(volume: str, file: str, who: Who = Depends(get_who)):
    """12 small frames side by side, as Search uses, for any file (indexed or not)."""
    src, exe = inside(volume, file), FFMPEG or shutil.which("ffmpeg")
    if not src.is_file() or not exe: raise HTTPException(404, "No preview")
    out = Path(THUMB_DIR) / "archive" / (hashlib.sha1(f"{src}|{src.stat().st_mtime}".encode()).hexdigest() + "_s.jpg")
    if not out.is_file():
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f"{out.stem}.{threading.get_ident()}.jpg")
        with THUMBS:
            try:
                length, args, chains = duration(exe, src), [], []
                if length <= 0: raise HTTPException(404, "No preview")
                for i in range(FRAMES):
                    args += ["-ss", f"{max(0, min(length * (i + .5) / FRAMES, length - .5)):.2f}", "-i", str(src)]
                    chains.append(f"[{i}:v:0]scale=192:108:force_original_aspect_ratio=increase,crop=192:108,setsar=1[v{i}]")
                graph = ";".join(chains) + ";" + "".join(f"[v{i}]" for i in range(FRAMES)) + f"hstack=inputs={FRAMES}[o]"
                done = subprocess.run([exe, "-v", "error", "-nostdin", *args, "-filter_complex", graph, "-map", "[o]",
                                       "-frames:v", "1", "-y", str(tmp)], capture_output=True, timeout=60)
                if done.returncode == 0 and tmp.is_file(): os.replace(tmp, out)
            except (OSError, ValueError, subprocess.TimeoutExpired): pass
            finally: tmp.unlink(missing_ok=True)
        if not out.is_file(): raise HTTPException(404, "No preview")
    return FileResponse(str(out), media_type="image/jpeg")

@router.get("/media")
def media(volume: str, file: str, full: int = 0, who: Who = Depends(get_who)):
    src = inside(volume, file)
    if not src.is_file(): raise HTTPException(404, "File not found")
    if src.suffix.lower() in {".mp4", ".wav", ".mp3"}: return FileResponse(str(src))
    if src.suffix.lower() in {".mxf", ".mov"}: return FileResponse(str(proxy(src, bool(full))), media_type="video/mp4")
    raise HTTPException(404, "No browser preview")


# -- Admin approval before trash ------------------------------------------------
# Editors ask; nothing moves until an admin approves. (Emptying the trash is admin only.)
DECIDING = threading.Lock()

def state_of(kind, volume, path):
    """Checks the item can be trashed and returns a fingerprint of it."""
    if kind == "file":
        s = source(volume, path).stat(); unlocked(volume, path)
        return f"{s.st_size}:{s.st_mtime_ns}"
    folder = real_folder(volume, path)
    found = files_in(folder)
    unlocked(volume, *(f"{path}/{p.relative_to(folder).as_posix()}" for p in found))
    return hashlib.sha256("\n".join(sorted(f"{p.relative_to(folder).as_posix()}:{p.stat().st_size}" for p in found)).encode()).hexdigest()

def ask(who, kind, volume, path):
    stamp = state_of(kind, volume, path)
    with DECIDING:
        if not db("SELECT 1 FROM approvals WHERE kind=? AND volume=? AND path=? AND status='pending'", (kind, volume, path)):
            db("INSERT INTO approvals(kind,volume,path,stamp,email,status,note,at) VALUES(?,?,?,?,?,'pending','',?)",
               (kind, volume, path, stamp, who.email, dt.datetime.now().strftime("%d-%m-%Y %H:%M")))
            hist(who, "asked to trash", f"{volume}/{path}")
    return {"ok": True, "pending": True}

@router.get("/approvals")
def approvals(who: Who = Depends(get_who)):
    keys = ("id", "kind", "volume", "path", "email", "status", "note", "at")
    rows = [dict(zip(keys, r)) for r in db(f"SELECT {','.join(keys)} FROM approvals ORDER BY status<>'pending', id DESC LIMIT 300")]
    if not who.is_admin: rows = [r for r in rows if r["email"] == who.email]
    return {"admin": who.is_admin, "items": rows, "pending": sum(r["status"] == "pending" for r in rows)}

@router.post("/approvals")
def decide(body: dict = Body(...), who: Who = Depends(get_who)):
    if not who.is_admin: raise HTTPException(403, "Only an admin can approve or reject")
    ok, done, failed = bool(body.get("approve")), 0, []
    with DECIDING:
        for i in body.get("ids", []):
            found = db("SELECT kind,volume,path,stamp,email FROM approvals WHERE id=? AND status='pending'", (i,))
            if not found: continue
            kind, volume, path, stamp, email = found[0]
            try:
                if ok:
                    if state_of(kind, volume, path) != stamp: raise HTTPException(409, "Changed since the request; reject it and ask again")
                    admin = SimpleNamespace(email=who.email, is_admin=True, asked=email)
                    if kind == "file": trash({"volume": volume, "file": path}, admin)
                    else: trash_dir({"volume": volume, "dir": path}, admin)
                db("UPDATE approvals SET status=?, note=? WHERE id=?", ("approved" if ok else "rejected", f"by {who.email}", i))
                hist(who, "approved trash" if ok else "rejected trash", f"{volume}/{path} (asked by {email})")
                done += 1
            except (HTTPException, OSError) as e:
                reason = str(getattr(e, "detail", e))
                db("UPDATE approvals SET note=? WHERE id=?", (reason, i))
                failed.append(f"{path}: {reason}")
    return {"done": done, "failed": failed}

# -- Copy / move queue ----------------------------------------------------------
# One job at a time on the server, so the page can be closed. Jobs survive a restart.
WAKE = threading.Event()

@router.post("/jobs")
def add_jobs(body: dict = Body(...), who: Who = Depends(get_who)):
    mode, files = body.get("mode"), body.get("files") or []
    to_volume, to_dir = str(body.get("to_volume", "")), str(body.get("to_dir", ""))
    if mode not in ("copy", "move") or not files: raise HTTPException(422, "Nothing to do")
    if not inside(to_volume, to_dir).is_dir(): raise HTTPException(404, "Destination folder not found")
    for x in files:  # check every file before adding any
        paths = [f"{to_volume}/{to_dir}/_"] + ([f"{x.get('volume', '')}/{x.get('file', '')}"] if mode == "move" else [])
        allowed(who, *paths)
        inside(str(x.get("volume", "")), str(x.get("file", "")))
        if mode == "move":
            guard(who, str(x.get("volume", "")), str(x.get("file", "")))
            guard(who, to_volume, f"{to_dir}/_".lstrip("/"))
    at = dt.datetime.now().strftime("%d-%m-%Y %H:%M")
    for x in files:
        db("INSERT INTO queue(mode,volume,file,to_volume,to_dir,email,admin,status,note,at) VALUES(?,?,?,?,?,?,?,'queued','',?)",
           (mode, x["volume"], x["file"], to_volume, to_dir, who.email, int(who.is_admin), at))
    WAKE.set()
    return {"added": len(files)}

def part_file(file, to_volume, to_dir):
    return inside(to_volume, to_dir) / f".{Path(file).name}.part"

def run_next():
    """Runs the oldest waiting job. False when there is none."""
    found = db("SELECT id,mode,volume,file,to_volume,to_dir,email,admin FROM queue WHERE status='queued' ORDER BY id LIMIT 1")
    if not found: return False
    i, mode, volume, file, to_volume, to_dir, email, admin = found[0]
    db("UPDATE queue SET status='running', note='' WHERE id=?", (i,))
    status, note = "done", ""
    try:  # move() and copy() repeat the permission, editing-lock and no-overwrite checks
        (move if mode == "move" else copy)({"volume": volume, "file": file, "to_volume": to_volume, "to_dir": to_dir},
                                           SimpleNamespace(email=email, is_admin=bool(admin)))
    except Exception as e:
        status, note = "failed", str(getattr(e, "detail", e))
        ap.log(f"JOB {i} FAILED {mode} {volume}/{file}: {note}")
    db("UPDATE queue SET status=?, note=? WHERE id=?", (status, note, i))
    return True

def mine(who):
    return ("1=1", ()) if who.is_admin else ("email=?", (who.email,))

@router.get("/jobs")
def jobs(who: Who = Depends(get_who)):
    where, args = mine(who)
    keys = ("id", "mode", "volume", "file", "to_volume", "to_dir", "email", "status", "note", "at")
    rows = [dict(zip(keys, r)) for r in db(f"SELECT {','.join(keys)} FROM queue WHERE {where} "
            "ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'failed' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END, id DESC LIMIT 300", args)]
    for r in rows:
        if r["status"] != "running": continue
        try:
            total = inside(r["volume"], r["file"]).stat().st_size
            r["percent"] = min(100, part_file(r["file"], r["to_volume"], r["to_dir"]).stat().st_size * 100 // max(total, 1))
        except (OSError, HTTPException): pass  # a same-volume move has no partial file
    counts = dict(db(f"SELECT status, COUNT(*) FROM queue WHERE {where} GROUP BY status", args))
    return {"items": rows, "counts": counts}

@router.post("/jobs/retry")
def retry_jobs(who: Who = Depends(get_who)):
    where, args = mine(who)
    db(f"UPDATE queue SET status='queued', note='' WHERE status='failed' AND {where}", args)
    WAKE.set()
    return {"ok": True}

@router.post("/jobs/clear")
def clear_jobs(who: Who = Depends(get_who)):
    """Removes finished and failed lines. No files are touched."""
    where, args = mine(who)
    db(f"DELETE FROM queue WHERE status IN ('done','failed') AND {where}", args)
    return {"ok": True}

@router.post("/jobs/cancel")
def cancel_jobs(who: Who = Depends(get_who)):
    where, args = mine(who)
    db(f"DELETE FROM queue WHERE status='queued' AND {where}", args)
    return {"ok": True}

def recover():
    """After a restart: the job that was cut off is marked failed and its partial file removed."""
    for i, file, to_volume, to_dir in db("SELECT id,file,to_volume,to_dir FROM queue WHERE status='running'"):
        try: part_file(file, to_volume, to_dir).unlink(missing_ok=True)
        except (OSError, HTTPException) as e: ap.log(f"JOB {i} partial file not removed: {e}")
        db("UPDATE queue SET status='failed', note='Interrupted by a restart. Press Retry.' WHERE id=?", (i,))

def work():
    while True:
        try:
            WAKE.clear()
            while run_next(): pass
        except Exception as e: ap.log(f"JOB queue error: {e}")
        WAKE.wait(30)

def start():
    try: recover()
    except Exception as e: ap.log(f"JOB recovery failed: {e}")
    threading.Thread(target=work, daemon=True).start()
