"""Dashboard counts from the search index: per volume, per title group, per folder."""
import json, re, sqlite3
from collections import Counter

# A clip joins a group when its file name or notes contain one of these words.
# To change them without editing code, put the same shape in groups.json in the ClipStage folder.
GROUPS = {
 "Political": [
  "modi",
  "cm",
  "mla",
  "mlas",
  "mp",
  "minister",
  "assembly",
  "election",
  "dmk",
  "admk",
  "aiadmk",
  "bjp",
  "congress",
  "tvk",
  "vijay",
  "stalin",
  "eps",
  "annamalai",
  "parliament",
  "govt",
  "cabinet",
  "mps",
  "party",
  "vote",
  "protest",
  "அரசியல்",
  "தேர்தல்",
  "அமைச்சர்",
  "முதல்வர்",
  "சட்டமன்றம்"
 ],
 "Sports": [
  "sports",
  "cricket",
  "ipl",
  "football",
  "hockey",
  "kabaddi",
  "chess",
  "olympic",
  "olympics",
  "stadium",
  "match",
  "tournament",
  "விளையாட்டு",
  "கிரிக்கெட்"
 ],
 "Temple & Festival": [
  "temple",
  "festival",
  "pooja",
  "deepam",
  "xmas",
  "christmas",
  "pongal",
  "diwali",
  "kovil",
  "koil",
  "church",
  "mosque",
  "therottam",
  "கோவில்",
  "கோயில்",
  "திருவிழா",
  "பொங்கல்",
  "தீபாவளி"
 ],
 "Crime & Court": [
  "police",
  "arrest",
  "murder",
  "crime",
  "court",
  "judge",
  "raid",
  "accident",
  "encounter",
  "theft",
  "kolai",
  "kaithu",
  "highcourt",
  "போலீஸ்",
  "காவல்",
  "கைது",
  "கொலை",
  "நீதிமன்றம்",
  "விபத்து"
 ],
 "Weather & Water": [
  "rain",
  "flood",
  "dam",
  "lake",
  "cyclone",
  "weather",
  "water",
  "mazhai",
  "vellam",
  "puyal",
  "river",
  "sea",
  "மழை",
  "வெள்ளம்",
  "புயல்",
  "அணை",
  "ஏரி"
 ],
 "Business & Farming": [
  "price",
  "market",
  "shop",
  "paddy",
  "farmer",
  "farmers",
  "gold",
  "tractor",
  "vilai",
  "vivasayi",
  "vegetable",
  "rate",
  "business",
  "விலை",
  "விவசாயி",
  "சந்தை",
  "தங்கம்"
 ],
 "Civic Issues": [
  "road",
  "drainage",
  "sewage",
  "saakadai",
  "sakkadai",
  "garbage",
  "kuppai",
  "pothole",
  "eb",
  "corporation",
  "municipality",
  "சாலை",
  "சாக்கடை",
  "குப்பை",
  "குடிநீர்",
  "மின்சாரம்"
 ],
 "Education": [
  "school",
  "college",
  "students",
  "exam",
  "result",
  "neet",
  "teacher",
  "university",
  "பள்ளி",
  "கல்லூரி",
  "மாணவர்கள்",
  "தேர்வு"
 ],
 "Health": [
  "hospital",
  "doctor",
  "health",
  "fever",
  "dengue",
  "medical",
  "மருத்துவமனை",
  "மருத்துவர்",
  "காய்ச்சல்"
 ],
 "Transport": [
  "bus",
  "train",
  "railway",
  "metro",
  "airport",
  "flight",
  "traffic",
  "பேருந்து",
  "ரயில்",
  "விமானம்",
  "போக்குவரத்து"
 ],
 "Cinema": [
  "cinema",
  "film",
  "actor",
  "actress",
  "movie",
  "trailer",
  "audio launch",
  "சினிமா",
  "நடிகர்",
  "நடிகை",
  "திரைப்படம்"
 ],
 "Wildlife & Forest": [
  "snake",
  "pambu",
  "paambu",
  "elephant",
  "yaanai",
  "leopard",
  "forest",
  "tiger",
  "monkey",
  "பாம்பு",
  "யானை",
  "சிறுத்தை",
  "வனம்"
 ]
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
