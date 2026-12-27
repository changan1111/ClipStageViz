"""Licence check: an Ed25519-signed key tied to this host's Client ID."""
import base64, hashlib, json, subprocess, sys
from datetime import date
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PUBLIC_KEY = "YDfmLQF+rDEMSFQiJS2LIgXtwtAGT2pWE8jMZINBGYE="   # written by the vendor tool: keygen.py init
FILE = Path(__file__).resolve().parent.parent / "license.key"
FEATURES = ("search", "notes", "staging", "delete", "schedule", "users", "archive")


def _machine():
    if sys.platform == "win32":
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            return winreg.QueryValueEx(k, "MachineGuid")[0]
    if sys.platform == "darwin":
        out = subprocess.run(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                             capture_output=True, text=True).stdout
        return out.split('"IOPlatformUUID" = "')[1].split('"')[0]
    return Path("/etc/machine-id").read_text().strip()


def client_id():
    h = hashlib.sha256(("clipstage:" + _machine()).encode()).hexdigest()[:16].upper()
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


def _decode(key):
    body, sig = ["".join(x.split()) for x in key.split(".")]
    raw = base64.urlsafe_b64decode(body)
    Ed25519PublicKey.from_public_bytes(base64.b64decode(PUBLIC_KEY)).verify(base64.urlsafe_b64decode(sig), raw)
    return json.loads(raw)


def check(key=None):
    """Returns (licence dict or None, reason)."""
    if not PUBLIC_KEY:
        return None, "The vendor public key has not been set"
    try:
        lic = _decode(key if key is not None else FILE.read_text())
    except FileNotFoundError:
        return None, "Not activated"
    except Exception:
        return None, "The licence key is not valid"
    if lic["c"] != client_id():
        return None, "This key belongs to another machine"
    if lic["e"] and date.today().isoformat() > lic["e"]:
        return None, "The licence expired on " + lic["e"]
    return lic, ""


def features():
    lic = check()[0]
    return set(lic["f"]) if lic else set()


def has(name):
    return name in features()


def activate(key):
    lic, why = check(key)
    if lic:
        FILE.write_text(key.strip())
    return why


RULES = (("archive", r"\w+ /(api/)?archive"),
         ("delete", r"DELETE /clip/|\w+ /admin/(restore|hidden)"),
         ("notes", r"\w+ /(clip/[^/]+/notes|clips/bulk-notes|meta/)"),
         ("staging", r"\w+ /(stage|staging|lock|check-conflicts|check-exists)"),
         ("search", r"\w+ /(search|facets|volumes|thumb|scrub|stream)"),
         ("schedule", r"\w+ /admin/(schedule|run$|stop$|resume|approve-prune)"),
         ("users", r"POST /admin/users"))


def needed(method, path):
    import re
    return next((f for f, rx in RULES if re.match(rx, method + " " + path)), None)


PAGE = """<!doctype html><meta charset="utf-8"><title>Activate ClipStage</title>
<body style="font-family:system-ui;max-width:520px;margin:60px auto;padding:0 16px">
<h2>Activate ClipStage</h2><p>Send this Client ID to your supplier:</p><h3 id="c"></h3>
<textarea id="k" rows="6" style="width:100%" placeholder="Paste the licence key"></textarea>
<p><button onclick="go()">Activate</button> <span id="m"></span></p>
<script>const $=i=>document.getElementById(i);
fetch('/license/status').then(r=>r.json()).then(d=>{$('c').textContent=d.client_id;$('m').textContent=d.reason});
async function go(){const r=await fetch('/license/activate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key:$('k').value})});
const d=await r.json();if(d.reason)$('m').textContent=d.reason;else location.href='/'}</script>"""
