"""Live health of the machine running ClipStage. Admin only, no licence feature."""
import functools, platform, socket, subprocess, sys, threading, time
from pathlib import Path
import psutil
from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse
from accounts import Who, require_admin

router = APIRouter()

def cpu_model():
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        if sys.platform == "darwin":
            return subprocess.check_output(["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip()
        return next(l.split(":", 1)[1].strip() for l in open("/proc/cpuinfo") if l.startswith("model name"))
    except Exception: return platform.processor() or "Unknown"

@functools.lru_cache(maxsize=1)
def versions():
    try: ff = subprocess.check_output(["ffmpeg", "-version"], text=True, timeout=10).split()[2]
    except Exception: ff = "Not found"
    try: app = (Path(__file__).parent.parent / "VERSION").read_text().strip()
    except OSError: app = "Unknown"
    return app, ff, cpu_model()

def ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1)); return s.getsockname()[0]  # sends nothing
    except OSError: return "Unknown"
    finally: s.close()

def snapshot():
    procs = list(psutil.process_iter(["pid", "name", "memory_info", "create_time"]))
    for p in procs:
        try: p.cpu_percent()
        except psutil.Error: pass
    total, cores = psutil.cpu_percent(interval=1), psutil.cpu_count()
    found, jobs = [], []
    for p in procs:
        try:
            i = p.info
            if i["pid"] == 0: continue
            x = {"name": i["name"] or "?", "cpu": round(p.cpu_percent() / cores, 1),
                 "mb": round(i["memory_info"].rss / 1e6) if i["memory_info"] else 0}
            found.append(x)
            if x["name"].lower().startswith(("ffmpeg", "ffprobe")):
                try:
                    c = p.cmdline(); f = Path(c[c.index("-i") + 1] if "-i" in c else c[-1]).name
                except (psutil.Error, IndexError): f = "Not readable"
                jobs.append({"Process ID": i["pid"], "CPU": f"{x['cpu']}%", "Memory": f"{x['mb']} MB",
                             "Running": f"{round((time.time() - i['create_time']) / 60)} min", "File": f})
        except psutil.Error: pass
    drives = {}
    for d in psutil.disk_partitions(all=sys.platform != "win32"):
        try:
            u = psutil.disk_usage(d.mountpoint)
            if u.total > 1e9: drives["Drive " + d.mountpoint] = {"Name": d.mountpoint, "File system": d.fstype, "Size": f"{u.total / 1e9:.0f} GB",
                "Used": f"{u.used / 1e9:.0f} GB", "Free": f"{u.free / 1e9:.0f} GB", "Used %": f"{u.percent}%"}
        except OSError: pass
    nets, io = {}, psutil.net_io_counters(pernic=True)
    for n, st in psutil.net_if_stats().items():
        c = io.get(n)
        if not c or not (c.bytes_sent or c.bytes_recv): continue
        nets["Network " + n] = {"Name": n, "Status": "Up" if st.isup else "Down", "Link speed": f"{st.speed / 1000:g} Gbps" if st.speed else "Unknown",
            "Sent": f"{c.bytes_sent / 1e9:.2f} GB", "Received": f"{c.bytes_recv / 1e9:.2f} GB"}
    try:
        import archive_ops
        count = {r["status"]: r["n"] for r in archive_ops.rows("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
    except Exception: count = {}
    m, sw, fq = psutil.virtual_memory(), psutil.swap_memory(), psutil.cpu_freq()
    app, ff, model = versions()
    top = lambda k: max(found, key=lambda x: x[k], default={"name": "-", k: 0})
    up = int(time.time() - psutil.boot_time())
    cards = {
        "Machine": {"Name": platform.node(), "OS": f"{platform.system()} {platform.release()}", "Version": platform.version(),
                    "Type": platform.machine(), "IP address": ip(), "Uptime": f"{up // 86400} d {up % 86400 // 3600} h"},
        "Processor": {"Model": model, "Physical cores": psutil.cpu_count(logical=False), "Logical cores": cores,
                      "Speed": f"{fq.current / 1000:.2f} GHz" if fq and fq.current else "Unknown", "Usage": f"{total}%"},
        "Memory": {"Total": f"{m.total / 1e9:.1f} GB", "Used": f"{(m.total - m.available) / 1e9:.1f} GB", "Free": f"{m.available / 1e9:.1f} GB",
                   "Used %": f"{m.percent}%", "Swap used": f"{sw.used / 1e9:.1f} of {sw.total / 1e9:.1f} GB"},
        **drives, **nets,
        "Processes": {"Total": len(found), "FFmpeg": len(jobs), "Python": sum(x["name"].lower().startswith("python") for x in found),
                      "Top CPU": f"{top('cpu')['name']} ({top('cpu')['cpu']}%)", "Top memory": f"{top('mb')['name']} ({top('mb')['mb']} MB)"},
        **{f"FFmpeg job {n}": j for n, j in enumerate(jobs, 1)},
        "ClipStageViz": {"App version": app, "FFmpeg version": ff, "Python version": platform.python_version(),
                         "Queued copies": count.get("queued", 0), "Failed copies": count.get("failed", 0)}}
    return {"cards": cards}

LAST, DATA, BUSY = [0.0], {}, threading.Lock()

def sample():  # scans in the background only while someone has the page open
    try:
        while time.time() - LAST[0] < 30:
            DATA.update(snapshot()); time.sleep(5)
    finally: BUSY.release()

@router.get("/api/system")
def system(admin: Who = Depends(require_admin)):
    if time.time() - LAST[0] > 30: DATA.clear()
    LAST[0] = time.time()
    if BUSY.acquire(blocking=False): threading.Thread(target=sample, daemon=True).start()
    return dict(DATA) or {"loading": True}

@router.get("/system", response_class=HTMLResponse)
def page():
    return (Path(__file__).parent.parent / "frontend" / "system.html").read_text(encoding="utf-8")
