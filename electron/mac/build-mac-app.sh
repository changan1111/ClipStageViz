#!/bin/bash
# One-shot: build "ClipStage Drag.app" without Node.js or npm.   bash build-mac-app.sh SERVER-IP [PORT]
set -euo pipefail
cd "$(dirname "$0")"
SRC="$(cd .. && pwd)"
HOST="${1:-}"; PORT="${2:-8000}"; V=33.4.11
[ -n "$HOST" ] || read -r -p "ClipStage server IP: " HOST
[[ "$HOST" =~ ^[A-Za-z0-9.-]+$ ]] || { echo "Enter only the IP or name, without http://"; exit 1; }
[[ "$PORT" =~ ^[0-9]+$ ]] || { echo "Port must be a number"; exit 1; }
ARCH=arm64; [ "$(uname -m)" = "x86_64" ] && ARCH=x64
NAME="electron-v$V-darwin-$ARCH.zip"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
ZIP="$PWD/$NAME"                      # a copy placed beside this script is used (offline install)
if [ ! -f "$ZIP" ]; then
    ZIP="$WORK/$NAME"
    echo "Downloading Electron..."
    curl -L --fail -o "$ZIP" "https://github.com/electron/electron/releases/download/v$V/$NAME"
fi
ditto -x -k "$ZIP" "$WORK/x"
APP="$WORK/ClipStage Drag.app"
mv "$WORK/x/Electron.app" "$APP"
mkdir -p "$APP/Contents/Resources/app"
cp "$SRC/main.js" "$SRC/preload.js" "$SRC/pathmap.js" "$SRC/package.json" "$APP/Contents/Resources/app/"
cat > "$APP/Contents/Resources/app/config.json" <<JSON
{ "serverUrl": "http://$HOST:$PORT", "stagingMount": "/Volumes/staging", "shareName": "staging" }
JSON
P="$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleName ClipStage Drag" -c "Set :CFBundleIdentifier local.clipstage.drag" "$P"
/usr/libexec/PlistBuddy -c "Set :CFBundleDisplayName ClipStage Drag" "$P" 2>/dev/null || true
xattr -cr "$APP"
codesign --force --deep --sign - "$APP"
DEST=/Applications; [ -w "$DEST" ] || { DEST="$HOME/Applications"; mkdir -p "$DEST"; }
rm -rf "$DEST/ClipStage Drag.app"
ditto "$APP" "$DEST/ClipStage Drag.app"
ditto -c -k --keepParent "$APP" "$PWD/ClipStage-Drag-$ARCH.zip"
open "$DEST/ClipStage Drag.app"
echo
echo "Installed in $DEST. For other $ARCH Macs, copy ClipStage-Drag-$ARCH.zip, unzip, move to Applications, then run:"
echo "  xattr -cr \"/Applications/ClipStage Drag.app\""
echo "Connect the staging share once on each Mac:  open smb://$HOST/staging"
