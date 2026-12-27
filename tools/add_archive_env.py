"""Adds missing archive settings to .env. Existing lines are never changed."""
import sys
from pathlib import Path

ENV = Path(__file__).resolve().parent.parent / ".env"
P = "CLIPSTAGE_ARCHIVE_"
WANT = {"BLAZE_URL": "", "BLAZE_USERNAME": "", "BLAZE_PASSWORD_HASH": "",
        P + "REMOVE": "off", P + "AUTO": "off", P + "TIME": "23:00", P + "DAYS": "2",
        P + "INGEST_DAYS": "7", P + "HODS": "", P + "WINDOW": ""}

old = ENV.read_text(encoding="utf-8-sig") if ENV.exists() else ""
have = {l.split("=", 1)[0].strip() for l in old.splitlines() if "=" in l}
new = [f"{k}={v}" for k, v in WANT.items() if k not in have]
if sys.platform == "win32":  # Windows has no /Volumes: ask for the NAS paths
    for k in ("PLAYOUT", "EDIT", "EDIT2", "INGEST"):
        if P + k not in have:
            v = input(f"Folder path for {k} (Enter to skip): ").strip().strip('"')
            if v: new.append(f"{P}{k}={v}")
if new:
    with ENV.open("a", encoding="utf-8") as f:
        f.write(("\n" if old and not old.endswith("\n") else "") + "\n".join(new) + "\n")
print(f"Added {len(new)} line(s) to {ENV}")
if P + "FAKE_BLAZE" in have: print("WARNING: FAKE_BLAZE is set. Remove it on a live machine.")
