"""
電池 & 系統監測工具 Battery Monitor
====================================
功能：
1. 定時記錄電池、瓦數、網路流量、CPU/MEM/磁碟到 CSV
2. 啟動本機 Web Server 提供即時圖表儀表板（支援區網其他電腦存取）
3. Token 驗證（auth_token.txt），未帶 token 一律 401

用法：
  python battery_monitor.py                     # 預設每 60 秒記錄，port 5678
  python battery_monitor.py --interval 30       # 每 30 秒記錄一次
  python battery_monitor.py --port 8888         # 指定 port

啟動後會印出兩個 URL：
  本機：http://localhost:5678/?token=XXX
  區網：http://192.168.x.x:5678/?token=XXX

需要安裝：pip install psutil
"""

import argparse
import csv
import ctypes
import gzip
import io
import json
import logging
import os
import secrets
import shutil
import smtplib
import socket
import ssl
import subprocess
import sys
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from http.server import HTTPServer, BaseHTTPRequestHandler
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import psutil

# Avoid console flash when our subprocess is launched under pythonw
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# ============================================================
# 路徑 / 常數
# ============================================================
SCRIPT_DIR = Path(__file__).parent
CSV_FILE = SCRIPT_DIR / "battery_log.csv"
APP_CSV_FILE = SCRIPT_DIR / "app_log.csv"
# 採樣資料不進版控,每天備份一份到 Google Drive(覆蓋成最新,舊版本靠 Google Drive 的版本紀錄)
DATA_BACKUP_DIR = Path(r"G:\我的雲端硬碟\06. 生活\BatteryMonitor備份")
DASHBOARD_FILE = SCRIPT_DIR / "dashboard.html"
TOKEN_FILE = SCRIPT_DIR / "auth_token.txt"
LOG_FILE = SCRIPT_DIR / "battery_monitor.log"

CSV_HEADERS = [
    "timestamp", "percent", "status", "plugged_in", "seconds_left", "power_watts",
    "kb_count", "mouse_count", "mouse_click", "mouse_move",
    "net_sent_mb", "net_recv_mb",
    "cpu_percent", "mem_percent", "disk_percent",
    "cpu_freq_mhz", "disk_read_mb", "disk_write_mb", "work_intensity",
    "hotspot_active", "hotspot_clients",
    # LibreHardwareMonitor — CPU/SSD/GPU 細部
    "cpu_package_temp_c", "cpu_package_w", "cpu_platform_w",
    "cpu_max_clock_mhz", "ssd_temp_c", "gpu_load_pct",
    # SSD 健康相關 — 都來自 LHM NVMe Health Log
    "ssd_life_pct", "ssd_used_space_pct", "ssd_data_written_gb",
    "ssd_power_on_hours",
    # 電池健康度 = 目前可充飽容量 / 出廠設計容量
    "battery_health_pct",
    # Claude.exe 全部 process CPU 加總,正規化到 % of 全部 CPU 容量
    "claude_cpu_pct",
    "interval_seconds",
]

DEFAULT_PORT = 5678
DOWNSAMPLE_TARGET = 4000
RAW_RECENT_KEEP = 1500  # 最近 ~25 小時(60s 取樣)永遠保留原始解析度，不抽稀
# App-level snapshot 每 N 個採樣寫一次(60s × 30 = 30 分鐘)
APP_SNAPSHOT_EVERY_N_SAMPLES = 30
APP_TOP_N = 20
APP_CSV_HEADERS = [
    "timestamp", "process_name", "instance_count",
    "cpu_pct", "ram_mb", "est_watts_avg", "conn_count",
]
# 工作強度公式門檻（依照功率 plateau 校準）
DISK_IO_FULL_INTENSITY_MB_PER_SEC = 50.0   # SSD 50 MB/s 合計 ≈ 功率峰值
NET_IO_FULL_INTENSITY_MB_PER_SEC = 10.0    # WiFi 6 10 MB/s 合計 ≈ 無線電飽和
LHM_URL = "http://localhost:8085/data.json"
LHM_TIMEOUT = 2.0
# Claude Code 每則回覆的 token 用量寫在 ~/.claude/projects/**/*.jsonl(一個檔一個 session)。
# 只在 /api/claude-usage 被打時讀,不在採樣 loop 裡碰;每個檔記住讀到哪,之後只讀新增的部分。
CLAUDE_PROJECTS_ROOT = Path.home() / ".claude" / "projects"
CLAUDE_DESKTOP_DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Claude-Data"
CLAUDE_USAGE_CACHE_TTL_SEC = 60.0
# LHM self-healing 參數 — 連續 3 筆讀不到就 kick 排程任務重啟,5 分鐘 cooldown 防止連鎖重啟
LHM_FAIL_THRESHOLD = 3
LHM_REVIVE_COOLDOWN_SEC = 300
LHM_TASK_NAME = "LibreHardwareMonitor"

# 低電量 email 警報:每個 threshold 只發一次,直到充電或回升到 25% 才 reset
# 最後閾值選 8%(不是 5%):Windows 電源設定 7% 會自動休眠,
# 系統 OFF 後 pythonw 也會停,5% email 永遠不會發,所以最後警告改在 8%
LOW_BATT_THRESHOLDS = [20, 15, 10, 8]
LOW_BATT_RESET_HYSTERESIS_PCT = 5  # 需要回到最高閾值 + 5% (即 25%) 才 reset
# 高電量 email 提醒:充到 90% 提醒拔電(電池保養),掉到 85% 或拔電才 reset
HIGH_BATT_THRESHOLD = 90
HIGH_BATT_RESET_HYSTERESIS_PCT = 5  # 需要掉到 90 - 5 = 85% 才 reset
EMAIL_CONFIG_FILE = SCRIPT_DIR / "email_config.json"
TUNNEL_URL_FILE = SCRIPT_DIR / "tunnel_url.txt"

# ============================================================
# Logging（rotating file + stderr）
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("battery")

# ============================================================
# Auth token（首次執行自動產生）
# ============================================================
def _load_or_create_token() -> str:
    if TOKEN_FILE.exists():
        existing = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(16)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    return token

AUTH_TOKEN = _load_or_create_token()

# ============================================================
# 網路流量（與上次差值）
# ============================================================
_last_net = psutil.net_io_counters()

def get_and_reset_net_usage():
    global _last_net
    current = psutil.net_io_counters()
    sent_mb = max(0.0, round((current.bytes_sent - _last_net.bytes_sent) / 1024 / 1024, 2))
    recv_mb = max(0.0, round((current.bytes_recv - _last_net.bytes_recv) / 1024 / 1024, 2))
    _last_net = current
    return sent_mb, recv_mb

# ============================================================
# 磁碟 I/O（與上次差值，MB）
# ============================================================
_last_disk = psutil.disk_io_counters()

def get_and_reset_disk_io():
    global _last_disk
    current = psutil.disk_io_counters()
    if current is None or _last_disk is None:
        _last_disk = current
        return 0.0, 0.0
    read_mb = max(0.0, round((current.read_bytes - _last_disk.read_bytes) / 1024 / 1024, 2))
    write_mb = max(0.0, round((current.write_bytes - _last_disk.write_bytes) / 1024 / 1024, 2))
    _last_disk = current
    return read_mb, write_mb

# ============================================================
# 電池瓦數 (Windows: CallNtPowerInformation)
# ============================================================
class _SystemBatteryState(ctypes.Structure):
    _fields_ = [
        ("AcOnLine", ctypes.c_ubyte),
        ("BatteryPresent", ctypes.c_ubyte),
        ("Charging", ctypes.c_ubyte),
        ("Discharging", ctypes.c_ubyte),
        ("Spare1", ctypes.c_ubyte * 3),
        ("Tag", ctypes.c_ulong),
        ("MaxCapacity", ctypes.c_ulong),
        ("RemainingCapacity", ctypes.c_ulong),
        ("Rate", ctypes.c_long),  # mW; negative=discharging
        ("EstimatedTime", ctypes.c_ulong),
        ("DefaultAlert1", ctypes.c_ulong),
        ("DefaultAlert2", ctypes.c_ulong),
    ]

def _watts_from_sbs() -> float:
    """Legacy fast path: SystemBatteryState.Rate (works on most laptops, broken
    on some Dell models during charging — see debug_watts.py)."""
    try:
        sbs = _SystemBatteryState()
        ret = ctypes.windll.powrprof.CallNtPowerInformation(
            5, None, 0, ctypes.byref(sbs), ctypes.sizeof(sbs)
        )
        if ret == 0:
            rate = abs(sbs.Rate)
            if 0 < rate < 200000:
                return round(rate / 1000, 1)
        return 0.0
    except Exception:
        return 0.0


