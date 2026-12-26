"""Dashboard counts from the search index: per volume, per title group, per folder."""
import json, re, sqlite3
from collections import Counter

# A clip joins a group when its file name or notes contain one of these words.
# To change them without editing code, put the same shape in groups.json in the ClipStage folder.
GROUPS = {
    "Political": ["modi", "cm", "mla", "mlas", "mp", "minister", "assembly", "election", "dmk", "admk", "aiadmk",
                  "bjp", "congress", "tvk", "vijay", "stalin", "eps", "annamalai", "parliament", "govt"],
    "Sports": ["sports", "cricket", "ipl", "football", "hockey", "kabaddi", "chess", "olympic", "olympics", "stadium"],
    "Temple & Festival": ["temple", "festival", "pooja", "deepam", "xmas", "christmas", "pongal", "diwali"],
    "Crime & Court": ["police", "arrest", "murder", "crime", "court", "judge", "raid", "accident", "encounter"],
    "Weather & Water": ["rain", "flood", "dam", "lake", "cyclone", "weather", "water"],
    "Business & Farming": ["price", "market", "shop", "paddy", "farmer", "farmers", "gold", "tractor"],
}


def collect(db_path, base_dir, group="", volume="", folder="", q="", offset=0):
    """Counts for the dashboard. With a filter, also lists matching clips, 200 at a time from offset."""
    matches, total = [], 0
    terms = q.lower().split()
    groups = GROUPS
    try:
        groups = json.loads((base_dir / "groups.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    words = {g: [f" {w.lower()} " for w in ws] for g, ws in groups.items()}
    split = re.compile(r"[\s_\-.,()\[\]/\\]+")
    vols, table, folders = {}, {}, Counter()
    days, picks, recent = Counter(), {}, []
    db = sqlite3.connect(db_path, timeout=10)
    try:
        for vol, folder_name, ext, size, name, notes, uid, date, duration, path in db.execute(
                "SELECT volume, folder, ext, size_mb, filename, notes, id, date, duration, path FROM docs "
                "WHERE hidden=0 ORDER BY date DESC"):
            clip = {"id": uid, "name": name, "date": date, "duration": duration, "volume": vol, "path": path}
            if len(recent) < 6:
                recent.append(clip)
            days[date] += 1
            v = vols.setdefault(vol, {"clips": 0, "size_mb": 0.0, "types": Counter()})
            v["clips"] += 1
            v["size_mb"] += float(size or 0)
            v["types"][ext] += 1
            folders[f"{vol} / {folder_name}"] += 1
            text = " " + split.sub(" ", f"{name} {notes or ''}".lower()) + " "
            found = [g for g, ws in words.items() if any(w in text for w in ws)]
            if ((group or volume or folder) and (not group or group in (found or ["Other"]))
                    and (not volume or vol == volume) and (not folder or f"{vol} / {folder_name}" == folder)
                    and all(t in name.lower() for t in terms)):
                total += 1
                if total > offset and len(matches) < 200:
                    matches.append(clip)
            for g in found or ["Other"]:
                table.setdefault(g, Counter())[vol] += 1
                if len(picks.setdefault(g, [])) < 6:
                    picks[g].append(clip)
    finally:
        db.close()
    return {"volumes": vols, "groups": table, "folders": folders.most_common(8),
            "clips": matches, "total": total, "recent": recent, "picks": picks, "days": sorted(days.items())[-30:]}
