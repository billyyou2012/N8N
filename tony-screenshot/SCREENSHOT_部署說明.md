# 東尼截圖功能部署說明（2026-12-30）

目的：從外面（Muse 經隧道 → bridge → 公司電腦執行端）截值班電腦螢幕回來確認，
實現雙向來回。兩條路：

| 路徑 | 入口 | 圖大小 | 用途 |
|---|---|---|---|
| HTTP（主） | bridge `/screenshot` → 執行端 8788 `/screenshot` | 寬 1280、JPEG q60、≤150KB | Muse 在外面看畫面確認 |
| 序列（備） | 東尼 USB 送 `SCREEN [寬]` | 寬 720、q42、≤28KB | Jarvis/東尼路徑，LOG 協定回傳 |

序列版壓到 ≤28KB 是因為東尼韌體 `HTTP_LOG_CAP = 40K` base64 字元上限，
28KB JPEG → base64 約 37K，**韌體不用改、不用重燒**。

## 要覆蓋的檔案

### 公司電腦（東尼執行端 v2.5 所在資料夾，wheel\）
1. `wheel_screenshot.py`（**新檔**，截圖模組）
2. `wheel_httpd.py`（覆蓋，新增 `/screenshot` 路由）
3. `wheel_responder.py`（覆蓋，新增 `SCREEN` 序列指令）

### 筆電（bridge 所在資料夾，m5-companion\bridge\）
4. `server.py`（覆蓋，新增 `_screenshot_call` 與 `/screenshot` 路由）

> ⚠️ 覆蓋前先備份原檔（改名加 `.bak_20261230`），出問題把備份改回來重啟即可。
> ⚠️ 部署包裡的 `wheel_httpd.py` 是交接副本改的，**不含**公司電腦現行版可能有的
> `/license` 路由（交接副本比現行版舊）。覆蓋前先比對現行 `wheel_httpd.py`
> 有沒有 `/license`，有就把截圖那段路由貼過去，不要整檔覆蓋掉 license。
> 同理 `server.py` 覆蓋前確認現行版與副本差異（隧道 Pinggy 等新改動可能不在副本裡），
> 差異大就只貼 `_screenshot_call` 函式 + `/screenshot` 路由兩段。

## 需要裝 Pillow 嗎？
不用。`wheel_screenshot.py` 先試 PIL.ImageGrab（有裝比較穩），
沒裝就用純標準庫 ctypes：Win32 BitBlt + Windows 內建 GDI+ 編 JPEG。
想裝也可以：`pip install Pillow`（執行端啟動.bat 本來就會裝 pyserial/paramiko）。

## 重啟方式
- 公司電腦：關掉「東尼執行端」視窗，重新雙擊 `啟動.bat`。
- 筆電 bridge：`schtasks /run /tn "M5 Watchdog"`（不要直接 exec 跑 server.py）。

## 測試步驟
1. 公司電腦本機瀏覽器開 `http://127.0.0.1:8788/ping` → `{"ok": true, ...}`
2. 開 `http://127.0.0.1:8788/screenshot` → JSON 有 `ok/w/h/bytes/b64`，
   b64 解碼存成 .jpg 能打開就是成功。或先跑模組自測：
   `python wheel_screenshot.py` → 產出 `screen_test.jpg`。
3. 筆電開 `http://127.0.0.1:8778/screenshot?raw=1` → 直接看到值班電腦畫面。
4. 外面經隧道：查 ntfy 會合點拿 public_url（見 SKILL.md），
   開 `<public_url>/screenshot`（JSON）或 `<public_url>/screenshot?raw=1`（圖片）。
5. 序列路徑：東尼送 `SCREEN`，應回 `ACK SCREEN` → `LOG B SCREEN <長度>` →
   `LOG D SCREEN <序號> <base64>` × N → `LOG E SCREEN <bytes>`。

## 已知限制
- bridge 的 `_wheel_target()` 若指到東尼 ESP32 本體 IP（ARP 找的），
  韌體沒有 `/screenshot` 路由會 404。先開 bridge `/wheel_exec` 確認登記的
  ip 是公司電腦；不是的話等執行端重新登記（啟動後 2.5 秒自動登記，
  需 config 有 bridge_url），或之後幫韌體加路由。
- 螢幕鎖定（Win+L）截到登入畫面/黑畫面；硬體加速 overlay、DRM 畫面會是黑的。
- 多螢幕截虛擬桌面全範圍再縮到寬 1280，字會比較小；要看細節可加 `?w=1920&q=75`
  （檔案會超過 150KB 上限自動降品質，仍回得來）。
- 截圖不佔 busy 鎖，查告警/打 license 進行中也能截，方便確認狀態。
- 安全性沿用既有：執行端只允許內網來源 + 可選 token；bridge 隧道網址
  約每小時換、不要外流，截圖可能含公司畫面內容。

## 回復方式
把備份的 `.bak_20261230` 改回原名（`wheel_screenshot.py` 直接刪），
重啟執行端與 bridge 即回到原狀。