_QUERY_WINDOWS_STATE_PS = r"""
$battery = Get-CimInstance -Namespace root\wmi -ClassName BatteryStatus -ErrorAction SilentlyContinue | Select-Object -First 1 Charging,Discharging,ChargeRate,DischargeRate,RemainingCapacity
$bfull = Get-CimInstance -Namespace root\wmi -ClassName BatteryFullChargedCapacity -ErrorAction SilentlyContinue | Select-Object -First 1 FullChargedCapacity
$hotspot = $null
try {
    $null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager,Windows.Networking.NetworkOperators,ContentType=WindowsRuntime]
    $null = [Windows.Networking.Connectivity.NetworkInformation,Windows.Networking.Connectivity,ContentType=WindowsRuntime]
    $profile = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
    if ($profile) {
        $mgr = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($profile)
        $hotspot = @{state=[string]$mgr.TetheringOperationalState; clients=[int]$mgr.ClientCount; max_clients=[int]$mgr.MaxClientCount}
    }
} catch {}
@{battery=$battery; full_charged=$bfull; hotspot=$hotspot} | ConvertTo-Json -Depth 5 -Compress
"""


def _detect_battery_design_capacity_mwh() -> int:
    """Read Win32_PortableBattery.DesignCapacity once at startup (mWh, constant)."""
    if os.name != "nt":
        return 0
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_PortableBattery | Select-Object -First 1).DesignCapacity"],
            text=True, encoding="utf-8", timeout=5,
            creationflags=_CREATE_NO_WINDOW,
        )
        return int(out.strip())
    except Exception:
        return 0


_BATTERY_DESIGN_CAPACITY_MWH = _detect_battery_design_capacity_mwh()


def _query_windows_state() -> dict:
    """Combined query: battery state + battery full-charged capacity + hotspot
    state via a single PowerShell call.

    Returns {"battery": dict|None, "full_charged": int|None, "hotspot": dict|None}.
    ~150-300ms latency per call.
    """
    empty = {"battery": None, "full_charged": None, "hotspot": None}
    if os.name != "nt":
        return empty
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", _QUERY_WINDOWS_STATE_PS],
            text=True, encoding="utf-8", timeout=8,
            creationflags=_CREATE_NO_WINDOW,
        )
        data = json.loads(out.strip()) if out.strip() else {}
        if not isinstance(data, dict):
            return empty
        battery = data.get("battery")
        if isinstance(battery, list):
            battery = battery[0] if battery else None
        fc = data.get("full_charged")
        if isinstance(fc, list):
            fc = fc[0] if fc else None
        fc_val = None
        if isinstance(fc, dict):
            fc_val = fc.get("FullChargedCapacity")
        return {"battery": battery, "full_charged": fc_val, "hotspot": data.get("hotspot")}
    except Exception:
        return empty


# State for capacity-delta watts calculation
_last_capacity_mwh: int | None = None
_last_capacity_time: float | None = None


def _compute_watts(battery_data) -> float:
    """Compute current battery power flow in W (always positive).

    Priority (do NOT take max — the capacity-delta is quantization-noisy and
    over-reports by 1-2W; only use it when the instantaneous reading failed):
      1. WMI ChargeRate / DischargeRate — instantaneous, accurate when non-zero.
         DischargeRate is reliable while on battery; ChargeRate works mid-charge.
      2. ΔRemainingCapacity / Δt — fallback ONLY when instantaneous is ~0
         (this Dell reports ChargeRate≈0 near full / just-plugged).
      3. SystemBatteryState.Rate — last resort if WMI returned nothing.
    """
    global _last_capacity_mwh, _last_capacity_time

    if os.name != "nt":
        return 0.0

    if not battery_data:
        return _watts_from_sbs()

    charge_rate = int(battery_data.get("ChargeRate") or 0)
    discharge_rate = int(battery_data.get("DischargeRate") or 0)
    instantaneous_mw = max(charge_rate, discharge_rate)

    # Always advance the capacity-delta state so the fallback stays warm.
    cap = int(battery_data.get("RemainingCapacity") or 0)
    now = time.time()
    delta_mw = 0.0
    if _last_capacity_mwh is not None and _last_capacity_time is not None:
        dt_sec = now - _last_capacity_time
        if dt_sec > 0 and cap > 0:
            dcap_mwh = abs(cap - _last_capacity_mwh)
            delta_mw = dcap_mwh * 3600.0 / dt_sec
    _last_capacity_mwh = cap
    _last_capacity_time = now

    # Prefer the instantaneous reading; fall back to capacity-delta only when
    # instantaneous is ~0 (broken ChargeRate on this Dell while charging).
    if instantaneous_mw > 0:
        chosen_mw = instantaneous_mw
    else:
        chosen_mw = delta_mw

    if 0 < chosen_mw < 200000:
        return round(chosen_mw / 1000, 1)

    sbs_w = _watts_from_sbs()
    if sbs_w > 0:
        return sbs_w
    return 0.0

# ============================================================
# 系統資源（CPU / MEM / 頻率）
# ============================================================
def _detect_cpu_base_mhz() -> float:
    """取 CPU base clock（MHz）作為 freq weighting 的基準。

    psutil.cpu_freq().max 在 Windows 上常常等於 current（不可靠），
    所以改用 Win32_Processor.MaxClockSpeed（這個欄位是 base clock，
    通常 ~2000 MHz）。Boost 時 current > base，freq_ratio 可以 > 1，
    讓 boost 狀態反映在 intensity 上。
    """
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_Processor | Select-Object -First 1).MaxClockSpeed"],
                text=True, encoding="utf-8", timeout=5,
                creationflags=_CREATE_NO_WINDOW,
            )
            v = float(out.strip())
            if v > 0:
                return v
        except Exception:
            pass
    try:
        v = float(psutil.cpu_freq().max or 0)
        if v > 0:
            return v
    except Exception:
        pass
    return 2400.0  # 合理 fallback

_CPU_BASE_MHZ = _detect_cpu_base_mhz()
log.info(f"CPU base clock detected: {_CPU_BASE_MHZ:.0f} MHz (used as freq weighting reference)")

def get_system_metrics():
    cpu = psutil.cpu_percent(interval=None)
    mem = psutil.virtual_memory().percent
    try:
        freq = psutil.cpu_freq()
        freq_mhz = float(freq.current) if freq else 0.0
    except Exception:
        freq_mhz = 0.0
    return cpu, mem, freq_mhz

# 先呼叫一次以建立 cpu_percent 的基準（否則第一次回 0.0）
psutil.cpu_percent(interval=None)


# ============================================================
# LibreHardwareMonitor HTTP client
# ============================================================
import urllib.request as _urlreq
import urllib.error as _urlerr


def _flatten_lhm_sensors(node, path=""):
    """Walk LHM sensor tree, return {path: value_string} for leaf sensors."""
    out = {}
    name = node.get("Text", "")
    full = f"{path}/{name}" if path else name
    children = node.get("Children", [])
    if not children:
        v = node.get("Value", "")
        if v:
            out[full] = v
    else:
        for c in children:
            out.update(_flatten_lhm_sensors(c, full))
    return out


def _lhm_value(v: str) -> float:
    """Parse '47.0 °C' or '6.9 W' to float."""
    try:
        return float(v.split()[0])
    except (ValueError, IndexError):
        return 0.0


def get_lhm_metrics() -> dict:
    """Fetch LibreHardwareMonitor sensors. Returns zeros if LHM is unreachable."""
    blank = {
        "cpu_package_temp_c": 0.0, "cpu_package_w": 0.0, "cpu_platform_w": 0.0,
        "cpu_max_clock_mhz": 0.0, "ssd_temp_c": 0.0, "gpu_load_pct": 0.0,
        "ssd_life_pct": 0.0, "ssd_used_space_pct": 0.0,
        "ssd_data_written_gb": 0.0, "ssd_power_on_hours": 0.0,
    }
    try:
        with _urlreq.urlopen(LHM_URL, timeout=LHM_TIMEOUT) as r:
            data = json.load(r)
    except (_urlerr.URLError, OSError, ValueError):
        return blank

    sensors = _flatten_lhm_sensors(data)

    def first(*subs):
        for p, v in sensors.items():
            if all(s in p for s in subs):
                return _lhm_value(v)
        return 0.0

    # Highest active core clock across all P-cores / E-cores
    max_clock = 0.0
    for p, v in sensors.items():
        if "/Clocks/" in p and ("P-Core" in p or "E-Core" in p):
            f = _lhm_value(v)
            if f > max_clock:
                max_clock = f

    return {
        "cpu_package_temp_c": first("/Temperatures/CPU Package"),
        "cpu_package_w": first("/Powers/CPU Package"),
        "cpu_platform_w": first("/Powers/CPU Platform"),
        "cpu_max_clock_mhz": max_clock,
        "ssd_temp_c": first("Composite Temperature"),
        "gpu_load_pct": first("GPU", "/Load/D3D 3D"),
        # SSD 健康(NVMe Health Log,經 LHM 解析)
        # Life = 100 - Percentage Used,我們直接取 LHM 算好的
        "ssd_life_pct": first("/Levels/Life"),
        "ssd_used_space_pct": first("/Load/Used Space"),
        "ssd_data_written_gb": first("/Data/Data Written"),
        "ssd_power_on_hours": first("/Factors/Power On Hours"),
    }


