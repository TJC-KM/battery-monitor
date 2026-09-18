$lhmDir = 'C:\Users\c3012\AppData\Local\Microsoft\WinGet\Packages\LibreHardwareMonitor.LibreHardwareMonitor_Microsoft.Winget.Source_8wekyb3d8bbwe'
$lhmExe = Join-Path $lhmDir 'LibreHardwareMonitor.exe'

# 1. 殺掉現有 LHM
Stop-Process -Name LibreHardwareMonitor -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2

# 2. 寫 config：啟用 web server on port 8085
$cfg = @'
<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <appSettings>
    <add key="runWebServerMenuItem" value="true"/>
    <add key="listenerPort" value="8085"/>
    <add key="minTrayMenuItem" value="true"/>
  </appSettings>
</configuration>
'@
$cfg | Out-File (Join-Path $lhmDir 'LibreHardwareMonitor.config') -Encoding utf8

# 3. 註冊 Scheduled Task：開機 + 登入時用 admin 自動啟動 LHM
$action = New-ScheduledTaskAction -Execute $lhmExe
$trigger = New-ScheduledTaskTrigger -AtLogOn
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName 'LibreHardwareMonitor' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Write-Host '排程已註冊（登入時自動以 admin 啟動 LHM）'

# 4. 立刻啟動 LHM
Start-Process $lhmExe -WindowStyle Minimized
Write-Host 'LHM 已啟動'
Start-Sleep -Seconds 5

# 5. 測 web server
try {
    $r = Invoke-WebRequest 'http://localhost:8085/data.json' -TimeoutSec 5 -UseBasicParsing
    Write-Host ('✅ Web server OK，HTTP {0}，{1} bytes' -f $r.StatusCode, $r.RawContentLength)
} catch {
    Write-Host ('❌ Web server 尚未起來：{0}' -f $_.Exception.Message)
}
Read-Host 'Press Enter to close'
