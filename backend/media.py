"""Clip duration via FFprobe."""
import json, subprocess
from clipstage_config import FFPROBE, env_int

PROBE_TIMEOUT = env_int("CLIPSTAGE_PROBE_TIMEOUT", 30)


def get_duration(fpath: str):
    """
    Returns (duration_str, definitive).
    definitive=False → tool problem (ffprobe couldn't be launched): try again next run.
    definitive=True  → we got an answer, or it timed out / is unreadable (R3D/BRAW):
                       remember it and don't re-probe unless the file changes
                       (use --reprobe to retry).
    """
    try:
        r = subprocess.run(
            [FFPROBE, "-v", "error",
             "-show_entries", "format=duration:stream=duration",
             "-of", "json", fpath],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return "", True          # too slow to read — remember it, don't retry every run
    except Exception:
        return "", False         # tool problem (ffprobe missing etc.) — retry next run

    if r.returncode != 0:
        return "", True
    try:
        data = json.loads(r.stdout)
    except Exception:
        return "", True

    candidates = [(data.get("format") or {}).get("duration")]
    candidates += [s.get("duration") for s in data.get("streams", [])]
    for raw in candidates:
        try:
            secs = float(raw)
        except (TypeError, ValueError):
            continue
        if secs > 0:
            h, m, s = int(secs // 3600), int(secs % 3600 // 60), int(secs % 60)
            return f"{h:02d}:{m:02d}:{s:02d}", True
    return "", True
