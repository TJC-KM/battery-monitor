"""一次性診斷：dump 三個 Windows 電池 API，找出充電 0W 的原因。

用法：
  1. 把電源插上（如果還沒插）
  2. python debug_watts.py
  3. 觀察「SystemBatteryState.Rate」對照「BatteryStatus.ChargeRate」
"""
import ctypes
import time
from ctypes import c_ubyte, c_ulong, c_long, Structure, byref, sizeof
import subprocess


class SYSTEM_BATTERY_STATE(Structure):
    _fields_ = [
        ("AcOnLine", c_ubyte),
        ("BatteryPresent", c_ubyte),
        ("Charging", c_ubyte),
        ("Discharging", c_ubyte),
        ("Spare1", c_ubyte * 3),
        ("Tag", c_ulong),
        ("MaxCapacity", c_ulong),
        ("RemainingCapacity", c_ulong),
        ("Rate", c_long),
        ("EstimatedTime", c_ulong),
        ("DefaultAlert1", c_ulong),
        ("DefaultAlert2", c_ulong),
    ]


def read_system_battery_state():
    sbs = SYSTEM_BATTERY_STATE()
    ret = ctypes.windll.powrprof.CallNtPowerInformation(5, None, 0, byref(sbs), sizeof(sbs))
    if ret != 0:
        return None, f"NT status 0x{ret:08x}"
    return sbs, None


def read_wmi():
    """從 root\\wmi BatteryStatus 抓 ChargeRate / DischargeRate"""
    cmd = [
        "powershell", "-NoProfile", "-Command",
        "Get-CimInstance -Namespace root\\wmi -ClassName BatteryStatus | "
        "Select-Object PowerOnline,Charging,Discharging,ChargeRate,DischargeRate,RemainingCapacity,Voltage | "
        "ConvertTo-Json -Compress",
    ]
    try:
        out = subprocess.check_output(cmd, text=True, encoding="utf-8", timeout=5)
        import json
        return json.loads(out.strip())
    except Exception as e:
        return {"_error": str(e)}


def dump_once(label=""):
    print(f"\n=== sample {label} @ {time.strftime('%H:%M:%S')} ===")

    sbs, err = read_system_battery_state()
    if sbs is None:
        print(f"[SystemBatteryState] FAILED: {err}")
    else:
        print(f"[SystemBatteryState] (我們的程式用的 API)")
        print(f"  AcOnLine          = {bool(sbs.AcOnLine)}")
        print(f"  BatteryPresent    = {bool(sbs.BatteryPresent)}")
        print(f"  Charging          = {bool(sbs.Charging)}")
        print(f"  Discharging       = {bool(sbs.Discharging)}")
        print(f"  MaxCapacity       = {sbs.MaxCapacity:,} mWh")
        print(f"  RemainingCapacity = {sbs.RemainingCapacity:,} mWh "
              f"({100*sbs.RemainingCapacity/max(sbs.MaxCapacity,1):.1f}%)")
        print(f"  Rate (signed mW)  = {sbs.Rate:>+10d}  →  {sbs.Rate/1000:.2f} W")
        print(f"  abs(Rate)         = {abs(sbs.Rate):>10d}  →  我們程式回傳: ", end="")
        abs_r = abs(sbs.Rate)
        if 0 < abs_r < 200000:
            print(f"{abs_r/1000:.1f} W")
        else:
            print(f"0 W ←─── 因為 Rate {'=0' if abs_r==0 else '超出 0~200000mW 範圍'}")

    print(f"\n[root\\wmi BatteryStatus] (對照組)")
    w = read_wmi()
    if "_error" in w:
        print(f"  FAILED: {w['_error']}")
    else:
        # 可能是單一物件或陣列
        if isinstance(w, list):
            w = w[0] if w else {}
        cr = w.get("ChargeRate", 0)
        dr = w.get("DischargeRate", 0)
        print(f"  PowerOnline       = {w.get('PowerOnline')}")
        print(f"  Charging          = {w.get('Charging')}")
        print(f"  Discharging       = {w.get('Discharging')}")
        print(f"  ChargeRate        = {cr:>+10} mW  →  {cr/1000:.2f} W")
        print(f"  DischargeRate     = {dr:>+10} mW  →  {dr/1000:.2f} W")
        print(f"  Voltage           = {w.get('Voltage')} mV")


if __name__ == "__main__":
    print("把電源線插上，等 3 秒讓 Windows 偵測到後開始取樣...")
    print("會連續取 6 筆，每 2 秒一次（共 12 秒）")
    for i in range(6):
        dump_once(f"{i+1}/6")
        if i < 5:
            time.sleep(2)
    print("\n=== 完成 ===")
    print("請看上面充電狀態下：")
    print("  - SystemBatteryState.Rate 是 0 還是有值？")
    print("  - 如果 SBS=0 但 WMI ChargeRate 有值，就是 SBS API 在你機型回不準")
    print("  - 我們改用 WMI ChargeRate/DischargeRate 即可解決")