# ============================================================
# LHM self-healing — 偵測 LHM HTTP 死掉,自動 kick 排程任務重啟
# ============================================================
_lhm_consecutive_failures = 0
_lhm_last_revive_attempt = 0.0


def _is_lhm_process_alive() -> bool:
    """便宜判斷:LibreHardwareMonitor.exe 是不是還在 process 列表。"""
    try:
        for p in psutil.process_iter(['name']):
            if (p.info.get('name') or '').lower() == 'librehardwaremonitor.exe':
                return True
    except Exception:
        pass
    return False


def maybe_revive_lhm(lhm_metrics: dict) -> None:
    """LHM API 連續 N 筆讀不到就 kick 一次排程任務。三道保險避免亂重啟:
      1. 要連續 LHM_FAIL_THRESHOLD 次都讀不到,單次 0 不算
      2. 兩次 revive 之間至少 LHM_REVIVE_COOLDOWN_SEC 秒間隔(防死循環)
      3. process 還活著就不重啟 (API 暫時 hiccup 不要再開一個 instance 搶 port)
    """
    global _lhm_consecutive_failures, _lhm_last_revive_attempt

    blank = (lhm_metrics["cpu_package_temp_c"] == 0
             and lhm_metrics["cpu_package_w"] == 0)

    if not blank:
        if _lhm_consecutive_failures > 0:
            log.info(f"LHM recovered after {_lhm_consecutive_failures} blank sample(s)")
        _lhm_consecutive_failures = 0
        return

    _lhm_consecutive_failures += 1
    if _lhm_consecutive_failures < LHM_FAIL_THRESHOLD:
        return

    now = time.time()
    if now - _lhm_last_revive_attempt < LHM_REVIVE_COOLDOWN_SEC:
        return  # cooldown 中,不重複 kick

    if _is_lhm_process_alive():
        # process 在但 API silent → 短暫掛掉,給它一輪再看
        log.info(f"LHM API silent x{_lhm_consecutive_failures} but process alive, skip revive")
        return

    log.warning(f"LHM dead x{_lhm_consecutive_failures} samples, triggering scheduled task")
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"Start-ScheduledTask -TaskName '{LHM_TASK_NAME}'"],
            timeout=8, creationflags=_CREATE_NO_WINDOW, check=False,
        )
        _lhm_last_revive_attempt = now
        log.info("LHM scheduled task triggered for revive")
    except Exception as e:
        log.exception(f"LHM revive call failed: {e}")


# ============================================================
# 低電量 email 警報 — 20/15/10/5% 各觸發一次,充電或回到 25% 才 reset
# ============================================================
_low_batt_alerts_fired: set[int] = set()


def _send_email_alert(subject: str, body: str) -> None:
    """SMTP 發信(阻塞式)— 只在 _send_email_alert_bg 的 daemon thread 裡跑,不會卡採樣。"""
    if not EMAIL_CONFIG_FILE.exists():
        log.warning(f"email_config.json 不存在 ({EMAIL_CONFIG_FILE}),跳過 email alert")
        return
    try:
        cfg = json.loads(EMAIL_CONFIG_FILE.read_text(encoding="utf-8"))
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = cfg["from_address"]
        msg["To"] = cfg["to_address"]
        msg.set_content(body)
        ctx = ssl.create_default_context()
        with smtplib.SMTP(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=15) as s:
            s.starttls(context=ctx)
            s.login(cfg["smtp_user"], cfg["smtp_password"])
            s.send_message(msg)
        log.info(f"📧 email sent: {subject}")
    except Exception as e:
        log.exception(f"email send failed: {e}")


def _send_email_alert_bg(subject: str, body: str) -> None:
    """Fire-and-forget email send — 不會 block 採樣 loop。"""
    threading.Thread(target=_send_email_alert, args=(subject, body), daemon=True).start()


def _dashboard_url_block() -> str:
    """回傳含 tunnel URL 的 email 尾段。沒 tunnel_url.txt 時就 fallback local URL。"""
    if TUNNEL_URL_FILE.exists():
        try:
            url = TUNNEL_URL_FILE.read_text(encoding="utf-8").strip().lstrip("﻿")
            if url:
                return f"\n🔗 儀表板連結(可從手機打開,含 token):\n{url}\n"
        except Exception:
            pass
    return f"\n🔗 儀表板(限本機):\nhttp://localhost:{DEFAULT_PORT}/?token={AUTH_TOKEN}\n"


def maybe_send_low_battery_alert(info: dict) -> None:
    """每個 threshold(20/15/10/5%)在一個放電週期內只發一封 email。

    reset 條件:
      1. 接上電源(plugged_in=True)
      2. 電池回到 max(threshold) + 5% 即 25% 以上(hysteresis 防止在 20% 附近震盪重複 fire)
    """
    global _low_batt_alerts_fired

    percent = info.get("percent", -1)
    plugged = info.get("plugged_in", False)
    status = info.get("status", "")
    seconds_left = info.get("seconds_left", -1)

    if percent < 0:
        return  # no battery info

    # Reset:接電或回升到安全區
    if plugged:
        if _low_batt_alerts_fired:
            log.info(f"接上電源,reset 低電量警報(先前 fired: {sorted(_low_batt_alerts_fired)})")
            _low_batt_alerts_fired.clear()
        return
    if percent >= max(LOW_BATT_THRESHOLDS) + LOW_BATT_RESET_HYSTERESIS_PCT:
        if _low_batt_alerts_fired:
            log.info(f"電池回到 {percent}%,reset 低電量警報(先前 fired: {sorted(_low_batt_alerts_fired)})")
            _low_batt_alerts_fired.clear()
        return

    # 僅在真的放電時 fire
    if status != "discharging":
        return

    # 找最高「還沒 fire、已經跨過」的 threshold
    for threshold in sorted(LOW_BATT_THRESHOLDS, reverse=True):
        if percent <= threshold and threshold not in _low_batt_alerts_fired:
            time_left_str = ""
            if seconds_left > 0:
                mins = seconds_left // 60
                if mins < 60:
                    time_left_str = f",預估剩餘 {mins} 分鐘"
                else:
                    time_left_str = f",預估剩餘 {mins // 60} 小時 {mins % 60} 分鐘"
            subject = f"⚠️ 電池 {percent}%(低於 {threshold}%)"
            body = (
                f"你的電池目前 {percent}%,已跨過 {threshold}% 警戒線{time_left_str}。\n\n"
                f"狀態:放電中\n\n"
                f"下一個警戒:"
                f"{next((t for t in sorted(LOW_BATT_THRESHOLDS) if t < threshold), '(無 — 這是最後一個警戒)')}%\n"
                + _dashboard_url_block() +
                f"\n—\n(這封信由 battery_monitor.py 自動於閾值 {threshold}% 觸發)"
            )
            _send_email_alert_bg(subject, body)
            _low_batt_alerts_fired.add(threshold)
            log.info(f"⚠️ 低電量警報:{percent}% (threshold {threshold}%),email 已排入 background 發送")
            break


# ============================================================
# 高電量 email 提醒 — 充到 90% 提醒拔電(避免長期高電量傷電池)
# ============================================================
_high_batt_alert_fired: bool = False


def maybe_send_high_battery_alert(info: dict) -> None:
    """充電到 90% 發一次提醒。掉到 85% 或拔電才 reset,避免在 90% 附近震盪重複發。"""
    global _high_batt_alert_fired

    percent = info.get("percent", -1)
    plugged = info.get("plugged_in", False)

    if percent < 0:
        return

    # Reset:拔電或掉到警戒線 - 5% 以下
    if not plugged:
        if _high_batt_alert_fired:
            log.info(f"拔電,reset 高電量提醒")
            _high_batt_alert_fired = False
        return
    if percent < HIGH_BATT_THRESHOLD - HIGH_BATT_RESET_HYSTERESIS_PCT:
        if _high_batt_alert_fired:
            log.info(f"電池 {percent}% 回到警戒線下,reset 高電量提醒")
            _high_batt_alert_fired = False
        return

    # Fire:插電且到達閾值,且尚未 fire 過
    if percent >= HIGH_BATT_THRESHOLD and not _high_batt_alert_fired:
        subject = f"🔌 電池 {percent}%,該拔電了"
        body = (
            f"你的電池目前 {percent}%,已達 {HIGH_BATT_THRESHOLD}% 提醒線。\n\n"
            f"狀態:充電中\n\n"
            f"長期把鋰電池放在 90-100% 會加速容量衰退。建議:\n"
            f"  • 拔掉充電器,讓它自然放電到 80% 以下\n"
            f"  • 或用智慧插座設定「達 80% 斷電、20% 通電」自動循環\n"
            + _dashboard_url_block() +
            f"\n—\n(這封信由 battery_monitor.py 自動於 {HIGH_BATT_THRESHOLD}% 觸發,\n"
            f" 掉回 {HIGH_BATT_THRESHOLD - HIGH_BATT_RESET_HYSTERESIS_PCT}% 或拔電後才會再發下一次)"
        )
        _send_email_alert_bg(subject, body)
        _high_batt_alert_fired = True
        log.info(f"🔌 高電量提醒:{percent}% (threshold {HIGH_BATT_THRESHOLD}%),email 已排入 background 發送")


