# ClipStage 1.0.16
Single click: run the installer. It asks for NAS, volumes, editors, admin and licence key, then starts the server.
- Mac: right-click "Install ClipStage.command" > Open
- Windows: double-click Install-ClipStage.bat
Keep your notes: before installing, copy your current clipstage.db and editors.json into this folder.
To reuse old settings, copy the old .env and editors.json here first. To change settings, run the installer again.
Address: http://HOST:8000 (users and schedule: /manage)

Drag app (no Node.js needed), in the electron folder. It asks for the server IP.
- Mac:     electron/mac/Install Drag App.command      (or: bash electron/mac/build-mac-app.sh)
- Windows: electron\windows\Install-Drag-App.bat

Folders: backend, frontend, electron, mac, windows, tools, docs. Data (databases, license.key) stays in this folder.
Activation: open http://HOST:8000/license and send the Client ID to your supplier.
