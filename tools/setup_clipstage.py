"""One-click setup for Mac and Windows. Safe to run again: saved answers become the defaults."""
import getpass, json, os, secrets, shutil, socket, subprocess, sys, time, urllib.request, venv, webbrowser
from pathlib import Path
from envtool import get, set_values

HERE, WIN = Path(__file__).resolve().parent.parent, os.name == "nt"
PY = HERE / ".venv" / ("Scripts/python.exe" if WIN else "bin/python")
ENV = HERE / ".env"


def run(*cmd, check=True, **kw):
    return subprocess.run([str(c) for c in cmd], cwd=HERE, check=check, **kw)


def ask(label, key, default="", secret=False):
    old = get(ENV, key) or default
    if old.startswith("CHANGE_ME") or old.endswith("XXX"):
        old = default
    hint = (" [saved]" if old else "") if secret else (f" [{old}]" if old else "")
    value = (getpass.getpass if secret else input)(f"  {label}{hint}: ").strip() or old
    set_values(ENV, {key: value})
    return value


def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def settings():
    while True:
        print("\nSettings (Enter keeps the value in brackets)")
        host = ask("NAS address, IP or name (empty = no NAS login)", "CLIPSTAGE_NAS_HOST")
        if host:
            ask("NAS domain (empty if none)", "CLIPSTAGE_NAS_DOMAIN")
            ask("NAS username", "CLIPSTAGE_NAS_USER")
            ask("NAS password (hidden)", "CLIPSTAGE_NAS_PASSWORD", secret=True)
        ask("Volumes to index, comma separated", "CLIPSTAGE_SCAN_VOLUMES",
            "EDIT,EDIT2,INGEST,PLAYOUT,DIGITAL,SHARE FOLDER,TRANSCODER")
        ask("This computer's address as editors see it", "CLIPSTAGE_SMB_HOST", lan_ip())
        ask("ClipStage web port", "CLIPSTAGE_API_PORT", "8000")
        ask("Staging folder", "CLIPSTAGE_STAGING_PATH", "C:/ClipStage-Staging" if WIN else "/Users/Shared/staging")
        ask("Staging share name", "CLIPSTAGE_STAGING_SHARE", "staging")
        file = HERE / "editors.json"
        try:
            now = ",".join(json.loads(file.read_text())["editors"])
        except (OSError, ValueError, KeyError):
            now = "EDITOR1,EDITOR2"
        names = input(f"  Editor names, comma separated [{now}]: ").strip() or now
        file.write_text(json.dumps({"editors": [n.strip() for n in names.split(",") if n.strip()]}))
        if host:
            try:
                socket.create_connection((host, 445), 5).close()
                print("  NAS answers on port 445 (SMB).")
            except OSError:
                print("  WARNING: NAS does not answer on port 445 (SMB).")
        print("\nPlease check your entries")
        for label, key in (("NAS address", "NAS_HOST"), ("NAS domain", "NAS_DOMAIN"), ("NAS user", "NAS_USER"),
                           ("Volumes", "SCAN_VOLUMES"), ("This computer", "SMB_HOST"), ("Port", "API_PORT"),
                           ("Staging folder", "STAGING_PATH"), ("Staging share", "STAGING_SHARE")):
            print(f"    {label:16}{get(ENV, 'CLIPSTAGE_' + key) or '-'}")
        print(f"    {'NAS password':16}{'saved' if get(ENV, 'CLIPSTAGE_NAS_PASSWORD') else '-'}")
        print(f"    {'Editors':16}{names}")
        if input("\nCorrect? Enter = continue, E = edit: ").strip().lower() != "e":
            return


