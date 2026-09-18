# Start Cloudflare Quick Tunnel and capture the current URL.
# Kills any existing cloudflared, starts a new quick tunnel to localhost:5678,
# parses the trycloudflare.com URL from cloudflared's own --logfile, writes the
# full URL (with token) to tunnel_url.txt, then fires the notification email.
#
# NOTE: keep this script ASCII-only and avoid backtick line-continuations.
# Windows PowerShell 5.1 reads a BOM-less UTF-8 .ps1 as cp950 on zh-TW systems,
# which garbles non-ASCII bytes and can break backtick continuations.

$ErrorActionPreference = 'SilentlyContinue'

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$cfExe = "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\Cloudflare.cloudflared_Microsoft.Winget.Source_8wekyb3d8bbwe\cloudflared.exe"
$logFile = Join-Path $scriptDir 'tunnel.log'
$errFile = Join-Path $scriptDir 'tunnel.err.log'
$urlFile = Join-Path $scriptDir 'tunnel_url.txt'
$tokenFile = Join-Path $scriptDir 'auth_token.txt'

function LogErr($msg) { "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $msg" | Out-File $errFile -Append }

if (-not (Test-Path $cfExe)) { LogErr "cloudflared.exe not found at $cfExe"; exit 1 }

# Kill any existing cloudflared and wait for it to fully exit (release file handles).
Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force
for ($i = 0; $i -lt 10; $i++) {
    if (-not (Get-Process cloudflared -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 500
}
Start-Sleep -Milliseconds 500

Remove-Item $logFile, $errFile -ErrorAction SilentlyContinue

# Launch detached. Use cloudflared's own --logfile (it flushes properly) instead
# of Start-Process -RedirectStandardOutput/Error (which buffers for long-lived procs).
# Single line, no backtick continuation, so cp950 mis-decoding cannot break it.
$cfArgs = @('tunnel', '--url', 'http://localhost:5678', '--logfile', $logFile)
$proc = Start-Process -FilePath $cfExe -ArgumentList $cfArgs -WindowStyle Hidden -PassThru

if (-not $proc) { LogErr "Start-Process returned null (cloudflared failed to launch)"; exit 1 }

# Wait for cloudflared to write the URL into its logfile (up to 45s; cold start varies).
$url = $null
for ($i = 0; $i -lt 45; $i++) {
    Start-Sleep -Seconds 1
    if (Test-Path $logFile) {
        $m = [regex]::Match((Get-Content $logFile -Raw), 'https://[a-z0-9-]+\.trycloudflare\.com')
        if ($m.Success) { $url = $m.Value; break }
    }
}

if (-not $url) { LogErr "tunnel URL not captured in 45s (cloudflared PID $($proc.Id))"; exit 1 }

# Build full URL (with token) and persist it.
$token = ''
if (Test-Path $tokenFile) { $token = (Get-Content $tokenFile -Raw).Trim() }
$fullUrl = if ($token) { "$url/?token=$token" } else { $url }
$fullUrl | Out-File $urlFile -Encoding utf8 -NoNewline

Write-Host $fullUrl

# Fire the notification email with the fresh URL (if configured).
$configFile = Join-Path $scriptDir 'email_config.json'
$sendScript = Join-Path $scriptDir 'send_tunnel_url.py'
if ((Test-Path $configFile) -and (Test-Path $sendScript)) {
    $py = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
    if (-not $py) { $py = (Get-Command python.exe -ErrorAction SilentlyContinue).Source }
    if ($py) {
        Start-Process -FilePath $py -ArgumentList @($sendScript) -WorkingDirectory $scriptDir -WindowStyle Hidden
        Write-Host "Triggered startup email via $py"
    }
}
