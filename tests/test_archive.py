"""Run from the project folder:  python -m pytest tests"""
import os, sys, tempfile, types
from pathlib import Path
import pytest

ROOT = Path(tempfile.mkdtemp()).resolve()
os.environ.update(CLIPSTAGE_VOLUMES_ROOT=str(ROOT), CLIPSTAGE_ARCHIVE_EDIT=str(ROOT / "EDIT"),
                  CLIPSTAGE_ARCHIVE_META=str(ROOT / "meta.db"), CLIPSTAGE_DB=str(ROOT / "clip.db"),
                  CLIPSTAGE_SEARCH_DB=str(ROOT / "search.db"), CLIPSTAGE_DATA_DIR=str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
# login, roles and preview helpers are replaced; the details store and search index are real
class Who:
    def __init__(self, email="admin@x", admin=True): self.email, self.is_admin = email, admin
for name, attrs in (("accounts", {"Who": Who, "get_who": None}),
                    ("archive_ops", {"hod": lambda w: w.is_admin}),
                    ("archive_preview", {"MEDIA": {".mp4", ".mxf", ".mov"}, "log": lambda m: None})):
    sys.modules[name] = types.SimpleNamespace(**attrs)
import store, search_backend, archive_files as a
from fastapi import HTTPException

store.init()
backend = search_backend.get_backend(); backend.setup()
sys.modules["api"] = types.SimpleNamespace(backend=backend, _mirror=backend.update)
a.volumes = lambda: ["EDIT"]
admin, user = Who(), Who("user@x", False)

def clip(rel):
    p = ROOT / "EDIT" / rel
    p.parent.mkdir(parents=True, exist_ok=True); p.write_text(rel); os.utime(p, (1e9, 1e9))
    uid, path = a.search_id("EDIT", rel)
    backend.upsert([{"id": uid, "filename": p.name, "path": path, "volume": "EDIT", "folder": rel.split("/")[0], "ext": "MP4"}])
    return uid

def test_details_are_shared_both_ways():
    uid = clip("S/a.mp4")
    a.set_meta({"volume": "EDIT", "file": "S/a.mp4", "reporter": "Kumar"}, admin)
    assert backend.get(uid)["reporter"] == "Kumar"
    store.set_meta(uid, {"location": "CBE"}, "search@x")
    assert a.get_meta("EDIT", "S/a.mp4", admin)["location"] == "CBE"

def test_rename_updates_search_at_once():
    old = clip("R/old.mp4")
    a.rename({"volume": "EDIT", "file": "R/old.mp4", "name": "new.mp4"}, admin)
    assert backend.get(old) is None
    assert backend.get(a.search_id("EDIT", "R/new.mp4")[0])["filename"] == "new.mp4"

def test_trash_hides_and_restore_shows():
    uid = clip("T/t.mp4")
    a.trash({"volume": "EDIT", "file": "T/t.mp4"}, admin)
    assert backend.get(uid)["hidden"]
    item = next(x for x in a.trashed("EDIT", admin)["items"] if x["file"] == "T/t.mp4")
    a.restore({"volume": "EDIT", "path": item["path"]}, admin)
    assert not backend.get(uid)["hidden"]

def test_folder_rename_keeps_details_and_search():
    clip("F/one/k.mp4")
    a.set_meta({"volume": "EDIT", "file": "F/one/k.mp4", "reporter": "R"}, admin)
    a.rename_dir({"volume": "EDIT", "dir": "F/one", "name": "two"}, admin)
    assert a.get_meta("EDIT", "F/two/k.mp4", admin)["reporter"] == "R"
    assert backend.get(a.search_id("EDIT", "F/two/k.mp4")[0])

def test_folder_access():
    clip("Open/o.mp4"); clip("Closed/c.mp4")
    with pytest.raises(HTTPException): a.set_meta({"volume": "EDIT", "file": "Open/o.mp4"}, user)
    a.set_grants({"email": "user@x", "folders": ["EDIT/Open"]}, admin)
    a.set_meta({"volume": "EDIT", "file": "Open/o.mp4", "reporter": "u"}, user)
    for bad in ("Closed/c.mp4", "Open/../Closed/c.mp4"):
        with pytest.raises(HTTPException): a.trash({"volume": "EDIT", "file": bad}, user)
    with pytest.raises(HTTPException):
        a.move({"volume": "EDIT", "file": "Open/o.mp4", "to_volume": "EDIT", "to_dir": "Closed"}, user)
    with pytest.raises(HTTPException): a.trash_dir({"volume": "EDIT", "dir": "Open"}, user)
    with pytest.raises(HTTPException): a.set_grants({"email": "user@x", "folders": ["EDIT"]}, user)

def test_listing_starts_from_the_index():
    clip("L/l.mp4")
    assert any(x[1] == "L/l.mp4" for x in a.seed("EDIT")["files"])

def listing(**k):
    p = dict(pick="EDIT", q="", kind="", sort="new", limit=2, offset=0, folder="", start="", end="",
             story="", rescan=0, starred=0, find="", who=admin)
    p.update(k); return a.everything(**p)

def test_index_mode_searches_filters_and_pages(monkeypatch):
    for n in "abc": clip(f"Q/0{' abc'.index(n)}-01-2027/zz_{n}.mp4")
    clip("Q_other/zz_d.mp4")
    monkeypatch.setenv("CLIPSTAGE_ARCHIVE_SOURCE", "index")
    r = listing(q="zz_", folder="EDIT/Q")
    assert r["total"] == 3 and [x["file"][-8:] for x in r["files"]] == ["zz_c.mp4", "zz_b.mp4"]
    assert r["tree"]["EDIT/Q"] == 3
    assert listing(q="zz_", folder="EDIT/Q", offset=2)["files"][0]["file"].endswith("zz_a.mp4")
    assert listing(q="zz_", folder="EDIT/Q", find="EDIT/Q/01-01-2027/zz_a.mp4")["offset"] == 2
    assert listing(q="zz_", start="2027-01-02", end="2027-01-02")["total"] == 1
    assert "EDIT" in listing()["state"]