def windows_system(port):
    host, user, pw = (get(ENV, "CLIPSTAGE_NAS_" + k) for k in ("HOST", "USER", "PASSWORD"))
    domain = get(ENV, "CLIPSTAGE_NAS_DOMAIN")
    root = Path(get(ENV, "CLIPSTAGE_VOLUMES_ROOT", "C:/Volumes"))
    root.mkdir(parents=True, exist_ok=True)
    if host:
        if user and pw:
            run("cmdkey", f"/add:{host}", f"/user:{domain + chr(92) if domain else ''}{user}", f"/pass:{pw}")
        for v in filter(None, (x.strip() for x in get(ENV, "CLIPSTAGE_SCAN_VOLUMES").split(","))):
            link = root / v
            if link.is_symlink():
                os.rmdir(link)
            if not link.exists():
                run("cmd", "/c", "mklink", "/D", link, f"\\\\{host}\\{v}", check=False)
            print(f"  {v}: {'reachable' if link.exists() and os.path.isdir(link) else 'NOT REACHABLE'}")
    path, share = get(ENV, "CLIPSTAGE_STAGING_PATH"), get(ENV, "CLIPSTAGE_STAGING_SHARE")
    Path(path).mkdir(parents=True, exist_ok=True)
    epw = get(ENV, "CLIPSTAGE_EDITOR_SHARE_PASSWORD") or "Cs1!" + secrets.token_urlsafe(12)
    set_values(ENV, {"CLIPSTAGE_EDITOR_SHARE_USER": "clipstage-editor", "CLIPSTAGE_EDITOR_SHARE_PASSWORD": epw})
    ps = r"""$u='clipstage-editor'; $p=ConvertTo-SecureString $env:EPW -AsPlainText -Force
if (Get-LocalUser $u -EA SilentlyContinue) { Set-LocalUser $u -Password $p } else { New-LocalUser $u -Password $p -PasswordNeverExpires | Out-Null }
if (-not (Get-SmbShare $env:SHARE -EA SilentlyContinue)) { New-SmbShare -Name $env:SHARE -Path $env:SPATH -ReadAccess $u | Out-Null }
icacls $env:SPATH /grant "${u}:(OI)(CI)RX" | Out-Null
Remove-NetFirewallRule -DisplayName "ClipStage $env:PORT" -EA SilentlyContinue
New-NetFirewallRule -DisplayName "ClipStage $env:PORT" -Direction Inbound -Action Allow -Protocol TCP -LocalPort $env:PORT | Out-Null
reg add HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock /v AllowDevelopmentWithoutDevLicense /t REG_DWORD /d 1 /f | Out-Null"""
    run("powershell", "-NoProfile", "-Command", ps, check=False,
        env={**os.environ, "EPW": epw, "SHARE": share, "SPATH": str(Path(path)), "PORT": port})
    print(f"  Editors connect with user clipstage-editor, password {epw} (saved in .env)")


def windows_extras(port):
    public = "Get-NetConnectionProfile | ? NetworkCategory -eq 'Public'"
    found = run("powershell", "-NoProfile", "-Command", public, capture_output=True, text=True).stdout.strip()
    if found and input("  Network is Public, which blocks file sharing. Switch to Private? [Y/n]: ").lower() != "n":
        run("powershell", "-NoProfile", "-Command", public + " | Set-NetConnectionProfile -NetworkCategory Private", check=False)
    run("powershell", "-NoProfile", "-Command",
        "Get-NetFirewallRule -Group '@FirewallAPI.dll,-28502' | Enable-NetFirewallRule", check=False)
    if get(ENV, "CLIPSTAGE_NAS_HOST"):   # reconnect check every 5 minutes, no window
        root = get(ENV, "CLIPSTAGE_VOLUMES_ROOT", "C:/Volumes").replace("/", "\\")
        bat = HERE / "run-mount.bat"
        bat.write_text("@echo off\n" + "".join(
            f'dir "{root}\\{v.strip()}" >nul 2>&1 || echo %date% %time% {v.strip()} not reachable >> "{HERE}\\mount.log"\n'
            for v in get(ENV, "CLIPSTAGE_SCAN_VOLUMES").split(",") if v.strip()))
        run("schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "5", "/TN", "ClipStage-mount",
            "/TR", f'conhost.exe --headless cmd /c "{bat}"')
    # editor kit: the drag app, shared read-only
    kit, ip = HERE / "electron", get(ENV, "CLIPSTAGE_SMB_HOST")
    run("powershell", "-NoProfile", "-Command",
        "if (-not (Get-SmbShare ClipStageKit -EA SilentlyContinue)) { New-SmbShare -Name ClipStageKit -Path $env:KIT "
        "-ReadAccess clipstage-editor | Out-Null }; icacls $env:KIT /grant 'clipstage-editor:(OI)(CI)RX' | Out-Null",
        check=False, env={**os.environ, "KIT": str(kit)})
    print(f"\nEditor PCs: open \\\\{ip}\\ClipStageKit (user clipstage-editor), copy the folder to the PC,\n"
          f"then run windows\\Install-Drag-App.bat and enter {ip} (port {port}).")


