"""Local accounts with roles (AirCast style), stored in clipstage.db. Replaces Supabase."""
import hashlib, hmac, json, os, secrets, sys, time
from dataclasses import dataclass
from datetime import date
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
import store
from licensing import FEATURES
from clipstage_config import BASE_DIR

ROLES = ("admin", "editor")
COOKIE = "clipstage_access_token"
DAYS = max(1, int(os.environ.get("CLIPSTAGE_REFRESH_DAYS") or 7))
router = APIRouter()
_fails: dict = {}


def db():
    c = store._conn()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, pw TEXT NOT NULL,
      role TEXT NOT NULL, editor_name TEXT NOT NULL DEFAULT '', valid_through TEXT NOT NULL DEFAULT '',
      active INTEGER NOT NULL DEFAULT 1, must_change INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER, expires REAL);""")
    if "features" not in [r[1] for r in c.execute("PRAGMA table_info(users)")]:
        with c:
            c.execute("ALTER TABLE users ADD COLUMN features TEXT NOT NULL DEFAULT '*'")
    return c


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    return salt.hex() + ":" + hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def check_pw(pw, stored):
    return hmac.compare_digest(hash_pw(pw, bytes.fromhex(stored.split(":")[0])), stored)


def policy(pw):
    if len(pw) < 10 or pw.lower() == pw or pw.upper() == pw or not any(x.isdigit() for x in pw):
        raise HTTPException(422, "Password needs 10+ characters with upper case, lower case and a digit")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def usable(u):
    return bool(u and u["active"] and (not u["valid_through"] or date.today().isoformat() <= u["valid_through"]))


@dataclass(frozen=True)
class Who:
    id: int
    email: str
    role: str
    valid_through: date
    editor_name: str
    must_change: bool

    @property
    def is_admin(self):
        return self.role == "admin"


def _who(u):
    return Who(u["id"], u["email"], u["role"], date.fromisoformat(u["valid_through"] or "9999-12-31"),
               u["editor_name"], bool(u["must_change"]))


def _current_identity(token):
    u = db().execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires>?",
                     (digest(token), time.time())).fetchone()
    return _who(u) if usable(u) else None


def _bearer_token(header):
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


def allowed(user_id):
    """Features this user may use. Admins get everything the licence has."""
    u = db().execute("SELECT role, features FROM users WHERE id=?", (user_id,)).fetchone()
    return set(FEATURES) if u["role"] == "admin" or u["features"] == "*" else set(u["features"].split(","))


def get_who(request: Request) -> Who:
    who = getattr(request.state, "who", None)
    if not who:
        raise HTTPException(401, "Login required or account expired")
    return who


def require_admin(who: Who = Depends(get_who)) -> Who:
    if not who.is_admin:
        raise HTTPException(403, "Admin login required")
    return who


def info(w, seconds):
    return {"username": w.email, "role": w.role, "editor_name": w.editor_name, "expires_in": int(seconds),
            "valid_through": w.valid_through.isoformat(), "must_change_password": w.must_change}


@router.post("/auth/login")
def login(request: Request, payload: dict = Body(...)):
    email = str(payload.get("email", "")).strip().lower()
    key = (request.client.host if request.client else "?", email)
    _fails[key] = [t for t in _fails.get(key, []) if time.time() - t < 300]
    if len(_fails[key]) >= 5:
        raise HTTPException(429, "Too many failed attempts - wait a few minutes")
    c = db()
    u = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not usable(u) or not check_pw(str(payload.get("password", "")), u["pw"]):
        _fails[key].append(time.time())
        raise HTTPException(401, "Incorrect email or password")
    token = secrets.token_urlsafe(32)
    with c:
        c.execute("INSERT INTO sessions VALUES(?,?,?)", (digest(token), u["id"], time.time() + DAYS * 86400))
    store.audit(email, "login", u["role"])
    out = JSONResponse(info(_who(u), DAYS * 86400))
    out.set_cookie(COOKIE, token, max_age=DAYS * 86400, httponly=True, samesite="lax",
                   secure=os.environ.get("CLIPSTAGE_COOKIE_SECURE") == "1" or request.url.scheme == "https")
    return out


@router.post("/auth/refresh")
def refresh(request: Request):
    token = request.cookies.get(COOKIE, "")
    w = _current_identity(token) if token else None
    if not w:
        raise HTTPException(401, "Please sign in again")
    exp = db().execute("SELECT expires FROM sessions WHERE token=?", (digest(token),)).fetchone()[0]
    return info(w, exp - time.time())


@router.post("/auth/logout")
def logout(request: Request):
    c = db()
    with c:
        c.execute("DELETE FROM sessions WHERE token=?", (digest(request.cookies.get(COOKIE, "")),))
    out = JSONResponse({"ok": True})
    out.delete_cookie(COOKIE)
    return out


@router.post("/auth/password")
def change_password(payload: dict = Body(...), who: Who = Depends(get_who)):
    c, new = db(), str(payload.get("new", ""))
    u = c.execute("SELECT pw FROM users WHERE id=?", (who.id,)).fetchone()
    if not check_pw(str(payload.get("current", "")), u["pw"]):
        raise HTTPException(401, "Current password is wrong")
    policy(new)
    with c:
        c.execute("UPDATE users SET pw=?, must_change=0 WHERE id=?", (hash_pw(new), who.id))
    return {"ok": True}


def add_editor(name):
    """Keep editors.json (staging folders) in step with accounts."""
    if not name:
        return
    if name in (".", "..") or "/" in name or "\\" in name or len(name) > 64:
        raise HTTPException(422, "Editor name cannot contain slashes")
    f = BASE_DIR / "editors.json"
    data = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"editors": []}
    if name not in data["editors"]:
        data["editors"].append(name)
        f.write_text(json.dumps(data, indent=2), encoding="utf-8")


@router.get("/admin/users")
def users(admin: Who = Depends(require_admin)):
    rows = db().execute("SELECT id,email,role,editor_name,valid_through,active,features FROM users ORDER BY email")
    return {"items": [dict(r) for r in rows]}


@router.post("/admin/users")
def save_user(payload: dict = Body(...), admin: Who = Depends(require_admin)):
    """Create (no id) or update (id). A password here is temporary."""
    c, uid = db(), payload.get("id")
    old = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone() if uid else None
    if uid and not old:
        raise HTTPException(404, "User not found")
    v = dict(old) if old else {"email": "", "role": "editor", "editor_name": "", "valid_through": "",
                               "active": 1, "pw": "", "must_change": 1}
    for k in ("email", "role", "editor_name", "valid_through"):
        if k in payload:
            v[k] = str(payload[k]).strip()
    v["email"], v["active"] = v["email"].lower(), int(bool(payload.get("active", v["active"])))
    if v["role"] not in ROLES or "@" not in v["email"]:
        raise HTTPException(422, "Enter an email and a role of admin or editor")
    if v["valid_through"]:
        try:
            date.fromisoformat(v["valid_through"])
        except ValueError:
            raise HTTPException(422, "Valid until must be YYYY-MM-DD")
    if uid == admin.id and (not usable(v) or v["role"] != "admin"):
        raise HTTPException(409, "You cannot disable or demote your own account")
    password = str(payload.get("password", ""))
    if password or not old:
        policy(password)
        v["pw"], v["must_change"] = hash_pw(password), 1
    add_editor(v["editor_name"])
    if old and "features" in payload:
        with c:
            c.execute("UPDATE users SET features=? WHERE id=?",
                      (",".join(f for f in FEATURES if f in payload["features"]), uid))
    cols = ["email", "pw", "role", "editor_name", "valid_through", "active", "must_change"]
    if not old:  # a new Editor starts with Search only; Admin ticks the rest
        wanted = payload.get("features") or ["search"]
        v["features"] = "*" if v["role"] == "admin" else ",".join(f for f in FEATURES if f in wanted)
        cols.append("features")
    if not old and c.execute("SELECT 1 FROM users WHERE email=?", (v["email"],)).fetchone():
        raise HTTPException(409, "That email already exists")
    with c:
        if old:
            c.execute(f"UPDATE users SET {','.join(k + '=?' for k in cols)} WHERE id=?",
                      [v[k] for k in cols] + [uid])
            if password or not v["active"]:
                c.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        else:
            c.execute(f"INSERT INTO users({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [v[k] for k in cols])
    store.audit(admin.email, "user-saved", v["email"])
    return {"ok": True}


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "create-admin":
        sys.exit("usage: python accounts.py create-admin you@example.com")
    import getpass
    pw = getpass.getpass("Password: ")
    policy(pw)
    with db() as c:
        c.execute("INSERT INTO users(email,pw,role,must_change) VALUES(?,?,'admin',0)",
                  (sys.argv[2].lower(), hash_pw(pw)))
    print("Admin created")
