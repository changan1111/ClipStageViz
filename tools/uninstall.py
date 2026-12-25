"""Removes this ClipStage (port 8000) only. Data is kept unless you type DELETE."""
import os, shutil, subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
if os.name == "nt":
    for name in ("api", "engine", "mount"):
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", f"ClipStage-{name}"])
    subprocess.run(["powershell", "-NoProfile", "-Command", "Get-CimInstance Win32_Process | "
                    f"? {{ $_.CommandLine -like '*{HERE}*' -and $_.ProcessId -ne {os.getpid()} }} | "
                    "% { taskkill /T /F /PID $_.ProcessId }"])
else:
    for name in ("api", "engine"):
        plist = Path.home() / f"Library/LaunchAgents/com.clipstage.{name}.plist"
        subprocess.run(["launchctl", "unload", str(plist)])
        plist.unlink(missing_ok=True)
    shutil.rmtree(Path.home() / "Applications/ClipStage Drag.app", ignore_errors=True)
shutil.rmtree(HERE / ".venv", ignore_errors=True)
if input("Type DELETE to also erase accounts, notes and indexes (Enter keeps them): ") == "DELETE":
    for pattern in ("*.db*", "*.jsonl", ".admin_done", "schedule.*"):
        for f in HERE.glob(pattern):
            f.unlink()
    shutil.rmtree(HERE / "backups", ignore_errors=True)
print("Uninstalled. You can now delete this folder.")
