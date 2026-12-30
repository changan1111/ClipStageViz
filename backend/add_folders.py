import pathlib, shutil
p = pathlib.Path("backend/api.py")
s = p.read_text(encoding="utf-8")
if "/facets/folders" in s:
    print("ALREADY ADDED")
else:
    shutil.copy(p, str(p) + ".bak")
    p.write_text(s.rstrip("\n") + '\n\n@app.get("/facets/folders")\ndef facet_folders(volume: str = "", who: Who = Depends(get_who)):\n    """First-level folders of the chosen volumes (comma list; empty = all), from the index."""\n    vols = [v.strip() for v in volume.split(",") if v.strip()][:100]\n    sql = "SELECT DISTINCT folder FROM docs WHERE hidden = 0 AND folder != \'\'"\n    if vols:\n        sql += f" AND volume IN ({\',\'.join(\'?\' * len(vols))})"\n    return {"folders": sorted((r[0] for r in backend._c().execute(sql, vols)), key=str.casefold)}\n', encoding="utf-8")
    print("ADDED")
