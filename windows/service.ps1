# Runs ClipStage in the background with no window. Safe to run again.   -Stop stops it.
param([switch]$Stop)
$ErrorActionPreference = 'Stop'
$here = Split-Path $PSScriptRoot -Parent
$py = Join-Path $here '.venv\Scripts\python.exe'
$names = 'api', 'engine'

foreach ($n in $names) { Stop-ScheduledTask -TaskName "ClipStage-$n" -ErrorAction SilentlyContinue }
# end anything still running from this folder (including a copy started by hand)
Get-CimInstance Win32_Process |
    Where-Object { $_.ProcessId -ne $PID -and $_.Name -match '^(python|pythonw|cmd|conhost)\.exe$' -and
                   $_.CommandLine -and ($_.CommandLine.Contains("$here\run-") -or $_.CommandLine.Contains("$here\.venv")) } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
if ($Stop) { Write-Host 'ClipStage stopped. It starts again at next sign-in.'; return }
if (-not (Test-Path $py)) { throw 'Run Install-ClipStage.bat first.' }

$port = '8000'
$line = Select-String -Path (Join-Path $here '.env') -Pattern '^CLIPSTAGE_API_PORT=(\d+)' -ErrorAction SilentlyContinue
if ($line) { $port = $line.Matches[0].Groups[1].Value }
$ffmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
$ffdir = if ($ffmpeg) { Split-Path $ffmpeg.Source } else { '' }
$run = @{ api = "-m uvicorn --app-dir backend api:app --host 0.0.0.0 --port $port"; engine = 'backend\engine.py' }

foreach ($n in $names) {
    $bat = Join-Path $here "run-$n.bat"
    @('@echo off', "set `"PATH=$ffdir;%PATH%`"", 'set PYTHONUTF8=1', "cd /d `"$here`"", ':loop',
      "`"$py`" $($run[$n]) >> $n.log 2>&1", 'ping -n 6 127.0.0.1 >nul', 'goto loop') |
        Set-Content $bat -Encoding Default
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $action = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "--headless cmd /c `"$bat`""
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $who = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
    # no 3-day time limit, keeps running on battery, never a second copy
    $set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName "ClipStage-$n" -Action $action -Trigger $trigger -Principal $who `
        -Settings $set -Force | Out-Null
    Start-ScheduledTask -TaskName "ClipStage-$n"
}
Write-Host "ClipStage is running in the background: http://localhost:$port"
Write-Host 'You can close this window.'
