"""Live health of the machine running ClipStage. Admin only, no licence feature."""
import platform, time
from pathlib import Path
import psutil
from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse
from accounts import Who, require_admin

router = APIRouter()

@router.get("/api/system")
def system(admin: Who = Depends(require_admin)):
    procs = list(psutil.process_iter(["pid", "name", "memory_info", "create_time"]))
    for p in procs:
        try: p.cpu_percent()
        except psutil.Error: pass
    total = psutil.cpu_percent(interval=1)
    found = []
    for p in procs:
        try:
            i = p.info
            found.append({"pid": i["pid"], "name": i["name"] or "?", "cpu": round(p.cpu_percent() / psutil.cpu_count(), 1),
                          "mb": round(i["memory_info"].rss / 1e6) if i["memory_info"] else 0,
                          "mins": round((time.time() - i["create_time"]) / 60) if i["create_time"] else 0})
        except psutil.Error: pass
    found = [x for x in found if x["pid"] != 0]
    disks = []
    for d in psutil.disk_partitions(all=True):
        try:
            u = psutil.disk_usage(d.mountpoint)
            if u.total > 1e9: disks.append({"path": d.mountpoint, "gb": round(u.total / 1e9), "free": round(u.free / 1e9), "percent": u.percent})
        except OSError: pass
    m, n = psutil.virtual_memory(), psutil.net_io_counters()
    return {"host": platform.node(), "os": platform.platform(), "cores": psutil.cpu_count(), "cpu": total,
            "ram_gb": round(m.total / 1e9, 1), "ram_used": m.percent, "up_hours": round((time.time() - psutil.boot_time()) / 3600, 1),
            "sent_gb": round(n.bytes_sent / 1e9, 2), "recv_gb": round(n.bytes_recv / 1e9, 2), "processes": len(found),
            "ffmpeg": [x for x in found if x["name"].lower().startswith(("ffmpeg", "ffprobe"))],
            "top": sorted(found, key=lambda x: (x["cpu"], x["mb"]), reverse=True)[:15], "disks": disks}

@router.get("/system", response_class=HTMLResponse)
def page():
    return (Path(__file__).parent.parent / "frontend" / "system.html").read_text(encoding="utf-8")
