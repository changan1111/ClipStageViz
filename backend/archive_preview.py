"""Archive PREVIEW: reads Blaze and PLAYOUT, moves and deletes nothing."""
import datetime as dt, json, os, re, threading, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import CookieJar
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from accounts import Who, get_who

router = APIRouter()
DEL = re.compile(r"\s*\(DEL\)\s*", re.I)
MEDIA = {".mxf", ".mov", ".mp4"}

LOG = Path(__file__).parent.parent / "blaze.log"

def log(line):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {line}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f: f.write(line + "\n")
    except OSError: pass  # logging must never stop a scan

class Blaze:
    def __init__(self):
        self.fake = os.getenv("CLIPSTAGE_ARCHIVE_FAKE_BLAZE", "")
        if self.fake:  # local testing only: never against the real volumes
            if any(os.getenv("CLIPSTAGE_ARCHIVE_" + k, "/Volumes/").startswith("/Volumes/") for k in ("PLAYOUT", "EDIT", "INGEST")):
                raise RuntimeError("Fake Blaze needs test folders for PLAYOUT, EDIT and INGEST")
            return
        self.url = os.getenv("BLAZE_URL", "").rstrip("/")
        user, pw = os.getenv("BLAZE_USERNAME", ""), os.getenv("BLAZE_PASSWORD_HASH", "")
        if not (self.url and user and pw):
            raise RuntimeError("Set BLAZE_URL, BLAZE_USERNAME and BLAZE_PASSWORD_HASH in .env")
        self.http = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        self.user, self.pw = user, urllib.parse.unquote(pw)
        self.lock, self.seen = threading.Lock(), {}  # seen: story id -> its clips, for this scan
        self.login()

    def send(self, path, data=None, headers=None, query=""):
        """One call. A Blaze error names the call and Blaze's own answer (never the password or session ID)."""
        h = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
             "Referer": self.url + "/blaze/", "User-Agent": "clipstage/1", **(headers or {})}
        what = f"BLAZE {'POST' if data else 'GET'} {path}"
        log(f"{what} ...")
        try:
            r = self.http.open(urllib.request.Request(self.url + "/DataService" + path + query, data, h), timeout=15)
            log(f"{what} -> {r.status}")
            return r
        except OSError as e:
            log(f"{what} FAILED: {e}")
            if not isinstance(e, urllib.error.HTTPError): raise
            body = " ".join(e.read().decode("utf-8", "replace").split())[:300]
            err = RuntimeError(f"Blaze HTTP {e.code} on {'POST' if data else 'GET'} {path}: {body or '(empty answer)'}")
            err.expired = bool(re.search(r"invalid\W*session|authenticationFailed", body, re.I))
            raise err from None

    def login(self):
        form = {"username": self.user, "password": self.pw, "_": int(time.time() * 1000)}
        with self.send("/sessions", urllib.parse.urlencode(form).encode(),
                       {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}) as r:
            found = re.search(r"/sessions/([^/?#\s]+)\s*$", r.headers.get("Location") or "")
            cookie = re.search(r"sessionId=([^;,\s]+)", " ".join(r.headers.get_all("Set-Cookie") or []))
        sid = cookie or found
        if not sid: raise RuntimeError("Blaze sent no session ID")
        self.cookie = f"sessionId={sid[1]}; username={self.user}"

    def get(self, path, **params):
        q = "?" + urllib.parse.urlencode({**params, "_": int(time.time() * 1000)})
        for tried in range(4):
            used = self.cookie
            try:
                with self.send(path, headers={"Cookie": self.cookie}, query=q) as r:
                    return json.load(r) or {}
            except RuntimeError as e:
                if not getattr(e, "expired", False): raise
                if tried == 3: raise RuntimeError(f"{e} (still rejected after 3 new logins)") from None
                time.sleep(tried)  # session was replaced or expired: wait, then log in again
                with self.lock:  # one new login for all workers, not one each
                    if self.cookie == used: self.login()

    def clips(self, day):
        """One row per media clip in the day's rundowns."""
        if self.fake:
            yield from (c for c in json.loads(Path(self.fake).read_text()) if c["start"][:10] == day.isoformat())
            return
        d = day.strftime("%d/%m/%y")
        flt = json.dumps({"fromDate": d, "toDate": d}, separators=(",", ":"))
        wanted = []  # (story id, story name, show start)
        for show in self.get("/shows", filter=flt, channelId=1).get("shows") or []:
            slugs = self.get(f"/shows/{show['id']}/slugs").get("slugs") or []
            for x in [slugs] if isinstance(slugs, dict) else slugs:
                story = x.get("storyId") or {}
                if x.get("deleted") in (1, True) or not story.get("id") or story.get("clipCount") == 0: continue
                wanted.append((story["id"], x.get("slugTitle") or story.get("title") or "", show.get("startTime")))
        new = list(dict.fromkeys(i for i, _, _ in wanted if i not in self.seen))
        log(f"SCAN {d}: {len(wanted)} rundown rows, {len(new)} stories to read")
        with ThreadPoolExecutor(max_workers=6) as pool:
            for i, j in zip(new, pool.map(lambda i: self.get(f"/stories/{i}/clips", clipType="media"), new)):
                self.seen[i] = (j.get("clips") if isinstance(j, dict) else j) or []
        for i, name, start in wanted:
            for c in self.seen[i]:
                yield {"clip": c.get("title") or "", "story": name, "start": start}