def mac_system():
    path, share = get(ENV, "CLIPSTAGE_STAGING_PATH"), get(ENV, "CLIPSTAGE_STAGING_SHARE")
    Path(path).mkdir(parents=True, exist_ok=True)
    print("  Sharing the staging folder (Mac password may be asked)")
    run("sudo", "sharing", "-a", path, "-S", share, check=False)
    if get(ENV, "CLIPSTAGE_NAS_HOST"):
        run("bash", "-c", ". ./mac/clipstage_env.sh && mount_volumes", check=False)


def restore_backup(src):
    """Put the files from a ClipStage "backups" folder where the app expects them."""
    if (src / "backups").is_dir():
        src = src / "backups"
    picked = {}
    for n in ("clipstage_search.db", "catalog.db", "archive_meta.db"):
        if (src / "index" / n).is_file():
            picked[n] = src / "index" / n
    for pattern, target in (("clipstage-*.db", "clipstage.db"), ("archive_meta-*.db", "archive_meta.db"),
                            ("archive-*.db", "backend/archive.db"), ("editors-*.json", "editors.json")):
        dated = sorted((src / "db").glob(pattern))
        if dated:
            picked[target] = dated[-1]   # newest date
    for target, source in picked.items():
        (HERE / target).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, HERE / target)
        print(f"  {source.name} -> {target}")
    if picked and "clipstage_search.db" not in picked:
        print("  No search database in this backup: run Sync Index before searching.")
    return bool(picked)


def reuse_database():
    mains = ["clipstage.db", "clipstage_search.db"]
    if any((HERE / n).exists() for n in mains):
        return   # this machine already has a database; never overwrite it silently
    print("\nDo you want to reuse the data from an older ClipStage folder?")
    print("  Copies databases, users, schedule and settings. The licence is NOT copied.")
    print("  STOP ClipStage on the old machine first. Volume paths must be the same on both.")
    src = input("  Path to the OLD ClipStage folder or its backups folder (Enter = skip): ").strip().strip('"')
    if not src:
        return
    src = Path(src)
    if not any((src / n).exists() for n in mains):
        if restore_backup(src):
            return
        print(f"  No clipstage.db or clipstage_search.db found in {src} - skipping.")
        return
    dbs = mains + ["backend/archive.db", "archive_meta.db", "catalog.db"]
    names = [n + x for n in dbs for x in ("", "-wal", "-shm")]
    names += ["editors.json", "schedule.json", "groups.json", ".env"]
    copied = []
    for n in names:
        if not (src / n).is_file() or (n == ".env" and (HERE / n).exists()):
            continue   # an .env already prepared here is kept
        (HERE / n).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src / n, HERE / n)
        copied.append(n)
    print(f"  Copied: {', '.join(copied)}")
    print("  Check .env: a CLIPSTAGE_ARCHIVE_DB or _META path outside this folder is not copied.")


def activate():
    lic = lambda code, *a: run(PY, "-c", "import sys; sys.path.insert(0,'backend'); import licensing as l; " + code,
                               *a, capture_output=True, text=True).stdout.strip()
    print("\nLicence activation")
    if not lic("print(l.PUBLIC_KEY)"):
        print("  SKIPPED: this package has no vendor public key. The supplier must run 'keygen.py init' "
              "on the package before shipping it.")
        return False
    if lic("print(int(bool(l.check()[0])))") == "1":
        print("  Already activated.")
        return True
    print("  Client ID:", lic("print(l.client_id())"))
    while True:
        key = input("  Send the Client ID to your supplier, then paste the licence key (Enter = later): ").strip()
        if not key:
            return False
        why = lic("print(l.activate(sys.argv[1]))", key)
        if not why:
            print("  Activated.")
            return True
        print("  " + why)


