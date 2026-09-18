# start_all.ps1 - login-time startup orchestration for Battery Monitor.
# Called by start_monitor.vbs at logon. Does the full sequence robustly:
#   1. stop any existing monitor + cloudflared
#   2. start battery_monitor.py with the REAL pythonw (not the 0-byte Store
#      alias on PATH, which WScript.Run cannot CreateProcess)
#   3. start the Cloudflare tunnel (start_tunnel.ps1), which also emails the URL
#
# NOTE: keep ASCII-only, no backtick line-continuations. Windows PowerShell 5.1
# reads a BOM-less UTF-8 .ps1 as cp950 on zh-TW systems and would garble non-ASCII.

$ErrorActionPreference = 'SilentlyContinue'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$logFile = Join-Path $scriptDir 'start_all.log'

function LogLine($m) { "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $m" | Out-File $logFile -Append }

function Find-Pythonw {
    # Prefer a real interpreter (>50KB); the Microsoft Store alias is a 0-byte reparse point.
    foreach ($c in @((Get-Command pythonw.exe -All -ErrorAction SilentlyContinue).Source)) {
        if ($c -and (Test-Path $c) -and ((Get-Item $c).Length -gt 50000)) { return $c }
    }
    $known = "$env:LOCALAPPDATA\Python\pythoncore-3.14-64\pythonw.exe"
    if (Test-Path $known) { return $known }
    return 'pythonw.exe'  # last resort; Start-Process can launch the Store alias
}

LogLine "=== start_all begin ==="

# 1. Stop existing monitor + cloudflared.
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $scriptDir 'stop_monitor.ps1') | Out-Null
Start-Sleep -Seconds 3   # let port 5678 release (single-instance lock uses exclusive bind)

# 1.5. Ensure LibreHardwareMonitor is up (battery_monitor pulls CPU temps and
#      package/platform W from it on port 8085). Trigger via the existing
#      scheduled task so it runs elevated without a UAC prompt. If it is already
#      alive, leave it alone -- restarting clears its sensor cache for no reason.
$lhm = Get-Process LibreHardwareMonitor -ErrorAction SilentlyContinue
if (-not $lhm) {
    LogLine "LHM not running, kicking scheduled task"
    Start-ScheduledTask -TaskName 'LibreHardwareMonitor' -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 4
    $lhm = Get-Process LibreHardwareMonitor -ErrorAction SilentlyContinue
    if ($lhm) { LogLine "LHM started, PID $($lhm.Id)" }
    else { LogLine "LHM scheduled task did not bring up the process" }
} else {
    LogLine "LHM already running, PID $($lhm.Id)"
}

# 2. Start battery_monitor with the real pythonw.
$py = Find-Pythonw
LogLine "using pythonw: $py"
$monArgs = @((Join-Path $scriptDir 'battery_monitor.py'))
$proc = Start-Process -FilePath $py -ArgumentList $monArgs -WorkingDirectory $scriptDir -WindowStyle Hidden -PassThru
LogLine "battery_monitor PID: $($proc.Id)"
Start-Sleep -Seconds 4

# 3. Start tunnel (captures URL + sends email).
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $scriptDir 'start_tunnel.ps1') | Out-Null
LogLine "=== start_all done ==="
