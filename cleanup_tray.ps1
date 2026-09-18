# cleanup_tray.ps1 - one-shot cleanup of unused background apps.
# Per user choices on 2026-06-11:
#   KILL:    Dell 全家桶, Phone Link, Widgets, DiagTrack, McAfee WebAdvisor,
#            Logitech Download Assistant
#   DEMOTE:  PulseSecure (留軟體,改成手動啟動)
#   KEEP:    AnyDesk, PicPick (使用者要繼續用)
#
# Must run as Administrator. ASCII-only file to dodge cp950 issues.

#Requires -RunAsAdministrator

$ErrorActionPreference = 'Continue'
$report = @()
function Log($status, $name, $detail) {
    $script:report += [PSCustomObject]@{ Status=$status; Item=$name; Detail=$detail }
    Write-Host ("  [{0}] {1,-40} {2}" -f $status, $name, $detail)
}

Write-Host ""
Write-Host "=== Disable services (StartupType=Disabled + Stop) ==="
$svcKill = @(
    'SupportAssistAgent',
    'Dell SupportAssist Remediation',
    'DellClientManagementService',
    'DiagTrack',
    'McAfee WebAdvisor'
)
foreach ($s in $svcKill) {
    $svc = Get-Service -Name $s -ErrorAction SilentlyContinue
    if (-not $svc) { Log 'skip'   $s 'service not found'; continue }
    try {
        if ($svc.Status -ne 'Stopped') { Stop-Service -Name $s -Force -ErrorAction Stop }
        Set-Service -Name $s -StartupType Disabled -ErrorAction Stop
        Log 'OK'   $s 'stopped + disabled'
    } catch { Log 'FAIL' $s $_.Exception.Message }
}

Write-Host ""
Write-Host "=== Remove HKLM Run autostart entries ==="
$hklmRun = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Run'
$runKill = @('Logitech Download Assistant', 'PulseSecure')
foreach ($k in $runKill) {
    $v = (Get-ItemProperty $hklmRun -Name $k -ErrorAction SilentlyContinue).$k
    if (-not $v) { Log 'skip' $k 'not in HKLM Run'; continue }
    try {
        Remove-ItemProperty $hklmRun -Name $k -ErrorAction Stop
        Log 'OK' $k "removed (was: $v)"
    } catch { Log 'FAIL' $k $_.Exception.Message }
}

Write-Host ""
Write-Host "=== Demote PulseSecure service to manual (so 偶爾要用 still works) ==="
$pulseSvc = Get-Service | Where-Object { $_.Name -like '*Pulse*' -or $_.DisplayName -like '*Pulse*' }
foreach ($svc in $pulseSvc) {
    try {
        if ($svc.Status -ne 'Stopped') { Stop-Service -Name $svc.Name -Force -ErrorAction SilentlyContinue }
        Set-Service -Name $svc.Name -StartupType Manual -ErrorAction Stop
        Log 'OK' $svc.Name 'demoted to Manual'
    } catch { Log 'FAIL' $svc.Name $_.Exception.Message }
}

Write-Host ""
Write-Host "=== Kill running processes ==="
$procKill = @(
    'DellOptimizer.Systray', 'Dell.TechHub.Instrumentation.UserProcess',
    'Dell.TechHub.Instrumentation.SubAgent', 'Dell.TechHub.Analytics.SubAgent',
    'Dell.TechHub.DataManager.SubAgent', 'Dell.CoreServices.Client',
    'SupportAssistAgent',
    'PhoneExperienceHost', 'CrossDeviceService',
    'Widgets', 'WidgetService',
    'UIHost'  # McAfee WebAdvisor UIHost
)
foreach ($p in $procKill) {
    $proc = Get-Process -Name $p -ErrorAction SilentlyContinue
    if (-not $proc) { Log 'skip' $p 'not running'; continue }
    try {
        $proc | Stop-Process -Force -ErrorAction Stop
        Log 'OK' $p ("killed " + $proc.Count + " PID(s)")
    } catch { Log 'FAIL' $p $_.Exception.Message }
}

Write-Host ""
Write-Host "=== Disable Widgets (Win11 taskbar widget) ==="
# Hide widgets icon from taskbar
try {
    Set-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced' -Name 'TaskbarDa' -Value 0 -ErrorAction Stop
    Log 'OK' 'Widgets icon' 'hidden from taskbar'
} catch { Log 'FAIL' 'Widgets icon' $_.Exception.Message }
# Disable scheduled task that may relaunch Widgets-related services
$widTasks = Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object {
    $_.TaskName -like '*WebExperience*' -or $_.TaskName -like '*Widgets*'
}
foreach ($t in $widTasks) {
    try {
        Disable-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -ErrorAction Stop | Out-Null
        Log 'OK' "task $($t.TaskName)" 'disabled'
    } catch { Log 'FAIL' "task $($t.TaskName)" $_.Exception.Message }
}

Write-Host ""
Write-Host "=== Uninstall Phone Link AppX (current user) ==="
$yourphone = Get-AppxPackage -Name 'Microsoft.YourPhone' -ErrorAction SilentlyContinue
if ($yourphone) {
    try {
        Remove-AppxPackage -Package $yourphone.PackageFullName -ErrorAction Stop
        Log 'OK' 'Microsoft.YourPhone' 'uninstalled'
    } catch { Log 'FAIL' 'Microsoft.YourPhone' $_.Exception.Message }
} else {
    Log 'skip' 'Microsoft.YourPhone' 'not installed for this user'
}

Write-Host ""
Write-Host "=== Done. Summary ==="
$report | Group-Object Status | ForEach-Object {
    Write-Host ("  {0,-6}: {1}" -f $_.Name, $_.Count)
}
Write-Host ""
Write-Host "RAM saved estimate: ~1 GB+"
Write-Host "Reboot is NOT required, but recommended to fully clear processes."
