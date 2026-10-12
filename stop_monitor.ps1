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

# 保險清理:port 5678 可能被殭屍 process 佔住(Fast Startup 混合關機後常見),
# 任何還在 LISTEN 5678 的 PID 一律強殺,下次 battery_monitor 啟動才 bind 得到。
$holders = Get-NetTCPConnection -LocalPort 5678 -State Listen -ErrorAction SilentlyContinue
if ($holders) {
    foreach ($conn in $holders) {
        $pid = $conn.OwningProcess
        try {
            $pname = (Get-Process -Id $pid -ErrorAction Stop).ProcessName
            Write-Host ("Port 5678 still held by {0} (PID {1}), killing" -f $pname, $pid)
        } catch { Write-Host ("Port 5678 held by orphan PID {0}, killing" -f $pid) }
        Stop-Process -Id $pid -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 2
}

Write-Host 'Stopped.'
