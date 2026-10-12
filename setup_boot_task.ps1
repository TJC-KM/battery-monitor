# setup_boot_task.ps1 - 建立/更新 BatteryMonitor 自啟 Scheduled Task
#
# 比 Startup 資料夾捷徑好的地方：
#   1. 兩個觸發器(登入、session 解鎖)— 冷開機/Fast Startup/休眠喚醒都會被觸發
#   2. 失敗自動重試(5 分鐘後重試 3 次)
#   3. 不受「使用者快速切換」干擾
#
# 註:沒加 BootTrigger 因為那需要 admin,而且 pythonw 本來就要有 user session
# 才能跑(讀 user APPDATA),等 Logon 比開機更合理。
#
# 用法:在 BatteryMonitor 目錄下開 PowerShell(不用 admin),執行 .\setup_boot_task.ps1

$ErrorActionPreference = 'Stop'
$TaskName = 'BatteryMonitor_AutoStart'
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$VbsPath = Join-Path $ScriptDir 'start_monitor.vbs'

if (-not (Test-Path $VbsPath)) {
    Write-Error "start_monitor.vbs 找不到: $VbsPath"
    exit 1
}

# 砍掉舊的(如果有)
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host "移除舊的 Scheduled Task: $TaskName"
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

# 用 XML 一次定義三個觸發器(SessionStateChangeTrigger PowerShell cmdlet 沒直接支援)
$user = "$env:USERDOMAIN\$env:USERNAME"
$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>BatteryMonitor auto-start on boot / logon / session unlock, with retry on failure.</Description>
    <URI>\$TaskName</URI>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>$user</UserId>
    </LogonTrigger>
    <SessionStateChangeTrigger>
      <Enabled>true</Enabled>
      <StateChange>SessionUnlock</StateChange>
      <UserId>$user</UserId>
    </SessionStateChangeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$user</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT5M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>wscript.exe</Command>
      <Arguments>"$VbsPath"</Arguments>
      <WorkingDirectory>$ScriptDir</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@

Write-Host "註冊 Scheduled Task: $TaskName"
Register-ScheduledTask -TaskName $TaskName -Xml $xml -Force | Out-Null

# 驗證
$t = Get-ScheduledTask -TaskName $TaskName
Write-Host ""
Write-Host "✅ 成功建立"
Write-Host "   TaskName:   $($t.TaskName)"
Write-Host "   State:      $($t.State)"
Write-Host "   觸發器:"
foreach ($trig in $t.Triggers) {
    $kind = $trig.CimClass.CimClassName -replace 'MSFT_Task',''
    Write-Host "     - $kind"
}
Write-Host "   執行指令:   wscript.exe `"$VbsPath`""
Write-Host ""
Write-Host "測試建議:雙擊 start_monitor.vbs 像平常一樣用。"
Write-Host "         下次開機後 battery_monitor 會自動起來,不用你動手。"
Write-Host ""
Write-Host "如要移除:   Unregister-ScheduledTask -TaskName $TaskName -Confirm:`$false"