def key(name):
    p = Path(name.strip())
    return (p.stem if p.suffix.lower() in MEDIA else p.name).casefold()

def aired(start, now):
    try: st = dt.datetime.fromisoformat(start)
    except (TypeError, ValueError): return False
    if not st.tzinfo: st = st.replace(tzinfo=dt.timezone.utc)
    return now - st > dt.timedelta(minutes=60)

def free_name(story, ext, taken):
    base = "FILE_" + (re.sub(r'[\\/:*?"<>|]+', "", DEL.sub(" ", story)).strip() or "UNTITLED")
    name, n = base + ext, 1
    while name.casefold() in taken:
        n += 1; name = f"{base}_{n:02d}{ext}"
    taken.add(name.casefold())
    return name

def build(clips, playout, edit, now, files=None, matched_only=False):
    by_name = {}
    for c in clips:
        by_name.setdefault(key(DEL.sub(" ", c["clip"])), []).append(c)
    taken = {p.name.casefold() for p in edit.iterdir()} if edit.is_dir() else set()
    out = {"archive": [], "delete": [], "review": []}
    for f in (sorted(playout.rglob("*")) if files is None else files):
        if f.name.startswith(".") or f.suffix.lower() not in MEDIA or (files is None and not f.is_file()): continue
        rows = by_name.get(key(DEL.sub(" ", f.name)), [])
        if matched_only and not rows: continue  # no disk or database work for the rest
        row = {"file": str(f.relative_to(playout)), "gb": round(f.stat().st_size / 1e9, 2),
               "aired": max((c["start"] or "" for c in rows), default=""), "story": rows[0]["story"] if rows else ""}
        marks = {bool(DEL.search(f"{c['story']} {c['clip']} {f.stem}")) for c in rows}
        done = [c for c in rows if aired(c["start"], now)]
        why = ("No Blaze story" if not rows else
               "Not aired yet, or used again later" if len(done) < len(rows) else
               "Stories disagree about (DEL)" if len(marks) > 1 else
               "Still being written" if now.timestamp() - f.stat().st_mtime < 120 else "")
        if why: out["review"].append({**row, "why": why})
        elif True in marks: out["delete"].append({**row, "story": rows[0]["story"]})
        else: out["archive"].append({**row, "story": rows[0]["story"],
                                     "new_name": free_name(rows[0]["story"], f.suffix, taken)})
    return out

@router.get("/api/archive/preview")
def preview(date: str = "", who: Who = Depends(get_who)):
    playout = Path(os.getenv("CLIPSTAGE_ARCHIVE_PLAYOUT", "/Volumes/PLAYOUT"))
    if not playout.is_dir(): raise HTTPException(503, f"{playout} is not mounted")
    try:
        day = dt.date.fromisoformat(date) if date else dt.date.today()
        clips = list(Blaze().clips(day))
    except Exception as e:  # show the reason on screen; never show a half list
        raise HTTPException(502, f"Blaze read failed: {e}")
    return build(clips, playout, Path(os.getenv("CLIPSTAGE_ARCHIVE_EDIT", "/Volumes/EDIT")),
                 dt.datetime.now(dt.timezone.utc))

@router.get("/archive", response_class=HTMLResponse)
def page():
    return (Path(__file__).parent.parent / "frontend" / "archive.html").read_text(encoding="utf-8")
