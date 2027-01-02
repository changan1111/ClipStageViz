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

def test_clip_being_edited_cannot_be_changed():
    uid = clip("L/locked.mp4")
    (ROOT / "EDIT" / "Dest").mkdir(exist_ok=True)
    os.utime(ROOT / "EDIT" / "L", (1e9, 1e9))
    store.acquire_lock(uid, "Ravi")
    one = {"volume": "EDIT", "file": "L/locked.mp4"}
    for call in (lambda: a.rename({**one, "name": "new.mp4"}, admin),
                 lambda: a.move({**one, "to_volume": "EDIT", "to_dir": "Dest"}, admin),
                 lambda: a.trash(one, admin),
                 lambda: a.rename_dir({"volume": "EDIT", "dir": "L", "name": "L2"}, admin),
                 lambda: a.trash_dir({"volume": "EDIT", "dir": "L"}, admin)):
        with pytest.raises(HTTPException) as e: call()
        assert e.value.status_code == 409 and "Ravi" in e.value.detail
        assert (ROOT / "EDIT" / "L/locked.mp4").is_file()
    store.release_lock(uid, "Ravi")
    a.rename({**one, "name": "new.mp4"}, admin)
    assert (ROOT / "EDIT" / "L/new.mp4").is_file()

def pair(tmp_path):
    src, dst = tmp_path / "a.mp4", tmp_path / "b.mp4"
    src.write_text("A")
    return src, dst

@pytest.mark.parametrize("unsupported", [False, True])  # True = share without exclusive rename
def test_rename_never_replaces(tmp_path, monkeypatch, unsupported):
    if unsupported: monkeypatch.setattr(a, "native_rename", lambda s, t: a.errno.ENOTSUP)
    src, dst = pair(tmp_path)
    dst.write_text("B")
    with pytest.raises(HTTPException) as e: a.rename_new(src, dst)
    assert e.value.status_code == 409 and src.read_text() == "A" and dst.read_text() == "B"
    dst.unlink()
    a.rename_new(src, dst)
    assert dst.read_text() == "A" and not src.exists()

def test_failed_fallback_leaves_no_empty_file(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "native_rename", lambda s, t: a.errno.ENOTSUP)
    def refuse(*_): raise OSError(a.errno.EACCES, "refused")
    src, dst = pair(tmp_path)
    monkeypatch.setattr(a.os, "rename", refuse)
    with pytest.raises(OSError): a.rename_new(src, dst)
    assert src.read_text() == "A" and not dst.exists()

def test_editor_trash_needs_admin_approval():
    clip("Ap/x.mp4")
    a.set_grants({"email": "user@x", "folders": ["EDIT/Ap"]}, admin)
    one = {"volume": "EDIT", "file": "Ap/x.mp4"}
    assert a.trash(one, user)["pending"] and a.trash(one, user)["pending"]
    items = [r for r in a.approvals(admin)["items"] if r["path"] == "Ap/x.mp4"]
    assert len(items) == 1 and (ROOT / "EDIT" / "Ap/x.mp4").is_file()
    with pytest.raises(HTTPException): a.decide({"ids": [items[0]["id"]], "approve": True}, user)
    assert a.decide({"ids": [items[0]["id"]], "approve": True}, admin)["done"] == 1
    assert not (ROOT / "EDIT" / "Ap/x.mp4").exists()
    with pytest.raises(HTTPException): a.empty_trash({"volume": "EDIT"}, user)

def test_queue_runs_and_reports_failures():
    clip("J/one.mp4"); clip("J/two.mp4"); clip("J/out/two.mp4")
    os.utime(ROOT / "EDIT" / "J", (1e9, 1e9))
    files = [{"volume": "EDIT", "file": f"J/{n}.mp4"} for n in ("one", "two")]
    a.add_jobs({"mode": "copy", "files": files, "to_volume": "EDIT", "to_dir": "J/out"}, admin)
    while a.run_next(): pass
    done = {r["file"]: r["status"] for r in a.jobs(admin)["items"]}
    assert done == {"J/one.mp4": "done", "J/two.mp4": "failed"}
    assert (ROOT / "EDIT" / "J/out/one.mp4").is_file() and (ROOT / "EDIT" / "J/one.mp4").is_file()

def test_protected_folders_block_editors_only():
    clip("G/OnAir/p.mp4"); clip("G/ok.mp4")
    os.utime(ROOT / "EDIT" / "G", (1e9, 1e9))
    a.set_grants({"email": "user@x", "folders": ["EDIT"]}, admin)
    inner = {"volume": "EDIT", "file": "G/OnAir/p.mp4"}
    for call in (lambda: a.trash(inner, user),
                 lambda: a.rename({**inner, "name": "q.mp4"}, user),
                 lambda: a.move({**inner, "to_volume": "EDIT", "to_dir": "G"}, user),
                 lambda: a.move({"volume": "EDIT", "file": "G/ok.mp4", "to_volume": "EDIT", "to_dir": "G/OnAir"}, user),
                 lambda: a.add_jobs({"mode": "move", "files": [inner], "to_volume": "EDIT", "to_dir": "G"}, user),
                 lambda: a.rename_dir({"volume": "EDIT", "dir": "G/OnAir", "name": "x"}, user),
                 lambda: a.trash_dir({"volume": "EDIT", "dir": "G"}, user)):  # holds a protected folder
        with pytest.raises(HTTPException) as e: call()
        assert e.value.status_code == 403 and "protected" in e.value.detail
    assert a.trash({"volume": "EDIT", "file": "G/ok.mp4"}, user)["pending"]
    a.rename({**inner, "name": "q.mp4"}, admin)
    assert (ROOT / "EDIT" / "G/OnAir/q.mp4").is_file()