# ============================================================
# Claude process activity tracker
# ============================================================
_CPU_COUNT_LOGICAL = psutil.cpu_count(logical=True) or 1
_claude_process_cache: dict[int, psutil.Process] = {}


def get_claude_cpu_pct() -> float:
    """所有 claude.exe process 的 CPU% 加總,normalize 成「佔總 CPU 容量的 %」(0-100)。

    用 psutil.Process.cpu_percent(interval=None) 算 since-last-call 的 delta,
    所以要維護 process 物件 cache,新加入的 PID 該回合貢獻 0(沒 baseline),
    下回合才算真實值。退出的 PID 從 cache 清掉,避免吃記憶體。
    """
    global _claude_process_cache
    try:
        current_pids = set()
        total = 0.0
        for proc in psutil.process_iter(['pid', 'name']):
            try:
                name = (proc.info.get('name') or '').lower()
                if 'claude' not in name:
                    continue
                pid = proc.info['pid']
                current_pids.add(pid)
                cached = _claude_process_cache.get(pid)
                if cached is None:
                    p = psutil.Process(pid)
                    p.cpu_percent(interval=None)  # 第一次回 0,當作 baseline
                    _claude_process_cache[pid] = p
                else:
                    total += cached.cpu_percent(interval=None)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        # GC 已退出的 PID
        for pid in list(_claude_process_cache.keys()):
            if pid not in current_pids:
                del _claude_process_cache[pid]
        # cpu_percent 是 0-100*core,除以核心數 normalize 成「總體佔比」
        return round(total / _CPU_COUNT_LOGICAL, 1)
    except Exception:
        return 0.0


# 啟動就 prime 一次,下回合才有 baseline 可比
get_claude_cpu_pct()


# ============================================================
# App-level snapshot — 每 30 分鐘記一次 top N process 的 CPU/RAM/連線
# ============================================================
_app_process_cache: dict[int, psutil.Process] = {}
_SYSTEM_PROCESS_NAMES = {
    "system", "idle", "system idle process", "registry", "memory compression",
    "secure system", "smss", "csrss", "wininit", "services", "lsass", "winlogon",
    "fontdrvhost", "dwm", "ctfmon", "sihost", "spoolsv",
}


def get_app_snapshot(avg_soc_w: float) -> list[dict]:
    """所有 process 的 since-last-call CPU%、目前 RAM、連線數,
    依 process 名稱聚合(同名多 instance 加總),取 CPU 前 N 名。

    est_watts_avg = (process CPU 佔比) × avg_soc_w
      avg_soc_w 應該是「**這 30 分鐘 SoC 平均瓦數**」(monitor_loop rolling 平均),
      不要傳瞬間值,不然會嚴重低估(CPU burst 完馬上 idle,瞬間 W 通常很小)。
    區間累積電量(Wh)= est_watts_avg × (interval / 3600),由 dashboard 端算。
    """
    global _app_process_cache

    procs_info = []
    current_pids = set()
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            pid = proc.info['pid']
            name = (proc.info.get('name') or '').lower()
            if name.endswith('.exe'):
                name = name[:-4]
            if not name or name in _SYSTEM_PROCESS_NAMES:
                continue
            current_pids.add(pid)
            cached = _app_process_cache.get(pid)
            if cached is None:
                p = psutil.Process(pid)
                p.cpu_percent(interval=None)  # prime baseline
                _app_process_cache[pid] = p
                cpu = 0.0
                ram = p.memory_info().rss / 1024 / 1024
            else:
                cpu = cached.cpu_percent(interval=None)
                ram = cached.memory_info().rss / 1024 / 1024
            procs_info.append((pid, name, cpu, ram))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    # GC dead PIDs
    for pid in list(_app_process_cache.keys()):
        if pid not in current_pids:
            del _app_process_cache[pid]

    # 算每個 pid 的對外連線數(一次性 net_connections 呼叫,快)
    conn_by_pid: dict[int, int] = {}
    try:
        for c in psutil.net_connections(kind='inet'):
            if c.status == 'ESTABLISHED' and c.pid:
                conn_by_pid[c.pid] = conn_by_pid.get(c.pid, 0) + 1
    except (psutil.AccessDenied, PermissionError):
        pass

    # 依 process 名聚合
    by_name: dict[str, dict] = {}
    for pid, name, cpu, ram in procs_info:
        d = by_name.setdefault(name, {"cpu": 0.0, "ram": 0.0, "count": 0, "conn": 0})
        d["cpu"] += cpu
        d["ram"] += ram
        d["count"] += 1
        d["conn"] += conn_by_pid.get(pid, 0)

    total_cpu_raw = sum(d["cpu"] for d in by_name.values())

    rows = []
    for name, d in by_name.items():
        # CPU% 正規化:psutil 給的是「相對於單一核心」的 %,除以核心數變成「總 CPU 容量的 %」
        cpu_norm = d["cpu"] / _CPU_COUNT_LOGICAL
        if total_cpu_raw > 0 and avg_soc_w > 0:
            est_w = (d["cpu"] / total_cpu_raw) * avg_soc_w
        else:
            est_w = 0.0
        rows.append({
            "process_name": name,
            "instance_count": d["count"],
            "cpu_pct": round(cpu_norm, 2),
            "ram_mb": round(d["ram"], 1),
            "est_watts_avg": round(est_w, 2),
            "conn_count": d["conn"],
        })

    rows.sort(key=lambda r: -r["cpu_pct"])
    rows = rows[:APP_TOP_N]

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for r in rows:
        r["timestamp"] = ts
    return rows


def append_app_csv(rows: list[dict]) -> None:
    if not rows:
        return
    is_new = not APP_CSV_FILE.exists()
    with open(APP_CSV_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=APP_CSV_HEADERS)
        if is_new:
            w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in APP_CSV_HEADERS})


# Prime app cache 一次,下次半小時後才有真實 delta 可比
get_app_snapshot(0.0)
_app_sample_counter = 0
# 累積 30 分鐘 window 內的 SoC platform W 樣本 → 算平均後攤給 app
# (用 platform 而非 package,含 RAM/IO/VR loss,更接近真實 SoC 耗能)
_soc_w_sum: float = 0.0
_soc_w_count: int = 0


# ============================================================
# Claude Code token usage — on-demand only
# 同一則回覆在紀錄裡會寫好幾行,接續/分支的 session 也會複製舊對話 → 用 message id 去重,
# 只算第一次出現的那份。
# Claude Code 會清掉一段時間沒動的對話紀錄,所以每則算過的回覆都寫進帳本
# (claude_usage_ledger.csv),統計以帳本為準:原始紀錄被刪,數字不會變少;
# 接續 session 裡複製的舊對話也不會因為原檔不見而被當成新的、重複計算。
# ============================================================
CLAUDE_LEDGER_FILE = SCRIPT_DIR / "claude_usage_ledger.csv"
CLAUDE_SESSIONS_FILE = SCRIPT_DIR / "claude_sessions.json"   # session 名稱、資料夾(原始紀錄刪掉後還認得)
_CC_LEDGER_HEADERS = ["id", "timestamp", "session", "model", "input", "output", "cache_create", "cache_read"]
_CC_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_CC_FIELDS = ("calls", "input", "output", "cache_create", "cache_read")
_cc_lock = threading.Lock()
_cc_files: dict[str, dict] = {}     # 每個對話紀錄檔:讀到哪、標題、資料夾
_cc_seen: set[str] = set()          # 帳本裡已經有的回覆 id
_cc_agg: dict[tuple, list] = {}     # (本機日期 + 小時, session, model) -> [calls, input, output, cache_create, cache_read]
_cc_span: dict[str, list] = {}      # session -> [第一則時間, 最後一則時間](UTC ISO)
_cc_meta: dict[str, dict] = {}      # session -> {"title", "cwd"},存在 CLAUDE_SESSIONS_FILE
_cc_pending: list[list] = []        # 新發現、還沒寫進帳本的回覆
_cc_ledger_loaded = False
_cc_result: dict | None = None
_cc_result_time: float = 0.0
_cc_loading = False
_cc_loading_lock = threading.Lock()  # 只保護 _cc_loading;不能用 _cc_lock,背景解析時會整個卡住


def _cc_session_of(path: Path) -> str:
    rel = path.relative_to(CLAUDE_PROJECTS_ROOT).parts
    if len(rel) >= 4 and rel[-2] == "subagents":
        return rel[-3]
    return path.stem


def _cc_tokens(usage: dict) -> list[int]:
    # 有些回覆外層欄位全是 0,實際用量只在 iterations 裡
    src = usage.get("iterations") or [usage]
    return [sum(int(x.get(k) or 0) for x in src) for k in _CC_TOKEN_KEYS]


