"""Scheduler service. Runs separately from the web app; the operating system restarts it."""
import sqlite3, sys, threading, time
import scheduler

lock = sqlite3.connect(str(scheduler.BASE_DIR / "engine.lock"), timeout=1)
try:
    lock.execute("BEGIN EXCLUSIVE")          # only one scheduler; released if the process dies
except sqlite3.OperationalError:
    sys.exit("Scheduler is already running")
scheduler.begin()
print("scheduler started", flush=True)
while True:
    (scheduler.BASE_DIR / "engine.heartbeat").touch()
    time.sleep(30)
