$procs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*battery_monitor*' }

if ($procs) {
    foreach ($p in $procs) {
        Write-Host ("Stopping battery_monitor PID {0}" -f $p.ProcessId)
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Host 'No battery_monitor process running.'
}

# 同時把 cloudflared tunnel 關掉（如果有跑）
$cf = Get-Process cloudflared -ErrorAction SilentlyContinue
if ($cf) {
    foreach ($p in $cf) {
        Write-Host ("Stopping cloudflared PID {0}" -f $p.Id)
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Host 'No cloudflared process running.'
}

Write-Host 'Stopped.'