def service(port):
    if WIN:      # background tasks without a window
        run("powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", HERE / "windows" / "service.ps1")
        return
    serve = ["-m", "uvicorn", "--app-dir", "backend", "api:app", "--host", "0.0.0.0", "--port", port]
    for name, args in (("api", serve), ("engine", ["backend/engine.py"])):
        if WIN:
            bat = HERE / f"run-{name}.bat"
            ff = Path(shutil.which("ffmpeg")).parent
            bat.write_text(f'@echo off\nset "PATH={ff};%PATH%"\ncd /d "{HERE}"\n:loop\n"{PY}" {" ".join(args)} >> {name}.log 2>&1\n'
                           'ping -n 6 127.0.0.1 >nul\ngoto loop\n')
            run("schtasks", "/Create", "/F", "/SC", "ONLOGON", "/RL", "HIGHEST", "/TN", f"ClipStage-{name}", "/TR", f'"{bat}"')
            run("schtasks", "/End", "/TN", f"ClipStage-{name}", check=False)
            run("schtasks", "/Run", "/TN", f"ClipStage-{name}")
        else:
            import plistlib
            plist = Path.home() / f"Library/LaunchAgents/com.clipstage.{name}.plist"
            plist.parent.mkdir(exist_ok=True)
            plist.write_bytes(plistlib.dumps({
                "Label": f"com.clipstage.{name}", "ProgramArguments": [str(PY), *args], "WorkingDirectory": str(HERE),
                "RunAtLoad": True, "KeepAlive": True, "StandardOutPath": str(HERE / f"{name}.log"),
                "StandardErrorPath": str(HERE / f"{name}.log"),
                "SoftResourceLimits": {"NumberOfFiles": 10240}, "HardResourceLimits": {"NumberOfFiles": 10240},
                "EnvironmentVariables": {"PATH": os.environ["PATH"], "PYTHONUNBUFFERED": "1"}}))
            run("launchctl", "unload", plist, check=False, capture_output=True)
            run("launchctl", "load", plist)


def skip_missed_jobs():
    """Keep the saved schedule, but do not run today's already-passed jobs when the server starts."""
    path = HERE / "schedule.json"
    try:
        s = json.loads(path.read_text())
    except (OSError, ValueError):
        s = {}
    for job in ("index", "thumbs"):
        j = s[job] = {"on": True, "time": "00:00", "last": "", **s.get(job, {})}
        if j["time"] <= time.strftime("%H:%M"):
            j["last"] = time.strftime("%Y-%m-%d")
    path.write_text(json.dumps(s, indent=2))


def main():
    if WIN:   # pick up PATH changes made by winget a moment ago
        import winreg
        for hive, sub in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                          (winreg.HKEY_CURRENT_USER, "Environment")):
            try:
                with winreg.OpenKey(hive, sub) as k:
                    os.environ["PATH"] += ";" + os.path.expandvars(winreg.QueryValueEx(k, "Path")[0])
            except OSError:
                pass
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg is still missing. Close this window and run the installer again.")
    if not PY.exists():
        venv.create(HERE / ".venv", with_pip=True)
    run(PY, "-m", "pip", "install", "-q", "-r", "backend/requirements.txt")
    reuse_database()
    if ENV.exists():   # an .env copied from the old project: keep its values, drop Supabase
        ENV.write_text("".join(l for l in ENV.read_text(encoding="utf-8-sig").splitlines(True)
                               if not l.startswith("SUPABASE_")), encoding="utf-8")
    set_values(ENV, {"SEARCH_BACKEND": "sqlite"})
    settings()
    port = get(ENV, "CLIPSTAGE_API_PORT")
    windows_system(port) if WIN else mac_system()
    while not (HERE / ".admin_done").exists():
        print("\nAdmin account (password: 10+ characters, upper, lower, number)")
        if run(PY, "backend/accounts.py", "create-admin", input("  Admin email: ").strip(), check=False).returncode == 0:
            (HERE / ".admin_done").touch()
        elif input("  Failed. Enter = try again, S = skip (account already exists): ").lower() == "s":
            break
    licensed = activate()
    # No only skips the run right now; scheduled runs stay as saved.
    index_now = input("\nStart indexing now? [Y/n]: ").strip().lower() not in ("n", "no")
    skip_missed_jobs()
    print("\nStarting the server")
    service(port)
    for _ in range(60):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/license/status", timeout=2)
            break
        except OSError:
            time.sleep(1)
    else:
        log = HERE / "api.log"
        sys.exit("The server did not start.\n" + (log.read_text(errors="replace")[-2000:] if log.exists() else ""))
    if WIN:
        windows_extras(port)
    if licensed and index_now:
        with open(HERE / "indexer.log", "ab") as out:
            subprocess.Popen([str(PY), "backend/indexer.py"], cwd=HERE, stdout=out, stderr=out,
                             creationflags=subprocess.CREATE_NO_WINDOW if WIN else 0, start_new_session=not WIN)
        print("  Indexing runs in the background (indexer.log).")
    url = f"http://localhost:{port}" + ("" if licensed else "/license")
    webbrowser.open(url)
    print(f"ClipStage is running: {url}\nEditors: http://{get(ENV, 'CLIPSTAGE_SMB_HOST')}:{port}")


if __name__ == "__main__":
    main()