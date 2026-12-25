"""Set up a second machine without a full scan.
   Main machine:    python3 seed.py export
   Second machine:  python3 seed.py import clipstage-seed.zip     (after installing ClipStage)"""
import json, os, sqlite3, subprocess, sys, tempfile, time, zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DATABASES = ["catalog.db", "clipstage_search.db", "clipstage.db"]
FILES = ["editors.json", "schedule.json"]


def indexing():
    try:
        s = json.loads((HERE / "index_status.json").read_text())
        return s["state"] == "running" and time.time() - s["updated_at"] < 600
    except (OSError, ValueError, KeyError):
        return False


def export(target):
    if indexing():
        sys.exit("An index is running. Wait for it to finish, then export.")
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for name in DATABASES:
            if not (HERE / name).exists():
                sys.exit(f"{name} not found - run an index first")
            src, dst = sqlite3.connect(HERE / name), sqlite3.connect(Path(tmp) / name)
            src.backup(dst)
            src.close()
            dst.close()
            z.write(Path(tmp) / name, name)
        for name in FILES:
            if (HERE / name).exists():
                z.write(HERE / name, name)
        z.writestr("seed.json", json.dumps({"os": os.name, "made": time.time()}))
    print(f"Written {target}. It contains accounts and notes: keep it private.")


def services(action):
    for name in ("api", "engine"):
        if os.name == "nt":
            subprocess.run(["schtasks", f"/{'End' if action == 'stop' else 'Run'}", "/TN", f"ClipStage-{name}"],
                           capture_output=True)
        else:
            plist = Path.home() / f"Library/LaunchAgents/com.clipstage.{name}.plist"
            if plist.exists():
                subprocess.run(["launchctl", "unload" if action == "stop" else "load", str(plist)],
                               capture_output=True)


def load(source):
    with zipfile.ZipFile(source) as z:
        if json.loads(z.read("seed.json"))["os"] != os.name:
            sys.exit("Mac and Windows store different paths: seed only between the same kind of machine")
        services("stop")
        for name in DATABASES:
            for suffix in ("", "-wal", "-shm"):
                (HERE / (name + suffix)).unlink(missing_ok=True)
        for name in DATABASES + FILES:
            if name in z.namelist():
                (HERE / name).write_bytes(z.read(name))
    (HERE / "schedule.paused").touch()      # standby: no scheduled jobs until you resume
    (HERE / ".admin_done").touch()
    services("start")
    print("Imported. Schedules are PAUSED. Press Resume on the Manage page when this machine takes over.")


if __name__ == "__main__":
    if sys.argv[1:] == ["export"]:
        export(HERE / "clipstage-seed.zip")
    elif len(sys.argv) == 3 and sys.argv[1] == "import":
        load(Path(sys.argv[2]).resolve())
    else:
        sys.exit(__doc__)
