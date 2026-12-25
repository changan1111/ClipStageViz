# One-shot: build "ClipStage Drag" for Windows without Node.js or npm.
param([string]$Server, [int]$Port = 8000)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$V = '33.4.11'
if (-not $Server) { $Server = Read-Host 'ClipStage server IP' }
if ($Server -notmatch '^[A-Za-z0-9.-]+$') { throw 'Enter only the IP or name, without http://' }
$src = Split-Path $PSScriptRoot -Parent
$name = "electron-v$V-win32-x64.zip"
$zip = Join-Path $PSScriptRoot $name          # a copy placed here is used (offline install)
if (-not (Test-Path $zip)) {
    $zip = Join-Path $env:TEMP $name
    Write-Host 'Downloading Electron...'
    [Net.ServicePointManager]::SecurityProtocol = 'Tls12'
    Invoke-WebRequest -UseBasicParsing "https://github.com/electron/electron/releases/download/v$V/$name" -OutFile $zip
}
$dest = Join-Path $env:LOCALAPPDATA 'ClipStageDrag'
Get-Process 'ClipStage Drag' -ErrorAction SilentlyContinue | Stop-Process -Force
if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
Expand-Archive $zip $dest
Rename-Item (Join-Path $dest 'electron.exe') 'ClipStage Drag.exe'
$app = Join-Path $dest 'resources\app'
New-Item $app -ItemType Directory | Out-Null
foreach ($f in 'main.js', 'preload.js', 'pathmap.js', 'package.json') { Copy-Item (Join-Path $src $f) $app }
"{ ""serverUrl"": ""http://${Server}:$Port"", ""shareName"": ""staging"" }" |
    Set-Content (Join-Path $app 'config.json') -Encoding Ascii
$exe = Join-Path $dest 'ClipStage Drag.exe'
$link = (New-Object -ComObject WScript.Shell).CreateShortcut(
    (Join-Path ([Environment]::GetFolderPath('Desktop')) 'ClipStage Drag.lnk'))
$link.TargetPath = $exe
$link.Save()
$out = Join-Path $PSScriptRoot 'ClipStage-Drag-win.zip'
Compress-Archive -Path "$dest\*" -DestinationPath $out -Force
Start-Process $exe
Write-Host "Installed. Shortcut is on the Desktop. Copy for other PCs: $out"
