"""Manual file manager for the Archive page: browse a volume, move and rename files. Never overwrites."""
import datetime as dt, errno, hashlib, os, re, shutil, subprocess, threading, time
from pathlib import Path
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

def allowed(who):
    from archive_ops import hod
    if not hod(who): raise HTTPException(403, "Only an admin or HOD can move or rename files")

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

def relocate(src, target):
    try: os.rename(src, target); return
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
        free(target, src); os.rename(part, target)
    finally:
        part.unlink(missing_ok=True)
    src.unlink()

def change(who, what, src, target):
    record = f"{who.email} {what}: {src} -> {target}"
    try:
        free(target, src); ap.log(f"FILE start {record}"); relocate(src, target); ap.log(f"FILE done {record}")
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
    allowed(who)
    with LOCK:
        src = source(body.get("volume", ""), body.get("file", ""))
        folder = inside(body.get("to_volume", ""), body.get("to_dir", ""))
        if not folder.is_dir(): raise HTTPException(404, "Destination folder not found")
        if folder == src.parent: raise HTTPException(409, "The file is already in that folder")
        change(who, "move", src, folder / src.name)
        reindex(body["volume"], body["file"], body["to_volume"], folder / src.name)
    return {"ok": True}

@router.post("/rename")
def rename(body: dict = Body(...), who: Who = Depends(get_who)):
    allowed(who)
    name = str(body.get("name", "")).strip()
    with LOCK:
        src = source(body.get("volume", ""), body.get("file", ""))
        if not name or name.startswith(".") or any(c in name for c in '\\/:*?"<>|'):
            raise HTTPException(422, "That name has characters that are not allowed")
        if Path(name).suffix.lower() != src.suffix.lower(): raise HTTPException(422, f"Keep the {src.suffix} extension")
        change(who, "rename", src, src.with_name(name))
        reindex(body["volume"], body["file"], body["volume"], src.with_name(name))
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
    found = state["files"]
    try:
        base = inside(volume)
        for folder, dirs, names in os.walk(base):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            prefix = Path(folder).relative_to(base).as_posix()
            found.extend(entry(n if prefix == "." else f"{prefix}/{n}") for n in names
                         if not n.startswith(".") and os.path.splitext(n)[1].lower() in MEDIA)
    except (OSError, HTTPException) as e:
        state["error"] = str(getattr(e, "detail", e))
    state["done"] = True

def reindex(volume, rel, to_volume, target):
    old = INDEX.get(volume)
    if old: old["files"] = [x for x in old["files"] if x[1] != rel]
    new = INDEX.get(to_volume)
    if new: new["files"] = new["files"] + [entry(target.relative_to(inside(to_volume)).as_posix())]

@router.get("/all")
def everything(pick: str = "", q: str = "", kind: str = "", sort: str = "name", limit: int = 200,
               rescan: int = 0, who: Who = Depends(get_who)):
    chosen = [v for v in pick.split(",") if v in volumes()]
    for v in chosen:
        if v not in INDEX or (rescan and INDEX[v]["done"]):
            INDEX[v] = {"files": [], "done": False, "error": ""}
            threading.Thread(target=scan, args=(v, INDEX[v]), daemon=True).start()
    ext = {"video": {".mxf", ".mov", ".mp4"}, "audio": {".wav", ".mp3"}, "image": {".jpg", ".jpeg", ".png"}}.get(kind)
    words = q.casefold().split()
    hits = sorted((name, rel, v) for v in chosen for name, rel in list(INDEX[v]["files"])
                  if all(w in rel.casefold() for w in words) and (not ext or os.path.splitext(name)[1] in ext))
    def row(v, rel):
        try: s = os.stat(os.path.join(inside(v), rel)); return {"volume": v, "file": rel, "size": s.st_size, "time": s.st_mtime}
        except (OSError, HTTPException): return {"volume": v, "file": rel, "size": 0, "time": 0}
    limit, note = max(1, min(limit, 2000)), ""
    if sort == "time" and len(hits) <= 3000:
        rows = sorted((row(v, rel) for _, rel, v in hits), key=lambda r: -r["time"])[:limit]
    else:
        if sort == "time": note = "Newest first needs 3,000 files or fewer: search to narrow the list. Sorted by name."
        rows = [row(v, rel) for _, rel, v in hits[:limit]]
    return {"state": {v: {"count": len(x["files"]), "done": x["done"], "error": x["error"]} for v, x in INDEX.items()},
            "total": len(hits), "files": rows, "note": note}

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
def media(volume: str, file: str, who: Who = Depends(get_who)):
    src = inside(volume, file)
    if not src.is_file() or src.suffix.lower() not in {".mp4", ".mov", ".wav", ".mp3"}: raise HTTPException(404, "No browser preview")
    return FileResponse(str(src))
