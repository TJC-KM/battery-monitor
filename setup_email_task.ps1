# 在 Windows Task Scheduler 註冊「每天 18:00 寄 Tunnel URL」工作。
# 註冊後即使你沒登入也會跑（StartWhenAvailable: 錯過時間會盡快補跑）。

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$pyScript  = Join-Path $scriptDir 'send_tunnel_url.py'
$taskName  = 'BatteryMonitor_DailyTunnelEmail'

# 找 pythonw.exe（無視窗執行，避免每天 18:00 跳黑窗）
$pyExe = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pyExe) {
    $pyExe = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
}
if (-not $pyExe) {
    Write-Host '❌ 找不到 pythonw.exe / python.exe — 確認 Python 在 PATH'
    exit 1
}

Write-Host "Python: $pyExe"
Write-Host "Script: $pyScript"
Write-Host "Time:   每天 18:00"
Write-Host ''

$action   = New-ScheduledTaskAction -Execute $pyExe -Argument ('"{0}"' -f $pyScript) -WorkingDirectory $scriptDir
$trigger  = New-ScheduledTaskTrigger -Daily -At '6:00 PM'
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 3)

Register-ScheduledTask -TaskName $taskName `
    -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null

Write-Host "✅ Scheduled task '$taskName' registered."
Write-Host ''
Write-Host '檢視：開始 → 工作排程器 → 工作排程器程式庫 → 找 BatteryMonitor_DailyTunnelEmail'
Write-Host '立即測試：'
Write-Host "  Start-ScheduledTask -TaskName '$taskName'"
Write-Host '或直接跑：'
Write-Host "  pythonw `"$pyScript`""
