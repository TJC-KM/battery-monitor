"""
send_tunnel_url.py — 每天寄當前 Cloudflare Tunnel URL 到指定信箱

讀 tunnel_url.txt + ping URL 確認通不通 + Gmail SMTP 寄出。
透過 Windows Task Scheduler 觸發。

Config 檔 email_config.json（同目錄）:
{
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "smtp_user": "you@gmail.com",
    "smtp_password": "xxxx xxxx xxxx xxxx",
    "from_address": "you@gmail.com",
    "to_address": "you@gmail.com"
}
"""
import json
import smtplib
import socket
import ssl
import sys
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

# 確保 stdout 能處理 Unicode（避免 zh-TW Windows cp950 crash）
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

SCRIPT_DIR = Path(__file__).parent
CONFIG_FILE = SCRIPT_DIR / "email_config.json"
URL_FILE = SCRIPT_DIR / "tunnel_url.txt"
LOG_FILE = SCRIPT_DIR / "send_tunnel_url.log"


def log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}\n"
    try:
        print(line, end="")
    except UnicodeEncodeError:
        # 退一步：把 console 不能處理的字元換成 ?
        enc = sys.stdout.encoding or "ascii"
        print(line.encode(enc, errors="replace").decode(enc), end="")
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def check_tunnel(url: str, timeout: float = 15.0, attempts: int = 6) -> tuple[bool, str]:
    """嘗試 GET URL，回 (reachable, 描述)。

    全新的 trycloudflare 子網域 DNS 可能要 30-60 秒才傳播，所以失敗後等 8 秒再重試，
    最多 attempts 次（覆蓋約 40 秒），避免「剛開 tunnel 就 ping → getaddrinfo failed」的假陰性。
    """
    import time as _time
    last_err = "unknown"
    for attempt in range(attempts):
        try:
            req = Request(url, headers={"User-Agent": "BatteryMonitor-HealthCheck/1.0"})
            with urlopen(req, timeout=timeout) as r:
                if 200 <= r.status < 400:
                    return True, f"HTTP {r.status}"
                return False, f"HTTP {r.status}"
        except URLError as e:
            last_err = f"URLError: {e.reason}"
        except socket.timeout:
            last_err = "timeout"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        if attempt < attempts - 1:
            _time.sleep(8)  # 等 DNS 傳播 / tunnel 暖機
    return False, last_err


def main() -> int:
    if not CONFIG_FILE.exists():
        log(f"FATAL: config not found — {CONFIG_FILE}")
        return 1
    if not URL_FILE.exists():
        log(f"FATAL: tunnel URL file not found — {URL_FILE}")
        return 1

    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        log(f"FATAL: invalid JSON in {CONFIG_FILE}: {e}")
        return 1

    required = ["smtp_host", "smtp_port", "smtp_user", "smtp_password",
                "from_address", "to_address"]
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        log(f"FATAL: missing config keys: {', '.join(missing)}")
        return 1

    url = URL_FILE.read_text(encoding="utf-8").strip().lstrip("﻿")
    if not url:
        log("FATAL: tunnel_url.txt is empty")
        return 1

    reachable, detail = check_tunnel(url)
    status_str = "✅ 可連線" if reachable else f"❌ 連不上 ({detail})"

    file_mtime = datetime.fromtimestamp(URL_FILE.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    body = f"""今日 Battery Monitor 連線資訊
============================

🔗 URL:
{url}

📋 狀態:
  測試結果：{status_str}
  URL 產生時間：{file_mtime}
  寄信時間：{now_str}

直接點上面連結就會打開 dashboard（含 token，不用再貼）。

—
（這封信由 send_tunnel_url.py 自動發送）
"""

    msg = EmailMessage()
    msg["Subject"] = f"[Battery] Tunnel URL — {now_str}"
    msg["From"] = cfg["from_address"]
    msg["To"] = cfg["to_address"]
    msg.set_content(body)

    try:
        ctx = ssl.create_default_context()
        with smtplib.SMTP(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=15) as s:
            s.starttls(context=ctx)
            s.login(cfg["smtp_user"], cfg["smtp_password"])
            s.send_message(msg)
    except smtplib.SMTPAuthenticationError as e:
        log(f"FATAL: SMTP auth failed — 確認 App Password 正確: {e}")
        return 1
    except Exception as e:
        log(f"FATAL: send failed — {type(e).__name__}: {e}")
        return 1

    log(f"sent to {cfg['to_address']} (tunnel {status_str})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
