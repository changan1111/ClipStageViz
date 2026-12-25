@echo off
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File build-windows-app.ps1
pause
