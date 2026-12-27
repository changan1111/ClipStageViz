"""Creates ~/archive-test with sample files and a fake Blaze rundown."""
import datetime as dt, json, os, shutil, subprocess
from pathlib import Path
t = Path.home() / "archive-test"
if "--reset" in __import__("sys").argv: shutil.rmtree(t, ignore_errors=True)
for k in ("PLAYOUT", "EDIT", "INGEST"): (t / k).mkdir(parents=True, exist_ok=True)
def make(p):
    if shutil.which("ffmpeg"):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=2:s=720x576:r=25", "-f", "lavfi", "-i", "sine=d=2:r=48000",
                        "-c:v", "mpeg2video", "-c:a", "pcm_s16le", "-shortest", str(p)], check=True)
    else: p.write_bytes(os.urandom(100_000))
    os.utime(p, (p.stat().st_atime - 600, p.stat().st_mtime - 600))
for n in ("ELECTION", "RAIN", "NOT IN BLAZE", "TRAFFIC 1", "TRAFFIC 2"): make(t / "PLAYOUT" / f"{n}.mxf")
make(t / "INGEST" / "CAMERA 1.mxf")
start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).isoformat()
rows = [{"clip": c, "story": s, "start": start} for c, s in
        (("ELECTION", "ELECTION RESULT"), ("RAIN", "RAIN UPDATE (DEL)"), ("TRAFFIC 1", "TRAFFIC"), ("TRAFFIC 2", "TRAFFIC"))]
(t / "blaze.json").write_text(json.dumps(rows, indent=1))
print("Add these lines to .env:")
for k in ("PLAYOUT", "EDIT", "INGEST"): print(f"CLIPSTAGE_ARCHIVE_{k}={t / k}")
print(f"CLIPSTAGE_ARCHIVE_DB={t / 'archive.db'}\nCLIPSTAGE_ARCHIVE_FAKE_BLAZE={t / 'blaze.json'}\nCLIPSTAGE_ARCHIVE_REMOVE=off\nCLIPSTAGE_ARCHIVE_INGEST_DAYS=0")
