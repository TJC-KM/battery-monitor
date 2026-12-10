# 🔋 Battery Monitor

即時監測筆電電池、瓦數、網路流量、CPU/MEM/磁碟，記錄到 CSV，並提供深色主題網頁儀表板（含本機與區網存取）。

## 安裝

需要 Python 3.7+：

```bash
pip install psutil
```

## 使用方式

```bash
# 預設：每 60 秒記錄一次，Web Server 在 port 5678
python battery_monitor.py

# 自訂取樣間隔（秒）
python battery_monitor.py --interval 30

# 自訂 port
python battery_monitor.py --port 8888
```

啟動後會在 console / `battery_monitor.log` 印出兩個 URL：

```
Local:  http://localhost:5678/?token=XXXX
LAN:    http://192.168.x.x:5678/?token=XXXX
```

任一張貼到瀏覽器即可。**Token 必填**（不帶會回 401）。Token 存於 `auth_token.txt`，第一次執行自動產生。

## 區網從另一台電腦監看

確認此機防火牆放行對應 port（預設 5678）後，在另一台電腦的瀏覽器貼上 `LAN` 那條 URL（含 token）。

## 跨網路存取（不同 Wi-Fi / 在外面）

LAN URL 只在同一個區網內可用。若要從外面或別的網路看，建議用 [Tailscale](https://tailscale.com)：

1. 在這台 Windows **和** 你想監看的另一台裝置上各裝一次 Tailscale，登入**同一個帳號**
2. 兩台都會拿到一個 `100.x.x.x` 的虛擬 IP（在 Tailscale 的系統列圖示能看到）
3. 把 LAN URL 裡的 IP 換成這台的 Tailscale IP 即可：
   ```
   http://100.x.x.x:5678/?token=XXXX
   ```

特性：

- 走 WireGuard 端對端加密，不經第三方
- 自動穿越 NAT，不用設 router port forwarding
- 個人帳號免費（100 台裝置以內）
- 主程式完全不用改

## 功能

- ✅ 電量 / 充放電狀態 / 剩餘時間 / 即時瓦數（合併在同一張雙軸圖）
- ✅ 網路流量（上傳 / 下載 MB）
- ✅ CPU / 記憶體 / 磁碟使用率
- ✅ 自訂日期區間 + 1/3/7/30 天快捷
- ✅ 大資料量自動 downsample（>2000 點時伺服器端聚合）
- ✅ Token 驗證
- ✅ Single-instance lock（透過 port 綁定，防止重複啟動寫壞 CSV）
- ✅ Rotating log（`battery_monitor.log`，1MB × 3 backup）

## 開機自動啟動

雙擊 `start_monitor.vbs` 即可在背景啟動（無視窗）。如要每次開機自動跑：

1. 按 `Win + R`，輸入 `shell:startup`
2. 把 `start_monitor.vbs` 的捷徑丟進該資料夾

## 停止

雙擊 `stop_monitor.bat`，會精準殺掉 battery_monitor 的 process（不會誤殺其他 pythonw 工具）。

## CSV 欄位

| 欄位 | 說明 |
|------|------|
| `timestamp` | 取樣時間 |
| `percent` | 電量百分比（-1 = 無電池） |
| `status` | charging / discharging / full / no_battery |
| `plugged_in` | True / False |
| `seconds_left` | 預估剩餘秒數（-1=充電中, -2=未知） |
| `power_watts` | 當下電池進/出瓦數（Windows） |
| `kb_count` | 舊欄位（鍵盤事件數）— 新版固定為 0，僅保留歷史資料 |
| `mouse_count` | 舊欄位（滑鼠事件數）— 新版固定為 0，僅保留歷史資料 |
| `mouse_click` | 舊欄位 — 新版固定為 0 |
| `mouse_move` | 舊欄位 — 新版固定為 0 |
| `net_sent_mb` | 取樣期間上傳 MB |
| `net_recv_mb` | 取樣期間下載 MB |
| `cpu_percent` | CPU 使用率 |
| `mem_percent` | 記憶體使用率 |
| `disk_percent` | 系統碟使用率 |
| `interval_seconds` | 該筆取樣使用的間隔（用於儀表板還原 per-minute） |

舊版 CSV 啟動時會自動補上缺漏欄位（schema migration），歷史資料保留。

## 檔案結構

```
battery_monitor.py    主程式（採樣 + HTTP server）
dashboard.html        儀表板前端（被 / 路徑直接 serve）
battery_log.csv       採樣資料（不進版控；每天備份到 Google Drive 06. 生活\BatteryMonitor備份）
auth_token.txt        驗證 token（首次執行自動產生；勿提交）
battery_monitor.log   執行日誌（rotating）
start_monitor.vbs     背景啟動
stop_monitor.bat      停止
stop_monitor.ps1      實際 kill 邏輯（被上面兩個呼叫）
```
