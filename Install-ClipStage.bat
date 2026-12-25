@echo off
net session >nul 2>&1 || (powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs" & exit /b)
cd /d "%~dp0"
where ffmpeg >nul 2>&1 || winget install -e --id Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
set "PY=python"
python -c "import sys; sys.exit(sys.version_info < (3,9))" >nul 2>&1 && goto run
winget install -e --id Python.Python.3.12 --scope machine --accept-source-agreements --accept-package-agreements
set "PY=%ProgramFiles%\Python312\python.exe"
:run
"%PY%" tools\setup_clipstage.py
pause