def _cc_local_hour(ts: str) -> str:
    """紀錄裡是 UTC,換成本機的 'YYYY-MM-DD HH'"""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H")
    except ValueError:
        return ts[:13].replace("T", " ")


def _cc_add(mid: str, ts: str, session: str, model: str, tok: list[int]) -> None:
    _cc_seen.add(mid)
    a = _cc_agg.setdefault((_cc_local_hour(ts), session, model), [0, 0, 0, 0, 0])
    a[0] += 1
    for i in range(4):
        a[i + 1] += tok[i]
    if ts:
        span = _cc_span.setdefault(session, [ts, ts])
        if ts < span[0]:
            span[0] = ts
        if ts > span[1]:
            span[1] = ts


def _cc_load_ledger() -> None:
    try:
        _cc_meta.update(json.loads(CLAUDE_SESSIONS_FILE.read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        log.exception("claude_sessions.json 讀取失敗,session 名稱會從對話紀錄重新抓")
    if not CLAUDE_LEDGER_FILE.exists():
        return
    with open(CLAUDE_LEDGER_FILE, "rb+") as f:  # 上次寫到一半就停掉:補換行,壞掉的那行讀的時候跳過
        f.seek(0, os.SEEK_END)
        if f.tell():
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\r\n")
    with open(CLAUDE_LEDGER_FILE, "r", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                tok = [int(r[k]) for k in _CC_LEDGER_HEADERS[4:]]
            except (KeyError, TypeError, ValueError):
                continue  # 壞掉的行;那則回覆會從對話紀錄重新抓到(如果還在)
            if r["id"] and r["id"] not in _cc_seen:
                _cc_add(r["id"], r["timestamp"], r["session"], r["model"], tok)


def _cc_flush_ledger() -> None:
    if not _cc_pending:
        return
    try:
        new_file = not CLAUDE_LEDGER_FILE.exists()
        with open(CLAUDE_LEDGER_FILE, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(_CC_LEDGER_HEADERS)
            w.writerows(_cc_pending)
        _cc_pending.clear()
    except OSError:
        log.exception("Claude 用量帳本寫入失敗,下次再試")


def _cc_save_meta() -> None:
    tmp = CLAUDE_SESSIONS_FILE.with_name(CLAUDE_SESSIONS_FILE.name + ".tmp")
    try:
        tmp.write_text(json.dumps(_cc_meta, ensure_ascii=False, indent=0), encoding="utf-8")
        os.replace(tmp, CLAUDE_SESSIONS_FILE)
    except OSError:
        log.exception("claude_sessions.json 寫入失敗")


def _cc_read_new(path: str, st: dict) -> None:
    pos = st["offset"]
    with open(path, "rb") as fh:
        fh.seek(pos)
        for line in fh:
            if not line.endswith(b"\n"):
                break  # 還沒寫完的最後一行,下次再讀
            pos += len(line)
            if b'"usage"' in line and b'"assistant"' in line:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if o.get("type") != "assistant":
                    continue
                if not st["cwd"] and o.get("cwd") and not o.get("isSidechain"):
                    st["cwd"] = o["cwd"]
                m = o.get("message") or {}
                usage = m.get("usage")
                if not usage:
                    continue
                tok = _cc_tokens(usage)
                ts = o.get("timestamp") or ""
                mid = m.get("id") or o.get("requestId") or f"{st['session']}|{ts}|{tok}"
                if mid in _cc_seen or not any(tok):
                    continue
                model = m.get("model") or "unknown"
                _cc_add(mid, ts, st["session"], model, tok)
                _cc_pending.append([mid, ts, st["session"], model, *tok])
            elif not st["first_prompt"] and b'"type":"user"' in line:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if o.get("isMeta") or o.get("isSidechain"):
                    continue
                c = (o.get("message") or {}).get("content")
                texts = [c] if isinstance(c, str) else [
                    b.get("text", "") for b in (c or []) if isinstance(b, dict) and b.get("type") == "text"]
                for t in texts:
                    t = " ".join(t.split())
                    if t and not t.startswith("<") and not t.startswith("Caveat:"):
                        st["first_prompt"] = t[:60]
                        break
            elif b'"custom-title"' in line or b'"ai-title"' in line:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if o.get("type") == "custom-title" and o.get("customTitle"):
                    st["custom_title"] = o["customTitle"]
                elif o.get("type") == "ai-title" and o.get("aiTitle"):
                    st["ai_title"] = o["aiTitle"]
    st["offset"] = pos


def _cc_desktop_titles() -> dict[str, str]:
    """桌面版側欄看到的 session 名稱,對應到 CLI session id(含接續前的舊 id)。"""
    titles: dict[str, str] = {}
    for f in CLAUDE_DESKTOP_DATA.glob("*/claude-code-sessions/*/*/local_*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not d.get("title"):
            continue
        for sid in [d.get("cliSessionId"), *(d.get("priorCliSessionIds") or [])]:
            if sid:
                titles[sid] = d["title"]
    return titles


def get_claude_token_usage() -> dict:
    """Claude Code 用量明細:每個 (本機日期 + 小時, session, model) 一列,儀表板自己依期間 / session 加總。

    HTTP server 是單執行緒,第一次要把帳本和所有對話紀錄讀過一遍(10~20 秒),所以丟背景跑、
    先回 loading;之後只讀新增的部分(< 1 秒),直接在請求裡做。
    """
    global _cc_loading
    if _cc_result is None:
        with _cc_loading_lock:
            if not _cc_loading:
                _cc_loading = True
                threading.Thread(target=_cc_refresh, daemon=True, name="claude-usage").start()
        return {"loading": True}
    if time.time() - _cc_result_time >= CLAUDE_USAGE_CACHE_TTL_SEC:
        _cc_refresh()
    return _cc_result


def _cc_refresh() -> None:
    global _cc_result_time, _cc_loading
    with _cc_lock:
        try:
            _cc_refresh_locked()
        except Exception:
            log.exception("Claude usage parse failed")
            _cc_result_time = time.time()  # 失敗也等一個 TTL 再試,不要每個請求都重跑
        finally:
            _cc_loading = False


def _cc_refresh_locked() -> None:
    global _cc_result, _cc_result_time, _cc_ledger_loaded
    now = time.time()
    t0 = time.perf_counter()
    if not _cc_ledger_loaded:
        _cc_load_ledger()
        _cc_ledger_loaded = True

    # 舊檔先讀:還沒進帳本的回覆,如果也被複製到接續的新檔,會算在原本的 session
    stats = []
    for p in CLAUDE_PROJECTS_ROOT.rglob("*.jsonl"):
        try:
            stats.append((p, p.stat()))
        except OSError:
            continue  # 列出來之後剛好被刪掉
    stats.sort(key=lambda x: x[1].st_mtime)
    found_set = {str(p) for p, _ in stats}
    for gone in [p for p in _cc_files if p not in found_set]:
        del _cc_files[gone]  # 原始紀錄被刪:用量已在帳本裡,只是不再讀它
    for p, ps in stats:
        sp = str(p)
        st = _cc_files.get(sp)
        if st is None or ps.st_size < st["offset"]:  # 新檔,或被改寫過 → 從頭讀(帳本裡有的會跳過)
            st = _cc_files[sp] = {"offset": 0, "session": _cc_session_of(p), "custom_title": "",
                                  "ai_title": "", "first_prompt": "", "cwd": ""}
        if ps.st_size > st["offset"]:
            try:
                _cc_read_new(sp, st)
            except OSError:
                log.exception(f"Claude transcript read failed: {sp}")
    new_replies = len(_cc_pending)
    _cc_flush_ledger()

    # 還在的 session 更新名稱、資料夾(主檔優先,子代理的檔只補空的欄位)
    desktop_titles = _cc_desktop_titles()
    live: dict[str, dict] = {}
    for sp, st in _cc_files.items():
        s = live.setdefault(st["session"], {"custom_title": "", "ai_title": "", "first_prompt": "", "cwd": ""})
        is_main = Path(sp).stem == st["session"]
        for k in s:
            if st[k] and (is_main or not s[k]):
                s[k] = st[k]
    meta_changed = False
    for sid, s in live.items():
        title = desktop_titles.get(sid) or s["custom_title"] or s["ai_title"] or s["first_prompt"]
        new = {"title": title or _cc_meta.get(sid, {}).get("title", ""),
               "cwd": s["cwd"] or _cc_meta.get(sid, {}).get("cwd", "")}
        if sid in _cc_span and _cc_meta.get(sid) != new:
            _cc_meta[sid] = new
            meta_changed = True
    if meta_changed:
        _cc_save_meta()

    # 組回應:在暫存資料夾跑的是排程腳本叫起來的 claude -p,合併成一列「背景自動執行」
    temp_dir = os.path.normcase(os.environ.get("TEMP") or str(Path.home() / "AppData" / "Local" / "Temp"))
    zero = lambda: dict.fromkeys(_CC_FIELDS, 0)
    sessions: dict[str, dict] = {}
    rows_acc: dict[tuple, list] = {}
    auto_runs: set[str] = set()
    for (hour, sid, model), a in _cc_agg.items():
        meta = _cc_meta.get(sid, {})
        cwd = meta.get("cwd", "")
        oid = "auto" if cwd and os.path.normcase(cwd).startswith(temp_dir) else sid
        if oid == "auto":
            auto_runs.add(sid)
        s = sessions.get(oid)
        if s is None:
            s = sessions[oid] = {**zero(), "id": oid, "title": meta.get("title") or "(未命名)", "cwd": cwd,
                                 "first": "", "last": "", "archived": True, "_mo": {}}
        span = _cc_span.get(sid)
        if span:
            s["first"] = min(filter(None, [s["first"], span[0]]))
            s["last"] = max(s["last"], span[1])
        if sid in live:
            s["archived"] = False
        for i, k in enumerate(_CC_FIELDS):
            s[k] += a[i]
        s["_mo"][model] = s["_mo"].get(model, 0) + a[2]
        r = rows_acc.setdefault((hour, oid, model), [0, 0, 0, 0, 0])
        for i in range(5):
            r[i] += a[i]
    if "auto" in sessions:
        sessions["auto"]["title"] = f"背景自動執行({len(auto_runs)} 次)"
        sessions["auto"]["archived"] = False
    out_sessions = sorted(sessions.values(), key=lambda r: r["last"], reverse=True)
    for s in out_sessions:
        mo = s.pop("_mo")
        s["model"] = max(mo, key=mo.get) if mo else ""  # 輸出最多的 model
    s_idx = {s["id"]: i for i, s in enumerate(out_sessions)}
    models = sorted({m for _, _, m in rows_acc})
    m_idx = {m: i for i, m in enumerate(models)}

    _cc_result = {
        "sessions": out_sessions,
        "models": models,
        # 每列 ['YYYY-MM-DD HH'(本機), session 索引, model 索引, calls, input, output, cache_create, cache_read]
        "rows": sorted([d, s_idx[oid], m_idx[m], *a] for (d, oid, m), a in rows_acc.items()),
        "files_found": len(stats),
        "ledger_replies": len(_cc_seen),
    }
    _cc_result_time = now
    elapsed_ms = round((time.perf_counter() - t0) * 1000)
    if elapsed_ms > 1000 or new_replies > 1000:
        log.info(f"📊 Claude usage: {len(stats)} transcripts, {len(out_sessions)} sessions, "
                 f"ledger {len(_cc_seen)} replies (+{new_replies}), {elapsed_ms} ms")


# Auto-calibrating boost-clock max: tracks highest observed CPU clock for freq weighting.
_observed_max_clock_mhz = 0.0


def compute_work_intensity(cpu_pct: float, cpu_freq_mhz: float,
                           disk_read_mb: float, disk_write_mb: float,
                           net_sent_mb: float, net_recv_mb: float,
                           interval_seconds: int,
                           lhm_max_clock_mhz: float = 0.0) -> float:
    """工作強度 0-100，依「純物理」功率比例加權。

    公式：0.80 × CPU + 0.13 × 磁碟 + 0.07 × 網路
    對應筆電可量到的變動功率分配：CPU ~35W、SSD ~6W、WiFi ~3W (合計 ~44W)

    各分項:
      CPU      = cpu% × (current_freq / base_freq)，cap 100
                 boost 時 current > base，freq_ratio > 1 反映「踩到底」狀態
      磁碟 I/O = (read + write MB/s) / 50 × 100，cap 100（50 MB/s 已接近 SSD 功率峰值）
      網路 I/O = (sent + recv MB/s) / 10 × 100，cap 100（10 MB/s 已接近 WiFi 6 功率峰值）

    100 ≈ CPU 滿載 + 磁碟 50MB/s + 網路 10MB/s 同時發生（很罕見）
    50  ≈ CPU 中度 + 一項 I/O 重度

    若 LHM 有提供當下最高核心頻率（含 boost），優先用它做 ratio，並維護
    歷史最高觀測值（_observed_max_clock_mhz）當分母 → 自動校準。
    """
    global _observed_max_clock_mhz

    # CPU 分數 — 優先用 LHM 的真實 max clock (含 boost)
    active_clock = lhm_max_clock_mhz if lhm_max_clock_mhz > 0 else cpu_freq_mhz
    if active_clock > _observed_max_clock_mhz:
        _observed_max_clock_mhz = active_clock
    denom = max(_observed_max_clock_mhz, _CPU_BASE_MHZ, 1.0)
    freq_ratio = active_clock / denom if active_clock > 0 else 1.0
    cpu_score = min(100.0, cpu_pct * freq_ratio)

    # 磁碟 I/O 分數
    if interval_seconds > 0:
        disk_mb_per_sec = (disk_read_mb + disk_write_mb) / interval_seconds
        net_mb_per_sec = (net_sent_mb + net_recv_mb) / interval_seconds
    else:
        disk_mb_per_sec = 0.0
        net_mb_per_sec = 0.0
    disk_score = min(100.0, (disk_mb_per_sec / DISK_IO_FULL_INTENSITY_MB_PER_SEC) * 100)
    net_score = min(100.0, (net_mb_per_sec / NET_IO_FULL_INTENSITY_MB_PER_SEC) * 100)

    intensity = 0.80 * cpu_score + 0.13 * disk_score + 0.07 * net_score
    return round(min(100.0, intensity), 1)

# ============================================================
# 採樣
# ============================================================
def get_battery_info(interval_seconds: int) -> dict:
    # 一次 subprocess 拿到電池+熱點兩個資訊（省一次 PS 啟動成本）
    win_state = _query_windows_state()
    battery_data = win_state.get("battery")
    hotspot_data = win_state.get("hotspot")
    full_charged_mwh = win_state.get("full_charged")

    # 電池健康度 = 目前最大可充飽容量 / 出廠設計容量
    battery_health_pct = 0.0
    if full_charged_mwh and _BATTERY_DESIGN_CAPACITY_MWH > 0:
        battery_health_pct = round(100.0 * int(full_charged_mwh) / _BATTERY_DESIGN_CAPACITY_MWH, 2)

    battery = psutil.sensors_battery()
    net_sent, net_recv = get_and_reset_net_usage()
    disk_read, disk_write = get_and_reset_disk_io()
    watts = _compute_watts(battery_data)
    cpu, mem, cpu_freq = get_system_metrics()
    lhm = get_lhm_metrics()
    intensity = compute_work_intensity(cpu, cpu_freq, disk_read, disk_write,
                                       net_sent, net_recv, interval_seconds,
                                       lhm_max_clock_mhz=lhm["cpu_max_clock_mhz"])
    claude_cpu = get_claude_cpu_pct()
    hotspot_active = bool(hotspot_data and hotspot_data.get("state") == "On")
    hotspot_clients = int((hotspot_data or {}).get("clients", 0))

    if battery is None:
        percent, status, plugged, secs = -1, "no_battery", False, -1
    else:
        if battery.power_plugged:
            status = "charging" if battery.percent < 100 else "full"
        else:
            status = "discharging"
        secs = battery.secsleft
        if secs == psutil.POWER_TIME_UNLIMITED:
            secs = -1
        elif secs == psutil.POWER_TIME_UNKNOWN:
            secs = -2
        percent = int(battery.percent)
        plugged = bool(battery.power_plugged)

    return {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "percent": percent,
        "status": status,
        "plugged_in": plugged,
        "seconds_left": secs,
        "power_watts": watts,
        # Legacy input columns — kept in schema for historical data; always 0 going forward.
        "kb_count": 0,
        "mouse_count": 0,
        "mouse_click": 0,
        "mouse_move": 0,
        "net_sent_mb": net_sent,
        "net_recv_mb": net_recv,
        "cpu_percent": round(cpu, 1),
        "mem_percent": round(mem, 1),
        # 舊欄位 — disk_percent 改成磁碟可用空間意義不大，不再寫入（保留欄位向後相容）
        "disk_percent": 0,
        "cpu_freq_mhz": round(cpu_freq, 0),
        "disk_read_mb": disk_read,
        "disk_write_mb": disk_write,
        "work_intensity": intensity,
        "hotspot_active": hotspot_active,
        "hotspot_clients": hotspot_clients,
        # LHM 新增欄位（LHM 不在跑時為 0）
        "cpu_package_temp_c": lhm["cpu_package_temp_c"],
        "cpu_package_w": lhm["cpu_package_w"],
        "cpu_platform_w": lhm["cpu_platform_w"],
        "cpu_max_clock_mhz": round(lhm["cpu_max_clock_mhz"], 0),
        "ssd_temp_c": lhm["ssd_temp_c"],
        "gpu_load_pct": lhm["gpu_load_pct"],
        # SSD 健康欄位 — LHM 已算好的 Life 跟 Used Space,加上累積寫入量 & 通電時數
        "ssd_life_pct": lhm["ssd_life_pct"],
        "ssd_used_space_pct": lhm["ssd_used_space_pct"],
        "ssd_data_written_gb": lhm["ssd_data_written_gb"],
        "ssd_power_on_hours": lhm["ssd_power_on_hours"],
        "battery_health_pct": battery_health_pct,
        "claude_cpu_pct": claude_cpu,
        "interval_seconds": interval_seconds,
    }

# ============================================================
# CSV（含 schema migration）
# ============================================================
def init_csv():
    if not CSV_FILE.exists():
        with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
            writer.writeheader()
        return

    with open(CSV_FILE, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        headers = next(reader, [])
    missing = [h for h in CSV_HEADERS if h not in headers]
    if not missing:
        return

    rows = []
    with open(CSV_FILE, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            for h in missing:
                if h == "interval_seconds":
                    row.setdefault(h, "60")
                elif h == "hotspot_active":
                    row.setdefault(h, "False")
                else:
                    row.setdefault(h, "0")
            rows.append(row)
    with open(CSV_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writeheader()
        writer.writerows(rows)
    log.info(f"CSV schema migrated, added columns: {', '.join(missing)}")

_backup_done_date = None
_backup_warned_date = None


def maybe_backup_data() -> None:
    """每天第一次採樣時把採樣資料和 Claude 用量帳本複製到 Google Drive。

    在採樣 loop 裡跑,跟寫 CSV 同一條執行緒,不會複製到寫一半的檔案。
    G: 還沒掛上(剛開機、Google Drive 沒開)就下一分鐘再試,當天只記一次 log。
    """
    global _backup_done_date, _backup_warned_date
    today = datetime.now().date()
    if _backup_done_date == today:
        return
    try:
        if not DATA_BACKUP_DIR.parent.is_dir():
            raise FileNotFoundError(f"找不到 {DATA_BACKUP_DIR.parent}")
        DATA_BACKUP_DIR.mkdir(exist_ok=True)
        marker = DATA_BACKUP_DIR / CSV_FILE.name
        # 今天已經備份過(例如程式重啟)就不再複製
        if marker.exists() and datetime.fromtimestamp(marker.stat().st_mtime).date() == today:
            _backup_done_date = today
            return
        for src in (CSV_FILE, APP_CSV_FILE, CLAUDE_LEDGER_FILE, CLAUDE_SESSIONS_FILE):
            if src.exists():
                tmp = DATA_BACKUP_DIR / (src.name + ".tmp")
                shutil.copyfile(src, tmp)  # 先寫暫存檔再換名,雲端不會同步到複製一半的檔案
                os.replace(tmp, DATA_BACKUP_DIR / src.name)
        _backup_done_date = today
        log.info(f"💾 採樣資料已備份到 {DATA_BACKUP_DIR}")
    except OSError as e:
        if _backup_warned_date != today:
            _backup_warned_date = today
            log.warning(f"採樣資料備份失敗,之後每分鐘重試: {e}")


def append_csv(info: dict):
    with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writerow(info)

# ============================================================
# /api/battery: mtime 快取 + 大量資料時 downsample
# ============================================================
_cache_lock = threading.Lock()
_cache_header = b""   # 讀到的檔頭;init_csv 改 schema 會整份重寫,檔頭不同就整份重讀
_cache_offset = 0     # 已經解析到的位置
_cache_rows: list = []

# 儀表板每 10 秒問一次,但電池 CSV 一分鐘才多一筆、app CSV 30 分鐘才多一批。
# 回應依 CSV 的 mtime+size 做 ETag:沒變回 304(不傳資料),有變才重算一次並 gzip 起來重複用。
# ETag 帶上啟動時間,程式更新重啟後瀏覽器不會拿到舊格式的快取。
_RESP_BOOT_ID = f"{int(time.time()):x}"
_resp_cache_lock = threading.Lock()
_resp_cache: dict[str, tuple] = {}  # key -> (etag, body, gzip_body)

def _to_int(v, default=0):
    try:
        return int(v)
    except (ValueError, TypeError):
        return default

def _to_float(v, default=0.0):
    try:
        return float(v)
    except (ValueError, TypeError):
        return default

def _parse_row(row: dict) -> dict:
    return {
        "timestamp": row.get("timestamp", ""),
        "percent": _to_int(row.get("percent")),
        "status": row.get("status", ""),
        "plugged_in": row.get("plugged_in") == "True",
        "seconds_left": _to_int(row.get("seconds_left")),
        "power_watts": _to_float(row.get("power_watts")),
        "kb_count": _to_int(row.get("kb_count")),
        "mouse_count": _to_int(row.get("mouse_count")),
        "mouse_click": _to_int(row.get("mouse_click")),
        "mouse_move": _to_int(row.get("mouse_move")),
        "net_sent_mb": _to_float(row.get("net_sent_mb")),
        "net_recv_mb": _to_float(row.get("net_recv_mb")),
        "cpu_percent": _to_float(row.get("cpu_percent")),
        "mem_percent": _to_float(row.get("mem_percent")),
        "disk_percent": _to_float(row.get("disk_percent")),
        "cpu_freq_mhz": _to_float(row.get("cpu_freq_mhz")),
        "disk_read_mb": _to_float(row.get("disk_read_mb")),
        "disk_write_mb": _to_float(row.get("disk_write_mb")),
        "work_intensity": _to_float(row.get("work_intensity")),
        "hotspot_active": row.get("hotspot_active") == "True",
        "hotspot_clients": _to_int(row.get("hotspot_clients")),
        "cpu_package_temp_c": _to_float(row.get("cpu_package_temp_c")),
        "cpu_package_w": _to_float(row.get("cpu_package_w")),
        "cpu_platform_w": _to_float(row.get("cpu_platform_w")),
        "cpu_max_clock_mhz": _to_float(row.get("cpu_max_clock_mhz")),
        "ssd_temp_c": _to_float(row.get("ssd_temp_c")),
        "gpu_load_pct": _to_float(row.get("gpu_load_pct")),
        "ssd_life_pct": _to_float(row.get("ssd_life_pct")),
        "ssd_used_space_pct": _to_float(row.get("ssd_used_space_pct")),
        "ssd_data_written_gb": _to_float(row.get("ssd_data_written_gb")),
        "ssd_power_on_hours": _to_float(row.get("ssd_power_on_hours")),
        "battery_health_pct": _to_float(row.get("battery_health_pct")),
        "claude_cpu_pct": _to_float(row.get("claude_cpu_pct")),
        "interval_seconds": _to_int(row.get("interval_seconds"), 60) or 60,
    }

def read_csv_cached() -> list:
    """第一次整份讀;之後只解析新 append 的行(整份重讀 16 萬筆要 1.7 秒,每分鐘都會遇到)。"""
    global _cache_header, _cache_offset, _cache_rows
    with _cache_lock:
        try:
            size = CSV_FILE.stat().st_size
        except FileNotFoundError:
            return []
        if size == _cache_offset:
            return _cache_rows
        with open(CSV_FILE, "rb") as f:
            header = f.readline()
            if header != _cache_header or size < _cache_offset:
                _cache_header, _cache_offset, _cache_rows = header, len(header), []
            f.seek(_cache_offset)
            chunk = f.read()
        end = chunk.rfind(b"\n") + 1  # 最後一行還沒寫完就留到下次
        if end:
            fields = next(csv.reader([_cache_header.decode("utf-8")]))
            text = io.StringIO(chunk[:end].decode("utf-8"), newline="")
            new_rows = [_parse_row(r) for r in csv.DictReader(text, fieldnames=fields)]
            _cache_rows = _cache_rows + new_rows  # 換新 list,不動別人手上那份
            _cache_offset += end
        return _cache_rows

_DOWNSAMPLE_AVG_KEYS = (
    "percent", "power_watts",
    "kb_count", "mouse_count", "mouse_click", "mouse_move",
    "net_sent_mb", "net_recv_mb",
    "cpu_percent", "mem_percent", "disk_percent",
    "cpu_freq_mhz", "disk_read_mb", "disk_write_mb", "work_intensity",
    "cpu_package_temp_c", "cpu_package_w", "cpu_platform_w",
    "cpu_max_clock_mhz", "ssd_temp_c", "gpu_load_pct",
    "ssd_life_pct", "ssd_used_space_pct",
    "ssd_data_written_gb", "ssd_power_on_hours",
    "battery_health_pct",
    "claude_cpu_pct",
)

def downsample(rows: list, target: int = DOWNSAMPLE_TARGET) -> list:
    n = len(rows)
    if n <= target:
        return rows
    bucket = n / target
    out = []
    for i in range(target):
        start = int(i * bucket)
        end = min(n, max(start + 1, int((i + 1) * bucket)))
        chunk = rows[start:end]
        if not chunk:
            continue
        rep = dict(chunk[len(chunk) // 2])
        for k in _DOWNSAMPLE_AVG_KEYS:
            vals = [r[k] for r in chunk]
            rep[k] = round(sum(vals) / len(vals), 2)
        out.append(rep)
    return out

# ============================================================
# HTTP Server（token 驗證）
# ============================================================
def get_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()

class _ExclusiveHTTPServer(HTTPServer):
    """HTTPServer that refuses to share a port — acts as our single-instance lock.

    Python's HTTPServer defaults `allow_reuse_address = True`, which on Windows
    means SO_REUSEADDR lets a second process *hijack* the port (opposite of
    Linux semantics). We disable that and additionally set SO_EXCLUSIVEADDRUSE
    on Windows so the bind genuinely fails if another instance is running.
    """
    allow_reuse_address = False

    def server_bind(self):
        if os.name == "nt":
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except (AttributeError, OSError):
                pass
        super().server_bind()

class BatteryHTTPHandler(BaseHTTPRequestHandler):
    def _send(self, body: bytes, status: int = 200, content_type: str = "text/plain; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, payload, status: int = 200):
        self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   status, "application/json; charset=utf-8")

    def _send_cached_json(self, key: str, src: Path, build) -> None:
        try:
            st = src.stat()
        except FileNotFoundError:
            self._send_json([])
            return
        etag = f'"{_RESP_BOOT_ID}-{key}-{st.st_mtime_ns:x}-{st.st_size:x}"'
        with _resp_cache_lock:
            hit = _resp_cache.get(key)
            if hit is None or hit[0] != etag:
                body = json.dumps(build(), ensure_ascii=False).encode("utf-8")
                hit = _resp_cache[key] = (etag, body, gzip.compress(body, 6))
        _, body, gz = hit
        # Cloudflare 轉送時可能把 ETag 改成弱比對 W/"...",比對前拿掉
        sent = [t.strip().removeprefix("W/") for t in (self.headers.get("If-None-Match") or "").split(",")]
        if etag in sent:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        use_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "")
        payload = gz if use_gzip else body
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("ETag", etag)
        self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _check_token(self, params) -> bool:
        token = (params.get("token") or [""])[0]
        return secrets.compare_digest(token, AUTH_TOKEN)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if not self._check_token(params):
            msg = (
                "Unauthorized. Append ?token=YOUR_TOKEN to the URL.\n"
                f"Token is stored in: {TOKEN_FILE}\n"
            )
            self._send(msg.encode("utf-8"), status=401)
            return

        if path in ("/", "/index.html"):
            try:
                html = DASHBOARD_FILE.read_text(encoding="utf-8")
            except FileNotFoundError:
                self._send(b"dashboard.html not found next to battery_monitor.py", status=500)
                return
            self._send(html.encode("utf-8"), content_type="text/html; charset=utf-8")
            return

        if path == "/api/battery":
            def build():
                rows = read_csv_cached()
                if len(rows) > DOWNSAMPLE_TARGET:
                    # 最近 RAW_RECENT_KEEP 筆保留原始 1 分鐘解析度（log 表格 + 近期圖用），
                    # 只把更舊的資料抽稀（30 天圖才需要），避免整個被壓成 ~3 分鐘。
                    recent = rows[-RAW_RECENT_KEEP:]
                    older = rows[:-RAW_RECENT_KEEP]
                    if older:
                        older = downsample(older, max(1, DOWNSAMPLE_TARGET - len(recent)))
                    rows = older + recent
                return rows
            self._send_cached_json("battery", CSV_FILE, build)
            return

        if path == "/api/current":
            # 即時取樣（interval 此處純為標籤，傳 0 表示「不適用於常規取樣節奏」）
            self._send_json(get_battery_info(0))
            return

        if path == "/api/apps":
            def build():
                with open(APP_CSV_FILE, "r", encoding="utf-8") as f:
                    return list(csv.DictReader(f))
            try:
                self._send_cached_json("apps", APP_CSV_FILE, build)
            except Exception as e:
                self._send(f"app csv read failed: {e}".encode("utf-8"), status=500)
            return

        if path == "/api/claude-usage":
            try:
                self._send_json(get_claude_token_usage())
            except Exception as e:
                self._send(f"claude usage parse failed: {e}".encode("utf-8"), status=500)
            return

        self.send_error(404)

    def log_message(self, fmt, *args):
        # 抑制預設 access log，避免洗版
        pass

# ============================================================
# 主程式
# ============================================================
def monitor_loop(interval: int):
    log.info(f"Sampling every {interval}s -> {CSV_FILE}")
    while True:
        try:
            info = get_battery_info(interval)
            append_csv(info)
            # LHM self-healing — 用剛剛這筆的 LHM 值判斷,該救就救
            maybe_revive_lhm({
                "cpu_package_temp_c": info["cpu_package_temp_c"],
                "cpu_package_w": info["cpu_package_w"],
            })
            # 低電量 email 警報(20/15/10/5% 各一封,充電後 reset)
            maybe_send_low_battery_alert(info)
            # 高電量 email 提醒(充到 90% 一封,拔電或掉到 85% 才 reset)
            maybe_send_high_battery_alert(info)
            # 每天備份一次 CSV 到 Google Drive
            maybe_backup_data()
            # 累積 SoC platform W → 給 app snapshot 算 rolling 平均(避免抓到瞬間 idle)
            global _app_sample_counter, _soc_w_sum, _soc_w_count
            if info["cpu_platform_w"] > 0:
                _soc_w_sum += info["cpu_platform_w"]
                _soc_w_count += 1

            # App snapshot — 每 N 個採樣記一次(N=30,base 60s → 30 分鐘一次)
            _app_sample_counter += 1
            if _app_sample_counter >= APP_SNAPSHOT_EVERY_N_SAMPLES:
                _app_sample_counter = 0
                avg_soc_w = (_soc_w_sum / _soc_w_count) if _soc_w_count > 0 else 0.0
                _soc_w_sum = 0.0; _soc_w_count = 0  # reset for next window
                try:
                    app_rows = get_app_snapshot(avg_soc_w)
                    append_app_csv(app_rows)
                    if app_rows:
                        top = app_rows[0]
                        log.info(f"📱 app snapshot: {len(app_rows)} apps · "
                                 f"avg SoC {avg_soc_w:.1f}W · "
                                 f"top {top['process_name']} {top['cpu_pct']}% = {top['est_watts_avg']}W")
                except Exception:
                    log.exception("app snapshot failed")
            plugged = "🔌" if info["plugged_in"] else "🔋"
            hs = f"  📶ON×{info['hotspot_clients']}" if info["hotspot_active"] else ""
            # 顯示 LHM 資料時加 [ ]，沒抓到（0）就省略整段
            lhm_part = ""
            if info["cpu_package_temp_c"] > 0 or info["cpu_package_w"] > 0:
                clock_max = info.get("cpu_max_clock_mhz") or info["cpu_freq_mhz"]
                lhm_part = (f"  [CPU {info['cpu_package_temp_c']:.0f}°C "
                            f"{info['cpu_package_w']:.1f}W @ {clock_max:.0f}MHz · "
                            f"SSD {info['ssd_temp_c']:.0f}°C]")
            claude_part = f"  🤖{info['claude_cpu_pct']:.0f}%" if info["claude_cpu_pct"] > 5 else ""
            log.info(
                f"{plugged} {info['percent']}% ({info['status']})  "
                f"⚡{info['power_watts']}W  🔥{info['work_intensity']}  "
                f"cpu={info['cpu_percent']}% mem={info['mem_percent']}%  "
                f"disk ⬇{info['disk_read_mb']}MB ⬆{info['disk_write_mb']}MB  "
                f"net ⬇{info['net_recv_mb']}MB ⬆{info['net_sent_mb']}MB{hs}{lhm_part}{claude_part}"
            )
        except Exception:
            log.exception("monitor_loop iteration failed")
        time.sleep(interval)

def main():
    parser = argparse.ArgumentParser(description="Battery & system monitor")
    parser.add_argument("--interval", type=int, default=60, help="取樣間隔秒數，預設 60")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"web server port，預設 {DEFAULT_PORT}")
    args = parser.parse_args()

    # 先綁 port — 同時當作 single-instance lock，第二個 instance 會在此失敗
    try:
        server = _ExclusiveHTTPServer(("0.0.0.0", args.port), BatteryHTTPHandler)
    except OSError as e:
        log.error(f"Cannot bind port {args.port}: {e}. Another instance running?")
        sys.exit(1)

    init_csv()
    threading.Thread(target=monitor_loop, args=(args.interval,), daemon=True).start()

    lan_ip = get_lan_ip()
    url_local = f"http://localhost:{args.port}/?token={AUTH_TOKEN}"
    url_lan = f"http://{lan_ip}:{args.port}/?token={AUTH_TOKEN}"
    log.info("=" * 70)
    log.info("Dashboard URLs (bookmark one of these):")
    log.info(f"  Local:  {url_local}")
    log.info(f"  LAN:    {url_lan}")
    log.info(f"  Token file: {TOKEN_FILE}")
    log.info("Press Ctrl+C to stop.")
    log.info("=" * 70)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down")
        server.server_close()

if __name__ == "__main__":
    main()
