#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
M5Stack CoreS3 ↔ 電腦 橋接伺服器
=============================================
功能：
  GET  /ping                  → 健康檢查
  POST /ask?w=&h=&fmt=&q=     → 接收影像（raw RGB565），呼叫 AI 看圖，回傳 JSON
  POST /say?w=&h=&fmt=&q=     → 同上（別名）

設計：
  - 板子送「原始 RGB565」畫面（CoreS3 的 GC0308 沒有硬體 JPEG 編碼器）
  - 本伺服器用 PIL 轉成 JPEG，再送 DeepSeek 視覺模型
  - 回傳 {"text": "...", "ms": 123}
"""
import base64
import io
import json
import os
import re
import struct
import threading
import sys
import time
import urllib.request
import urllib.parse
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

# Windows 主控台預設 cp950，強制 UTF-8 以正確輸出中文（喚醒詞等）
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from PIL import Image

import audio_util
import extras
import listen_util

# ★ 2026-10-28 10:40 新增：會議記錄（主人要求的「幫我記錄下列對話」等）
#   獨立模組，不 import server.py，依賴由下方 meeting.init() 注入。
import meeting

# ★★★ 2026-10-23 07:20 本機人形偵測（取代 DeepSeek API）
#
#  原本：每張照片都呼叫 call_vision() → 每次都要付費，一晚 480 次。
#  現在：在電腦上跑 torchvision SSDLite（或 YOLO / HOG），
#        零費用、約 0.15 秒、斷網照樣可用。
#
#  ★ 匯入失敗不會讓 server 掛掉：SENT_DETECT=None 時自動退回 API。
#    這樣就算換電腦忘了裝套件，哨兵仍然能用（只是要錢）。
try:
    import sentinel_detect as SENT_DETECT
except Exception as _e:
    SENT_DETECT = None
    print("  [sentinel] 本機偵測模組不可用（%s）→ 將退回 API" % repr(_e)[:80])

ROOT = os.path.dirname(os.path.abspath(__file__))
CFG  = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))

# ★ 是否允許退回雲端 API（config.json 設 "sentinel_allow_api_fallback": false 可強制只用本機）
#   ★★★ 必須放在 CFG 載入之後，否則 NameError（2026-10-23 07:18 實測抓到）
SENT_ALLOW_API_FALLBACK = (CFG.get("sentinel_allow_api_fallback", True) is not False)

API_BASE = CFG["api_base"].rstrip("/")
API_KEY  = CFG["api_key"]
VISION   = CFG.get("vision_model", "deepseek-v4-flash-vision-exp")
TEXT     = CFG.get("text_model", "deepseek-v4-flash")
PORT     = int(CFG.get("server_port", 8778))

HERE = os.path.dirname(os.path.abspath(__file__))
SAVE_DIR = os.path.join(ROOT, "shots")
os.makedirs(SAVE_DIR, exist_ok=True)

# ---- Telegram 轉傳（token 直接讀 OpenClaw 設定，不另外保存一份）----
TG_CHAT_ID = str(CFG.get("telegram_chat_id", "6993952262"))


def _tg_token():
    try:
        p = os.path.join(os.path.expanduser("~"), ".openclaw", "openclaw.json")
        d = json.load(open(p, encoding="utf-8"))
        return d.get("channels", {}).get("telegram", {}).get("botToken")
    except Exception:
        return None


# ---- 哨兵模式狀態（板子回報、網頁讀取）----
#
#  ★ 2026-10-22 22:20
#  server.py(8778) 與 dashboard.py(8779) 是兩個獨立程序，
#  所以狀態一定要落地成檔案才共用得到。
SENT_FILE = os.path.join(ROOT, "sentinel_state.json")
SENT_DEFAULT = {
    "on": False,          # 哨兵是否開啟
    "since": 0,           # 開啟時間（unix）
    "last_shot": 0,       # 最後一次拍照上傳時間
    "last_person": 0,     # 最後一次偵測到人的時間
    "shots": 0,           # 累計拍照數
    "hits": 0,            # 累計偵測到人的次數
    "last_note": "",      # 最後一則判別說明
    "last_alert": 0,      # 最後一次「真的發 Telegram + 錄音」的時間
}

# ★★★ 2026-10-23 00:25 夜間防洗版（主人要睡覺，跑整晚）
#
#  原本：每分鐘拍到人就發 Telegram + 叫板子錄 20 秒。
#        只要誤判一次，一整晚就是幾百則訊息、幾百個 627KB 錄音檔。
#
#  改成：偵測到人「照樣計數」，但 Telegram 與錄音最多每 10 分鐘一次。
#        冷卻期間仍會存照片，只是不打擾手機。
#
#  ★ 2026-10-23 08:35 主人測試時發現「站在前面卻沒反應」
#
#    原因就是這個 600 秒冷卻：人在 08:28 就被判成 0.904 有人，
#    但那時距上次通知才 7 分鐘，所以系統看到卻不吭聲。
#    測試時這設定太長，改成可從 config.json 調，預設 60 秒。
#
#    config.json 加 "sentinel_alarm_gap": 60 即可調整（秒）。
ALARM_GAP = int(CFG.get("sentinel_alarm_gap", 60) or 60)


def _sent_prune(folder, keep=500):
    """只保留最新的 keep 張哨兵照片，超過就刪最舊的。

    ★ 2026-10-23 08:45 主人要求：
       「最多可以儲存500張超過就是取代舊的」
       這裡用 mtime 排序（檔名本身就含時間，但用 mtime 更保險）。
    """
    try:
        names = [os.path.join(folder, n) for n in os.listdir(folder)
                 if n.lower().endswith((".jpg", ".jpeg", ".png"))]
        if len(names) <= keep:
            return 0
        names.sort(key=lambda p: os.path.getmtime(p))   # 舊 → 新
        drop = names[:len(names) - keep]
        for p in drop:
            try:
                os.remove(p)
            except Exception:
                pass
        # 照片刪了，判定紀錄也一起清，否則 _meta.json 會一直長大
        try:
            d = _sent_meta_load()
            gone = set(os.path.basename(p) for p in drop)
            changed = False
            for k in list(d):
                if k in gone:
                    d.pop(k, None)
                    changed = True
            if changed:
                _sent_meta_write(d)
        except Exception:
            pass
        return len(drop)
    except Exception as e:
        print("  !! 清理哨兵照片失敗:", repr(e)[:80])
        return 0


def _sent_load():
    try:
        with open(SENT_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
        out = dict(SENT_DEFAULT)
        out.update({k: d[k] for k in SENT_DEFAULT if k in d})
        return out
    except Exception:
        return dict(SENT_DEFAULT)


def _sent_save(d):
    try:
        tmp = SENT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, SENT_FILE)
    except Exception as e:
        print("  !! sentinel save failed:", repr(e)[:90])


# ------------------------------------------------------------
#  哨兵照片的判定紀錄（每張照片「有沒有偵測到人」）
#
#  ★ 2026-10-23 10:20 主人要求：
#      「如果有偵測到人的照片，可不可以讓他有個特別標注，
#        那我可以比對 Telegram 上面的結果」
#
#  為什麼要單獨存一份，而不是只存在 sentinel_state.json：
#    state 只記「這一輪」的累計數字，照片是一張一張留下來的。
#    要能回頭比對「這張照片當時被判成什麼」，就必須逐張記。
#
#  格式：{ "<檔名>": {"p": 0/1, "s": 分數, "e": 引擎, "n": 0/1, "t": 時間} }
#    p = person（畫面上有人）
#    n = notified（真的發了 Telegram）
#    兩者刻意分開：冷卻中的照片 p=1 但 n=0，這正是主人要比對的差異。
# ------------------------------------------------------------
SENT_META = os.path.join(ROOT, "shots", "sentinel", "_meta.json")


def _sent_meta_load():
    try:
        with open(SENT_META, encoding="utf-8") as f:
            d = json.load(f) or {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _sent_meta_write(d):
    try:
        os.makedirs(os.path.dirname(SENT_META), exist_ok=True)
        tmp = SENT_META + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, SENT_META)
    except Exception as e:
        print("  !! 哨兵判定紀錄寫入失敗:", repr(e)[:80])


def _sent_meta_set(name, person, score, engine, notified):
    """記下一張照片的判定結果。失敗不影響主流程。"""
    try:
        d = _sent_meta_load()
        d[name] = {
            "p": 1 if person else 0,
            "s": round(float(score or 0.0), 3),
            "e": str(engine or ""),
            "n": 1 if notified else 0,
            "t": time.time(),
        }
        # 只留最新 800 筆，避免檔案無限長（照片上限 500，留一點餘裕）
        if len(d) > 800:
            for k in sorted(d, key=lambda x: d[x].get("t", 0))[:len(d) - 800]:
                d.pop(k, None)
        _sent_meta_write(d)
    except Exception as e:
        print("  !! 哨兵判定紀錄失敗:", repr(e)[:80])




# ---- 危險指令的合理性檢查 ----
#
#  ★ 2026-10-26 10:45 新增（主人回報「無緣無故開啟哨兵模式」）
#
#  背景：10:12 一段 3.5 秒模糊語音被 Whisper 幻覺成
#        「常見詞：哨兵模式、開啟哨兵模式、開啟哨兵模式、尚且復原…」
#        → sentinel_intent 命中「開啟哨兵」→ 真的開了，拍了 60 張。
#
#  為什麼要這一層：哨兵會持續拍照、耗電、發 Telegram，
#  誤開的代價遠高於「漏執行」。所以寧可回「我沒聽清楚」。
_DANGER_JUNK = ("常見詞", "尚且", "復原", "以下", "列舉", "例如",
                "語音助理指令", "這是一段")


def _danger_cmd_sane(text: str) -> bool:
    """危險指令（哨兵）是否像真人講的話。False = 可疑，不執行。"""
    t = (text or "").strip()
    if not t:
        return False

    # ① 幻覺特徵詞直接擋
    for j in _DANGER_JUNK:
        if j in t:
            return False

    # ② 太長：真人下這種指令不會超過 30 字
    if len(t) > 30:
        return False

    # ③ 標點太多（Whisper 幻覺常喷、；：這種）
    if sum(t.count(c) for c in "、；：;:。") >= 3:
        return False

    # ④ 同一個指令詞出現超過一次（「開啟哨兵…開啟哨兵…」）
    for k in ("開啟哨兵", "解除哨兵", "哨兵模式"):
        if t.count(k) >= 2:
            return False

    return True


def _sent_set_on(on: bool):
    d = _sent_load()
    if d.get("on") == on:
        return d
    d["on"] = bool(on)
    d["since"] = time.time() if on else 0
    if on:
        # 重新開啟：計數歸零，方便看出這一輪跑了多少
        d["shots"] = 0
        d["hits"] = 0
        d["last_shot"] = 0
        d["last_person"] = 0
        d["last_note"] = ""
    _sent_save(d)
    print("  [sentinel] %s" % ("開啟" if on else "解除"))
    return d


# ---- 遠端指令佇列（單檔，跨程序重啟仍在）----
CMD_FILE = os.path.join(ROOT, "cmd.json")

# ★★★ 2026-10-24 12:10 指令送達保證（實測抓到指令被吃掉）
#
#   症狀：控制面板按「解除哨兵」→ bridge 記錄「板子取走指令: sentinel_off」
#         → 板子序列埠完全沒有收到 → 一直拍到第 536 張。
#
#   原因：板子的 http_get() 抓取不完整時會自動「再抓一次」，
#         但 /reminders 第一次就把指令刪掉了 → 第二次拿到 null
#         → 指令永久消失（server 已刪、板子沒收到）。
#
#   修法：新韌體輪詢時帶 ?last=<上一條執行完的指令>，伺服器收到 ack 才移除。
#         在 ack 之前指令保留並可重送，最多 CMD_MAX_SEND 次或 CMD_TTL 秒。
#         舊韌體（沒帶 last）維持原本「取走即刪」行為，不會重複執行。
CMD_TTL = 120.0        # 動作型指令最長保留秒數（拍照／錄影，遲到就沒意義）
CMD_MAX_SEND = 12      # 同一條指令最多重送次數

# ★★★ 2026-10-28 17:05 新增（修「網頁取消哨兵但 Jarvis 沒同步」）
#
#   實測：主人 16:55:14 按取消，板子 16:59:56 才輪詢（差 282 秒），
#         指令被 CMD_TTL=120 判逾期丟棄，網頁又被校正回「開啟」。
#
#   為什麼要分類：
#     動作型（capture / record / video）→ 遲到執行反而困擾，維持 120 秒
#     狀態型（sentinel / sentinel_off / quiet / volume…）→ 遲到執行仍正確，
#             沒有理由 120 秒就丟掉。
#   板子輪詢是 60 秒一次，只要忙一下就超過 120 秒，這是設計缺陷不是特例。
CMD_TTL_STATE = 900.0  # 狀態型指令保留 15 分鐘

# 這些是「狀態型」：設定了就一直有效，遲到執行不會錯
_CMD_STATE_NAMES = (
    "sentinel", "sentinel_on", "sentinel_off",
    "quiet", "volume", "wake", "record_start", "record_stop",
    "radio_on", "radio_off", "meeting_start", "meeting_stop",
)


def _cmd_ttl_for(v):
    """依指令類型回傳對應的 TTL（秒）。"""
    v = (v or "").strip()
    if v in _CMD_STATE_NAMES:
        return CMD_TTL_STATE
    # 前綴比對（例如 volume3、sentinel_...）
    for n in _CMD_STATE_NAMES:
        if v.startswith(n):
            return CMD_TTL_STATE
    return CMD_TTL

# ★ 2026-10-28 08:57：舊 ack 重複提示的去重表。
#   key=指令值, value=上次印出時間。只為了不讓 server.log 被同一行洗版。
_ack_noise_last = {}


def _cmd_load():
    try:
        with open(CMD_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _cmd_save(d):
    try:
        if not d.get("queue"):
            try:
                os.remove(CMD_FILE)
            except Exception:
                pass
            return
        d["cmd"] = d["queue"][0]
        d["at"] = time.time()
        with open(CMD_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception as e:
        print("  !! save cmd failed:", repr(e)[:80])


def _cmd_queue(d):
    """正規化佇列：新格式是 list of dict，舊格式是 list of str。"""
    q = d.get("queue")
    if not isinstance(q, list):
        one = d.get("cmd")
        q = [one] if one else []
    out = []
    for it in q:
        if isinstance(it, str) and it:
            out.append({"v": it, "ts": d.get("at", 0) or time.time(), "n": 0})
        elif isinstance(it, dict) and it.get("v"):
            out.append({"v": it["v"],
                        "ts": float(it.get("ts", 0) or 0),
                        "n": int(it.get("n", 0) or 0)})
    return out


def _cmd_expire(q):
    """丟掉過期或重送太多次的指令。

    ★ 2026-10-28 17:05：改用分類 TTL。
      狀態型（sentinel 等）給 900 秒，動作型維持 120 秒。
      逾期時用 WARN 等級印出，方便日後確認是不是又被丟掉。
    """
    now = time.time()
    keep = []
    for it in q:
        ttl = _cmd_ttl_for(it.get("v"))
        if it["ts"] and (now - it["ts"]) > ttl:
            print("  [cmd] !! 逾期丟棄(%.0fs > %.0fs):" % (now - it["ts"], ttl),
                  it["v"])
            continue
        if it["n"] > CMD_MAX_SEND:
            print("  [cmd] !! 重送過多丟棄:", it["v"])
            continue
        keep.append(it)
    return keep


def _peek_cmd():
    d = _cmd_load()
    q = _cmd_expire(_cmd_queue(d))
    return q[0]["v"] if q else None


def _cmd_pending(names):
    """佇列裡是否還有指定指令（用來避開「剛按開啟又被回報關閉」的競態）。"""
    d = _cmd_load()
    for it in _cmd_expire(_cmd_queue(d)):
        if it["v"] in names:
            return True
    return False


def _apply_board_sentinel(board_on: bool):
    """用板子回報的真實狀態校正 sentinel_state.json。

    ★ 2026-10-24 12:10：修「控制網頁顯示已解除、板子還在拍」。
      原本狀態檔只由 /cmd?set= 寫入，指令遺失時就永遠對不上。
      現在每次 /reminders 輪詢都帶 ?sent=0|1，以板子實際狀態為準。

      競態保護：剛按下的 sentinel / sentinel_off 還在佇列裡就暫不矯正，
      否則使用者按下開啟後的那一次輪詢（板子還沒執行）會把狀態改回關閉。
    """
    try:
        if _cmd_pending(("sentinel", "sentinel_on", "sentinel_off")):
            return
        d = _sent_load()
        if bool(d.get("on")) == bool(board_on):
            return
        d["on"] = bool(board_on)
        d["since"] = time.time() if board_on else 0
        _sent_save(d)
        print("  [sentinel] 依板子回報校正為:", "開啟" if board_on else "解除")
    except Exception as e:
        print("  !! 校正哨兵狀態失敗:", repr(e)[:80])


def _set_cmd(v: str):
    """排入指令（佇列，不再互相覆蓋）

    ★★★ 2026-10-22 00:05 修正（實測抓到）

      原本是「單一檔案覆寫」：
        23:48:04 set worker0（停止錄影）
        23:48:39 set worker2        ← 直接把 worker0 蓋掉
      結果板子永遠收不到停止指令，錄影停不下來。

      改為佇列（最多 8 筆）。同值指令只保留一筆，避免 worker0 疊一堆。
    """
    try:
        d = _cmd_load()
        q = _cmd_expire(_cmd_queue(d))
        q = [it for it in q if it["v"] != v]
        q.append({"v": v, "ts": time.time(), "n": 0})
        _cmd_save({"queue": q[-8:]})
    except Exception as e:
        print("  !! set cmd failed:", repr(e)[:80])


def _take_cmd(last=None, reliable=False):
    """取走指令。

    reliable — 板子有沒有帶 ?last= 參數（有沒有送達保證的能力）
        True   新韌體：收到 ack 才移除，未 ack 前持續重送
        False  舊韌體：維持原行為「取走即刪」（絕對不重複執行）

    ★ 不能用 last=None 判斷新舊韌體：新韌體未執行任何指令時也會帶 ?last=（空字串），
      用「是否為 None」會把「新韌體空 ack」誤判成舊韌體，
      結果新韌體第一次就取走即刪，送達保障完全失效（實測踩到）。
      所以改由呼叫端明確告知 reliable，不再猜。
    """
    d = _cmd_load()
    q = _cmd_expire(_cmd_queue(d))

    # ---- 先處理 ack（只有新韌體會帶）----
    # ★★★ 2026-10-24 21:20 修正（實測抓到，嚴重）
    #
    #   原本只比對「值」：q = [it for it in q if it["v"] != last]
    #   板子的 s_lastCmd 會一直保留上一條執行過的指令，所以每次輪詢都在重複 ack 同一值。
    #   於是「同一條指令送出第二次」時，第一次留下的舊 ack 會把剛排入的新指令當成已執行刪掉。
    #   實測：21:19 按解除 → 21:19:36 板子帶 last=sentinel_off（14:23 那次留下的）
    #         → 新指令被誤刪 → 板子從沒收到 → 一直拍（114→588 張）
    #
    #   修法：只有「已經在先前某一輪交付給板子」的指令才接受 ack（n >= 1）。
    #   n 在本次函式尾端才遞增，所以 n >= 1 就代表是更早一次請求交付的，
    #   不可能與「同一輪才剛交付」的指令混淆，舊 ack 也無法誤刪新指令。
    if reliable and last:
        keep = []
        acked = False
        for it in q:
            if it["v"] == last and int(it.get("n", 0)) >= 1:
                acked = True
                continue
            keep.append(it)
        if acked:
            q = keep
            print("  [cmd] 板子回報執行完成:", last)
            _cmd_save({"queue": q})
        else:
            # ★ 2026-10-28 08:57 修正（日誌被 2103 行同樣的訊息洗版）
            #   板子的 s_lastCmd 會一直保留上一條執行過的指令，
            #   所以每次輪詢都帶同一個舊 ack，這裡就一直印「忽略過期 ack」。
            #   行為本身正確（不能誤刪新指令），但日誌會無限成長。
            #   → 同一個值 10 分鐘內只印一次，其餘靜默。
            global _ack_noise_last
            _now = time.time()
            _prev = _ack_noise_last.get(last, 0)
            if (_now - _prev) > 600:
                _ack_noise_last[last] = _now
                print("  [cmd] 忽略過期 ack（新指令尚未交付）:", last,
                      "[同值 10 分鐘內不再重複提示]")
            elif len(_ack_noise_last) > 32:
                _ack_noise_last.clear()
                _ack_noise_last[last] = _now
    if not q:
        return None

    head = q[0]
    head["n"] = int(head.get("n", 0)) + 1

    if reliable:
        # 新韌體：保留到 ack，可重送
        _cmd_save({"queue": q})
        if head["n"] > 1:
            print("  [cmd] 重送指令(%d):" % head["n"], head["v"])
        else:
            print("  [cmd] 板子取走指令:", head["v"])
        return head["v"]

    # 舊韌體：取走即刪（不重複執行）
    v = head["v"]
    q.pop(0)
    _cmd_save({"queue": q})
    print("  [cmd] 板子取走指令:", v)
    return v


def tg_send_photo(path: str, caption: str = "") -> bool:
    """把板子拍到的照片轉傳到主人的 Telegram"""
    tok = _tg_token()
    if not tok:
        print("  !! telegram: 讀不到 token，略過轉傳")
        return False
    try:
        bd = "----m5shot%d" % int(time.time() * 1000)
        body = b""
        body += ("--%s\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n%s\r\n" % (bd, TG_CHAT_ID)).encode()
        body += ("--%s\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n%s\r\n" % (bd, caption)).encode()
        body += ("--%s\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"shot.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n" % bd).encode()
        with open(path, "rb") as f:
            body += f.read()
        body += b"\r\n"
        body += ("--%s--\r\n" % bd).encode()
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendPhoto" % tok, data=body,
            headers={"Content-Type": "multipart/form-data; boundary=" + bd})
        r = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
        print("  → Telegram 轉傳 ok=%s" % r.get("ok"))
        return bool(r.get("ok"))
    except Exception as e:
        print("  !! telegram 轉傳失敗:", repr(e)[:110])
        return False

def tg_send_audio(path: str, caption: str = "") -> bool:
    """把板子錄好的錄音轉傳到主人的 Telegram"""
    tok = _tg_token()
    if not tok:
        print("  !! telegram: 讀不到 token，略過音檔轉傳")
        return False
    try:
        bd = "----m5rec%d" % int(time.time() * 1000)
        fname = os.path.basename(path)
        body = b""
        body += ("--%s\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n%s\r\n" % (bd, TG_CHAT_ID)).encode()
        body += ("--%s\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n%s\r\n" % (bd, caption)).encode()
        body += ("--%s\r\nContent-Disposition: form-data; name=\"document\"; filename=\"%s\"\r\nContent-Type: audio/wav\r\n\r\n" % (bd, fname)).encode()
        with open(path, "rb") as f:
            body += f.read()
        body += b"\r\n"
        body += ("--%s--\r\n" % bd).encode()
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendDocument" % tok, data=body,
            headers={"Content-Type": "multipart/form-data; boundary=" + bd})
        r = json.loads(urllib.request.urlopen(req, timeout=90).read().decode())
        print("  → Telegram 音檔 ok=%s" % r.get("ok"))
        return bool(r.get("ok"))
    except Exception as e:
        print("  !! telegram 音檔轉傳失敗:", repr(e)[:110])
        return False


def _ffmpeg():
    """找 ffmpeg（PATH 或 winget 安裝位置）"""
    import shutil
    p = shutil.which("ffmpeg")
    if p:
        return p
    cand = os.path.join(os.path.expanduser("~"), "AppData", "Local", "Microsoft",
                        "WinGet", "Packages")
    try:
        for root, dirs, files in os.walk(cand):
            if "ffmpeg.exe" in files:
                return os.path.join(root, "ffmpeg.exe")
    except Exception:
        pass
    return None


def tg_send_video(path: str, caption: str = "") -> bool:
    """把錄好的 MP4 轉傳到主人的 Telegram"""
    tok = _tg_token()
    if not tok:
        print("  !! telegram: 讀不到 token，略過影片轉傳")
        return False
    try:
        bd = "----m5vid%d" % int(time.time() * 1000)
        body = b""
        body += ("--%s\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n%s\r\n" % (bd, TG_CHAT_ID)).encode()
        body += ("--%s\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n%s\r\n" % (bd, caption)).encode()
        body += ("--%s\r\nContent-Disposition: form-data; name=\"video\"; filename=\"vid.mp4\"\r\nContent-Type: video/mp4\r\n\r\n" % bd).encode()
        with open(path, "rb") as f:
            body += f.read()
        body += b"\r\n"
        body += ("--%s--\r\n" % bd).encode()
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendVideo" % tok, data=body,
            headers={"Content-Type": "multipart/form-data; boundary=" + bd})
        r = json.loads(urllib.request.urlopen(req, timeout=180).read().decode())
        print("  -> Telegram 影片 ok=%s" % r.get("ok"))
        return bool(r.get("ok"))
    except Exception as e:
        print("  !! telegram 影片轉傳失敗:", repr(e)[:120])
        return False


DEFAULT_Q = "請用繁體中文，一句話（30 字以內）簡短描述你看到什麼。若是文字、菜單、招牌、標籤，請直接讀出內容。"

# 警廣交通網（全國治安交通網）即時串流
#   MP3-in-HLS，由 server 端 ffmpeg 即時轉 PCM 再送給板子
#
# ★★★ 2026-10-27 08:40 主人明確要求：
#
#   「原本 icon 裡面的警廣不能被改掉耶！我叫他放歌的時候，
#     他就自己切到飛碟廣播電台去播放歌給我聽；要停止就按一下
#     機器人的頭像。不能跟 icon 裡面的功能互相取代。」
#
#   → 所以這裡【保持警廣】，一句都不動。
#     icon #4 三連點永遠播警廣，與語音放歌完全無關。
RADIO_URL = "https://stream.pbs.gov.tw/live/mp3:PBS/playlist.m3u8"
RADIO_NAME = "警廣交通網"

# ---- 中廣音樂網：只給「語音放歌」用，與上面的警廣各自獨立 ----
#   ★ 2026-10-27 13:50 主人要求：飛碟電台 → 改成中廣音樂網
#     實測 ffmpeg 可正常解碼：
#       Stream #0:0: Audio: aac (HE-AAC), 44100 Hz, stereo, 63 kb/s
#   舊的飛碟（保留註記以便還原）：
#     https://n10.rcs.revma.com/em90w4aeewzuv
UFO_URL  = "https://n03.rcs.revma.com/ndk05tyy2tzuv"
UFO_NAME = "中廣音樂網"

# ---- 電台語音意圖 ----
#   「放首歌」「放音樂」「開電台」「飛碟」「廣播」→ 播
#   「停歌」「關電台」「不要放」                → 停
#   ★ 必須排除「這是什麼歌 / 這首歌叫什麼」那種「聽歌辨識」意圖，
#     否則主人想問歌名卻變成開電台。
# ★★★ 2026-10-27 11:30 修正（主人：「叫他放歌只是敷衍我」）
#
#  原本是「精確字串」比對，實測這句完全比對不到：
#    「放一首歌來聽吧」→ None → 掉進一般問答 → AI 只動嘴不動手
#
#  改成「正則片語」，吃下自然說法：放一首歌 / 來點音樂 / 聽音樂 …
#  但仍嚴格排除【聽歌辨識】意圖（見 _radio_intent 的 _RADIO_ID_KEYS 判斷）。
_RADIO_ON_PATTERNS = (
    r"放.{0,4}歌",        # 放歌 / 放首歌 / 放一首歌 / 放個歌 / 放兩首歌
    r"來.{0,4}歌",        # 來首歌 / 來一首歌 / 來點歌
    r"唱.{0,4}歌",        # 唱首歌 / 唱一首歌
    r"放.{0,4}音樂",      # 放音樂 / 放點音樂 / 放一段音樂
    r"來點音樂",
    r"聽.{0,2}音樂",      # 聽音樂 / 聽點音樂
    r"(想|要|可以)聽歌",   # 想聽歌 / 我要聽歌（★ 不含單純「聽歌」，那留給辨識）
    r"來一首",            # 來一首
    r"放點什麼", r"隨便放", r"放點音樂",
    r"開.{0,3}電台",      # 開電台 / 開個電台
    r"開.{0,3}廣播",      # 開廣播 / 開個廣播
    r"轉到.{0,3}電台",
    r"開台",             # 開台
    # ★ 2026-10-27 11:32 補回：原本是裸的「廣播」通用詞，
    #   改正則時漏掉，導致「聽廣播」變成 None。
    #   仍安全：辨識類說法（這是什麼歌…）已由 _RADIO_ID_KEYS 先擋。
    r"廣播",             # 聽廣播 / 廣播電台 / 放廣播
    r"收音機", r"飛碟",

    # ★★ 2026-10-27 14:12 修正（主人：「又跳回待機了」）
    #   STT 會把句首 1~2 個字吃掉，實測：
    #     正確「放一首歌來聽吧」→ 這次聽到「首歌來聽吧」
    #   上面所有片語都從「放/來/唱」開頭，開頭一被切就全部打不到。
    #   用 ^ 鎖句首，只吃「開頭就是殘句」的情況，
    #   所以「這首歌」「那首歌」不會誤觸（它們開頭是「這/那」）。
    r"^(首音樂)",   # 首音樂（「首歌」改由下面那條限定尾巴的規則負責）
    r"^(點音樂|點歌)",   # 點音樂 / 點歌（「來點音樂」被截頭）
    r"^(樂來聽|樂聽)",   # 音樂來聽吧（被截成「樂來聽」）
    r"^音樂(來|放|吧|呀|啊|$)",  # 音樂 / 音樂來聽 / 音樂放下去

    # ★★ 2026-10-27 19:12 修正（主人：「我說播音樂來聽，他說幫你剝然後就沒了」）
    #   実測日誌（STT 兩次都聽對了，是規則沒蓋到）：
    #     19:10:29 -> 聽到的「撥個音樂來聽吧」  → None
    #     19:11:02 -> 聽到的「播音樂來聽」      → None
    #   「播」和「撥」都是常見同音錯字，必須一起吃下。
    r"[播撥].{0,4}音樂",   # 播音樂 / 撥個音樂 / 播首音樂
    r"[播撥].{0,4}歌",     # 播歌 / 撥首歌 / 撥個歌
    r"[播撥].{0,3}電台",   # 播電台 / 撥廣播
    r"^[播撥]",            # 播下去 / 撥吧（極短句）

    # ★★ 2026-10-27 19:14 修正（主人：「我叫他唱一首歌，他說要什麼音樂風格」）
    #   日誌：「唱一首歌」→ STT 只轉出「一首歌吧」（開頭「唱」被吃掉）
    #   上面那條 唱.{0,4}歌 需要「唱」開頭，一被切就全部打不到。
    #   用 ^ 鎖句首，並限定尾巴是語氣詞/動作詞，
    #   避免「一首歌叫什麼名字」這種問句被誤當成播放。
    r"^一首歌(吧|呀|啊|喔|哦|來|聽|$)",  # 一首歌吧 / 一首歌來聽
    r"^首歌(吧|呀|啊|來|聽|$)",        # 首歌吧（連「一」也被切）
)
_RADIO_OFF_WORDS = ("停歌", "關歌", "停止播放", "不要放", "關電台",
                    "停電台", "停止電台", "關掉音樂", "關音樂", "別放了",
                    # ★ 2026-10-27 08:22 補：實測「關掉電台」沒被存到
                    #   因為清單裡只有「關電台」，中間多一個「掉」就比對不到。
                    "關掉電台", "關掉廣播", "關廣播", "停廣播",
                    "關閉電台", "不要播", "別播了", "夠了", "停下來")
_RADIO_ID_KEYS = ("這是什麼", "什麼歌", "哪首歌", "這首歌叫", "這是哪首",
                  "這是啥歌", "歌名",
                  # ★ 2026-10-27 11:30：新增片語後，「什麼音樂」也要排除，
                  #   否則「這是什麼音樂」會被當成「放音樂」。
                  "什麼音樂", "哪首音樂", "這首音樂",
                  # ★ 2026-10-27 19:14：新增「播/撥」片語後，「影音播放器」這類
                  #   名詞會被誤當指令。實測「撥放器是什麼」→ True（錯）。
                  #   這幾個是「名詞」不是「動作」，先擋掉。
                  "播放器", "撥放器", "播放軟體", "撥放軟體",
                  "播放清單", "撥放清單")


# ============================================================
#  東尼查告警 意圖（2026-10-28 16:38 新增）
#
#  主人流程：
#    喊 Jarvis「叫東尼查 LS722122 告警」
#    → bridge 回 action=wheel + site
#    → Jarvis 用 ESP-NOW 送 CMD 給東尼
#    → 東尼經 USB 叫公司電腦跑 AMOS
#    → LOG 回傳 → Jarvis 分析後唸出
#
#  ★ 只認「有提到東尼」的句子，避免誤判。
# ============================================================
_RE_WHEEL_SITE = re.compile(
    r"([A-Za-z]{1,6}[\-]?\d{3,9}"      # 例：LS722122、ENB1234、LS-722122
    r"|\b[A-Za-z]{2,6}\d?[A-Za-z]?\d{4,9}\b)",  # 較寬鬆的字母數字混合
    re.I)

# ★ 2026-11-04 主人要求四種說法都要能用：
#   ①叫東尼打LS720446的license  ②叫東尼打license LS720446
#   ③叫東尼LS720446License打上  ④東尼打LS720446 License
#
#   ② 的坑：抓站號前會先把空白消掉 → "licenseLS720446"
#   而 _RE_WHEEL_SITE 的 [A-Za-z]{1,6} 是貪婪的，會把 license 的尾巴
#   "ENSELS" 一起吃進去 → 站名變 ENSELS720446（打錯站！）
#   解法：抓站號前先把這些「指令英文字」從句子抹掉。
_RE_SITE_NOISE = re.compile(
    r"licen[cs]e|licensefile|ライセンス|"
    r"line\s*(?:程式|程序|程式碼|城市|成式|稱式|prog|program)?|"
    r"lexus|lex\s*us|雷克薩斯|來克薩斯|"
    r"dyson|戴森|來程式|來成式|賴程式|"
    r"install\s*key|key\s*file|"
    r"wheel|alarms?|alarm\s*list|ALT\b",
    re.I)

# 嚴格格式：2 個字母 + 6~9 位數字（LS720446 / GS43000728）
_RE_STRICT_SITE = re.compile(r"([A-Za-z]{2})[\s\-]?(\d{6,9})")


def _strip_site_noise(s):
    """把指令英文字（license / wheel / alarm…）從句子抹掉，避免被混進站名。"""
    if not s:
        return s
    return _RE_SITE_NOISE.sub(" ", s)


# ★ 2026-10-29 10:38：主人指定「查LS722122告警」「查LS722122 alarm」
#   「LS722122告警」都要能用 —— 這幾句沒有「東尼」三個字，
#   所以改用「有沒有講到告警」來判斷意圖。
# ★ 2026-10-29 10:50：主人實測「告警」被聽成「造景」、
#   也有「告件 / 告知」這種同音誤聽，一併收進來。
# ★ 2026-10-29 11:16：實測「告警」被聽成「高景」，再補幾個同音字。
_RE_ALARM_WORD = re.compile(
    r"(告警|警報|報警|告警單|造景|告件|告知|高景|告景|搞景|造井|"
    # ★ 2026-11-04 15:00 主人實測：講「查LS720446的告警」，
    #   STT 聽成「查ls 720446的高警」→「高警」不在詞庫 → 判不出要做什麼
    #   → 被反問「要查告警還是打 license」。
    #   這裡把「告警」常見的同音誤聽全收進來。
    r"高警|告緊|告經|高經|高緊|造警|糟景|繳警|"
    r"alarms?|alarm\s*list|ALT\b)", re.I)

# ★ 2026-10-29 10:50：STT 常把機站前綴聽成別的字母。
#   只在「3 個字母 + 數字」且整串符合真實格式時才替換，
#   避免誤傷真的 3 字母機站。
_SITE_PREFIX_FIX = (
    ("IOS", "LS"), ("LAS", "LS"), ("I0S", "LS"),
    ("L5S", "LS"), ("US", "LS"), ("LSO", "LS"),
)
# 真實機站格式：2 個字母 + 6~9 位數字（LS729983 / GS43000728）
_RE_SITE_SHAPE = re.compile(r"^([A-Z]{2})(\d{6,9})$")


def _normalize_site_text(s):
    """把 STT 切開的機站代號接回去。

    ★ 2026-10-29 11:12：主人實測「ls7 29983」→ 中間那個空白是
      「數字 ↔ 數字」之間，上一版只接「字母 ↔ 數字」，所以接不起來。
      改成：空白兩邊都是英數字就接起來。
    """
    if not s:
        return s
    s = re.sub(r"([A-Za-z0-9])\s+([A-Za-z0-9])", r"\1\2", s)
    return s


def _squash_alnum(s):
    """把整句裡「英數字之間」的空白全部去掉 —— 只在第一次抓不到時當保底用。"""
    if not s:
        return s
    return re.sub(r"(?<=[A-Za-z0-9])\s+(?=[A-Za-z0-9])", "", s)


def _fix_site_code(site):
    """把常見誤聽前綴換回 LS，並驗證符合真實機站格式。"""
    if not site:
        return site
    s = site.upper().replace(" ", "").replace("-", "")
    # 先修「3 字母前綴」的誤聽
    for bad, good in _SITE_PREFIX_FIX:
        if s.startswith(bad) and len(s) > len(bad):
            cand = good + s[len(bad):]
            if _RE_SITE_SHAPE.match(cand):
                return cand
    # 本來就合格式 → 直接用
    if _RE_SITE_SHAPE.match(s):
        return s
    # 5 位數字那種（LS72122）仍放行，交給後端查空
    if re.match(r"^[A-Z]{2}\d{4,9}$", s):
        return s
    return s


# ------------------------------------------------------------
#  ★ 2026-10-29 11:16：已知機站清單
#
#  為什麼需要：STT 有時把前綴整個吃掉（LS729983 → 729983）。
#  只剩純數字時，唯一能判斷「這是不是機站」的依據，
#  就是「這台機器真的存在」。
# ------------------------------------------------------------
_SITES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "sites.json")
_KNOWN_SITES = []
_KNOWN_MTIME = 0


def _load_known_sites():
    """讀 sites.json（有改就重讀）。失敗回空清單，不影響主流程。"""
    global _KNOWN_SITES, _KNOWN_MTIME
    try:
        mt = os.path.getmtime(_SITES_FILE)
        if mt == _KNOWN_MTIME and _KNOWN_SITES:
            return _KNOWN_SITES
        data = json.load(io.open(_SITES_FILE, encoding="utf-8"))
        out = []
        for x in (data.get("sites") or []):
            x = str(x).upper().strip()
            if x and x not in out:
                out.append(x)
        _KNOWN_SITES = out
        _KNOWN_MTIME = mt
        return out
    except Exception:
        return _KNOWN_SITES or []


def _remember_site(site):
    """Jarvis 真的回報過的站 → 自動記進清單（下次 STT 掉字時救得回來）。"""
    try:
        site = (site or "").upper().strip()
        if not site or len(site) < 4:
            return
        cur = _load_known_sites()
        if site in cur:
            return
        cur = cur + [site]
        io.open(_SITES_FILE, "w", encoding="utf-8").write(
            json.dumps({"sites": cur,
                        "note": "已知機站清單（自動學習 + 主人確認）。"},
                       ensure_ascii=False, indent=2))
        global _KNOWN_SITES, _KNOWN_MTIME
        _KNOWN_SITES = cur
        _KNOWN_MTIME = 0
        print("  [sites] 新增已知機站:", site)
    except Exception as e:
        print("  !! _remember_site 失敗:", repr(e)[:80])


def _edit1(a, b):
    """兩字串是否「只差一個字」（增/刪/改）。"""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(1 for x, y in zip(a, b) if x != y) == 1
    if la > lb:
        a, b, la, lb = b, a, lb, la
    i = 0
    while i < la and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def _match_known_site(num):
    """把純數字對到已知機站。回 (site, 說明) 或 (None, "")。"""
    known = _load_known_sites()
    if not known or not num:
        return None, ""
    # ① 完全相符（結尾比對：729983 → LS729983）
    hit = [k for k in known if k.endswith(num)]
    if len(hit) == 1:
        return hit[0], "數字完全相符"
    if len(hit) > 1:
        # 多台結尾相同（例如 LS983 / GS983）→ 不敢選
        print("  !! 機站模糊：%s 對到多台 %s，不敢採用" % (num, hit))
        return None, ""

    # ★ 2026-10-29 15:07：禁止差一個字就採用
    #   主人確認 LS729983 與 LS729984 是「不同」的兩台站。
    #   若 STT 聽錯一碼，之前會查到隔壁那台，還回「有 N 個告警」，
    #   主人完全不會發現查錯。→ 寧可回 None，讓主人重講。
    cand = []
    for k in known:
        tail = k[-len(num):] if len(num) <= len(k) else k
        if _edit1(tail, num):
            cand.append(k)
    if cand:
        print("  !! 機站差一個字，不敢猜：說的是 %s，最接近的是 %s"
              % (num, "、".join(cand[:3])))
    return None, ""


# ============================================================
#  ★ 2026-11-04：任務分類（查告警 / 打 license）
#
#  為什麼需要：實測舊的 _wheel_intent 對下面 8 句全部回傳機站代號，
#  它根本沒有「要做什麼」的概念，抓到站號就當查告警：
#      幫我看LS722122的告警            → LS722122 ✓
#      叫東尼幫我打LS720446的LICENSE    → LS720446  ← 也是回機站
#  所以必須先判斷種類，再交給對應的處理。
#
#  判定順序：license 優先（講到 license 一定是 license，不會是查告警）
#          其次 alarm
#          都沒有 → None，讓上層反問，不要亂猜（動站台 license 風險高）
# ============================================================
_RE_LICENSE_WORD = re.compile(
    r"(licen[cs]e|ライセンス|授權|授权|"
    r"來信|来信|賴森|來森|來勝|賴勝|萊森|來sens|"
    # ★ 2026-11-04 主人實測：「license」被 Whisper 聽成「LINE程式」
    #   實際 log:「趙東尼打ls 720446的LINE程式」→ 舊詞庫全 miss，
    #   落到查告警。這裡把 LINE / 來線 / 諒程式 這類同音變體全收進來。
    r"LINE\s*(程式|程序|程式碼|城市|成式|稱式)?|"
    r"line\s*(prog|program)|來線|萊線|餵線|賴線|"
    # ★★★ 2026-11-04 13:19 主人抓到：STT 把 license 聽成「Lexus」！
    #   實測 log:“60446的Lexus” → 落到 AI 聊天，
    #   AI 自行解釋成「Lexus 車牌 60446」回「我記下了」
    r"lexus|lex\s*us|雷克薩斯|雷克萨斯|來克薩斯|立勝|力勝|"
    # ★ 2026-11-04 13:23 主人：「一直問我查告警還是查 license」
    #   實測每一次「license」都被聽成不同的詞：
    #     LINE程式 / 來程式 / Dyson / 來程式 / 高警
    #   Dyson 最想不到 —— 英文讀音 ≈ 「賴森」的同音變體。
    r"dyson|戴森|da\s*ison|來程式|來成式|賴程式|來捤式|來城市的?程式|"
    r"install\s*key|key\s*file|安裝檔)", re.I)


def _wheel_task(text):
    """回 "license" / "alarm" / None。"""
    if not text:
        return None
    t = text.strip()
    if not t:
        return None

    # 排除「東尼還沒連上」這類回報句（同 _wheel_intent 的規則）
    if any(k in t for k in ("還沒連上", "沒連上", "還在忙", "連不上", "沒回應")):
        return None

    if _RE_LICENSE_WORD.search(t):
        return "license"
    if _RE_ALARM_WORD.search(t):
        return "alarm"

    # ★★ 2026-11-04 15:02 主人實測：講「查LS720446的告警」，
    #   STT 直接聽成「要等你打ls 720446的那個」——名詞整個消失，
    #   只剩站號。這種情況靠補同音詞也救不回來。
    #   改看「動詞」：軟體只會做兩件事，查告警或打 license。
    #     含「查/看/有沒有/什麼問題」→ alarm
    #     含「打/上/安裝/灌」         → license
    #   兩個都出現才算模糊（那就反問，不猜）。
    # ★★★ 2026-11-04 18:36 主人實測抓到嚴重誤判：
    #   「明天早上七點叫我起床買早餐」→ 判成 license（因為含「上」）
    #   「晚上八點提醒我倒垃圾」      → 判成 license（「晚上」的「上」）
    #   → 接著抓不到站號 → 回「賤俾聽不清楚！請主人再說一次！」
    #   主人連講很多次預約都失敗。
    #   根因：「上」這個字撞到「早上 / 晚上 / 上午 / 下午」等時間詞。
    #   修法：
    #     ① 先判斷是不是「提醒／預約」句 → 直接放行（不歸東尼管）
    #     ② 動詞推斷前先挖掉時間詞
    #     ③ 「上」改成只認「上 <站號>」「打上」「裝上」這種真指令
    _time_words = ("今天", "明天", "後天", "昨天", "早上", "晚上", "上午",
                   "下午", "中午", "凌晨", "半夜", "今晚", "明晚", "點",
                   "分", "小時", "禮拜", "星期", "週")
    if any(k in t for k in ("提醒", "預約", "叫我", "鬧鐘", "記得")):
        return None          # 提醒類交給 reminders，不當東尼任務

    _t2 = t
    for _w in _time_words:
        _t2 = _t2.replace(_w, " ")

    _has_query = any(k in _t2 for k in (
        "查", "看", "有沒有", "有什麼", "什麼問題", "狀況", "狀態"))
    # 「上」單獨太危險（早上/晚上/上午/下午/馬上/之上…），
    # 只認「打上 / 裝上 / 安裝 / 灌 / apply / install / 打」這種明確動詞。
    _has_apply = any(k in _t2 for k in (
        "打上", "裝上", "安裝", "安装", "灌", "apply", "install", "打"))
    if _has_query and not _has_apply:
        return "alarm"
    if _has_apply and not _has_query:
        return "license"

    # 只講「東尼 + 站號」但沒說做什麼 → 不猜
    marker = any(k in t for k in ("東尼", "东尼", "東妮", "东妮", "通尼",
                                  # ★ 2026-11-04：STT 實測把「叫東尼打…」
                                  #   聽成「趙東明達ls 720446的」→ 認不出東尼
                                  "東明", "东明", "東你", "东你",
                                  "小輪", "小轮", "小倫", "小伦", "小掄"))
    if marker or ("wheel" in t.lower()):
        return None
    return None


def _wheel_intent(text):
    """偵測「叫東尼查 <機站> 告警」，回傳機站名（大寫）或 None。"""
    if not text:
        return None

    t = text.strip()
    tl = t.lower()

    # 排除「東尼還沒連上」「東尼還在忙」這類回報句
    # （先擋掉，否則「東尼連不上」會被當成要查詢）
    if any(k in t for k in ("還沒連上", "沒連上", "還在忙", "連不上", "沒回應")):
        return None

    # ★ 2026-10-29 10:38：兩種說法都收
    #   ① 有提到東尼：「東尼查 LS722122」
    #   ② 有講到告警：「查LS722122告警」「LS722122 alarm」
    #   兩者只要一個成立即可，但都必須抓得到機站代號（下面檢查）。
    marker = any(k in t for k in ("東尼", "东尼", "東妮", "东妮", "通尼",
                          # ★ 2026-11-04：STT 實測「叫東尼打」→「趙東明達」
                          "東明", "东明", "東你", "东你",
                          "小輪", "小轮", "小倫", "小伦", "小掄"))
    has_wheel = marker or ("wheel" in tl)
    has_alarm_word = bool(_RE_ALARM_WORD.search(t))
    # ★ 2026-11-04：主人要求「幫我上 LS720446 的 licence」這類
    #   沒提東尼、也沒講告警的句子也要能用。加了 license 詞就放行。
    has_license_word = bool(_RE_LICENSE_WORD.search(t))
    # ★★ 2026-11-04 15:05：STT 偶爾把名詞整個吃掉，
    #   實測「查LS720446的告警」→「要等你打ls 720446的那個」，
    #   東尼 / 告警 / license 三個字都不見，只剩站號。
    #   _wheel_task 已用動詞推斷救回任務種類，這裡的入口檢查
    #   也要跟著放行，否則照樣抓不到站號 → 還是被反問。
    # ★ 2026-11-04 18:36：提醒句不歸東尼，先排除；「上」也不再用（撞時間詞）
    if any(k in t for k in ("提醒", "預約", "叫我", "鬧鐘", "記得")):
        return None
    _t3 = t
    for _w in ("今天", "明天", "後天", "昨天", "早上", "晚上", "上午",
               "下午", "中午", "凌晨", "半夜", "今晚", "明晚", "點",
               "分", "小時", "禮拜", "星期", "週"):
        _t3 = _t3.replace(_w, " ")
    # 時間詞已挖掉，所以「打」可以放心收（不會撞「早上/晚上」）
    _verb_hint = any(k in _t3 for k in (
        "查", "看", "有沒有", "有什麼", "什麼問題", "狀況", "狀態",
        "打", "裝上", "安裝", "安装", "灌"))
    if not has_wheel and not has_alarm_word and not has_license_word \
            and not _verb_hint:
        return None

    # ★ 2026-10-29 10:50：先把「字母 空白 數字」接起來
    #   STT 會把 LS729983 聽成「iOS 729983」，中間那個空白要消掉才抓得到。
    #
    # ★ 2026-11-04：先抹掉 license / wheel 這類指令英文字。
    #   不做的話「打license LS720446」→ 空白消掉後變成
    #   licenseLS720446，貪婪的 [A-Za-z]{1,6} 會吃進 ENSELS。
    _clean = _strip_site_noise(t)
    _norm = _normalize_site_text(_clean)

    # 先用嚴格格式（2 字母 + 6~9 位數字），最不容易抓錯
    m = _RE_STRICT_SITE.search(_norm)
    if m:
        _s = (m.group(1) + m.group(2)).upper()
        if 4 <= len(_s) <= 32:
            return _fix_site_code(_s)

    m = _RE_WHEEL_SITE.search(_norm)
    if not m:
        # ★ 2026-10-29 11:12：保底 —— 實測 STT 也會斷成「ls7 29983」，
        #   連數字中間都插空白。整句壓縮後再抓一次。
        m = _RE_WHEEL_SITE.search(_squash_alnum(_clean))
    if not m:
        return None

    site = m.group(1).upper().replace(" ", "")
    if not (4 <= len(site) <= 32):
        return None
    # ★ 2026-10-29 10:38：必須混有數字，否則 "ALARM" / "ALT" 會被當成機站
    if not any(c.isdigit() for c in site):
        return None
    # ★ 2026-10-29 10:50：修掉 iOS / LAS 這類誤聽前綴
    return _fix_site_code(site)


def _wheel_intent_loose(text):
    """STT 把前綴整個吃掉時的補救（LS729983 → 729983）。

    ★ 只在完全抓不到代號時才走這裡，而且必須：
      ① 有「東尼」或「告警」關鍵字
      ② 句中有 6~9 位連續數字
      ③ 對得上 sites.json 裡的已知機站
    三項都成立才採用，否則回 None（寧可不動作，也不亂查一台不存在的站）。
    """
    if not text:
        return None
    t = text.strip()
    if any(k in t for k in ("還沒連上", "沒連上", "還在忙", "連不上", "沒回應")):
        return None

    marker = any(k in t for k in ("東尼", "东尼", "東妮", "东妮", "通尼",
                          # ★ 2026-11-04：STT 實測「叫東尼打」→「趙東明達」
                          "東明", "东明", "東你", "东你",
                          "小輪", "小轮", "小倫", "小伦", "小掄"))
    # ★ 2026-11-04：license 詞也算（同 _wheel_intent）
    if not (marker or ("wheel" in t.lower())
            or bool(_RE_ALARM_WORD.search(t))
            or bool(_RE_LICENSE_WORD.search(t))):
        return None

    flat = re.sub(r"\s+", "", t)
    nums = re.findall(r"(?<!\d)(\d{6,9})(?!\d)", flat)
    for n in nums:
        site, why = _match_known_site(n)
        if site:
            print("  -> 機站補救：%s 對到 %s（%s）" % (n, site, why))
            return site
    return None


# ============================================================
#  ★ 2026-10-29 15:32：第二條路由（Jarvis 不在時）
#
#  架構：
#      第一條：Jarvis ─ESP-NOW→ 東尼 ─USB→ 公司電腦 → AMOS
#      第二條：bridge ─HTTP/內網→ 公司電腦 → AMOS   ← 跳過 Jarvis 與東尼
#
#  用途：主人把 Jarvis 帶回家、ESP-NOW 斷線時，仍然可以查告警。
# ============================================================
_WHEEL_EXEC = {"ip": "", "port": 0, "ts": 0.0, "last_err": ""}
_WHEEL_EXEC_TTL = 24 * 3600          # 登記 24 小時內有效


_EXEC_FILE = os.path.join(ROOT, "wheel_exec.json")


def _exec_save():
    """★ 2026-10-29 15:33：登記要撐過 bridge 重啟。

    早上為了套補丁重啟了七八次，每次登記都消失，
    實際使用時會變成「明明公司電腦開著，卻說沒登記」。
    """
    try:
        io.open(_EXEC_FILE, "w", encoding="utf-8").write(
            json.dumps({"ip": _WHEEL_EXEC["ip"],
                        "port": _WHEEL_EXEC["port"],
                        "ts": _WHEEL_EXEC["ts"]},
                       ensure_ascii=False, indent=2))
    except Exception as e:
        print("  !! [exec] 存登記失敗:", repr(e)[:80])


def _exec_load():
    """啟動時把上次的登記讀回來（過期就丟）。"""
    try:
        d = json.load(io.open(_EXEC_FILE, encoding="utf-8"))
        ip = (d.get("ip") or "").strip()
        port = int(d.get("port") or 0)
        ts = float(d.get("ts") or 0)
        if ip and port and (time.time() - ts < _WHEEL_EXEC_TTL):
            _WHEEL_EXEC["ip"] = ip
            _WHEEL_EXEC["port"] = port
            _WHEEL_EXEC["ts"] = ts
            print("  [exec] 已載回上次登記：%s:%d（%.0f 分鐘前）"
                  % (ip, port, (time.time() - ts) / 60.0))
        else:
            print("  [exec] 上次登記已過期或不存在")
    except FileNotFoundError:
        pass
    except Exception as e:
        print("  !! [exec] 讀登記失敗:", repr(e)[:80])


def _exec_set(ip, port):
    _WHEEL_EXEC["ip"] = (ip or "").strip()
    _WHEEL_EXEC["port"] = int(port or 0)
    _WHEEL_EXEC["ts"] = time.time()
    _WHEEL_EXEC["last_err"] = ""
    print("  [exec] 公司電腦直接查詢位址 → %s:%d"
          % (_WHEEL_EXEC["ip"], _WHEEL_EXEC["port"]))
    _exec_save()


def _exec_alive():
    d = _WHEEL_EXEC
    return (bool(d["ip"]) and bool(d["port"])
            and (time.time() - d["ts"] < _WHEEL_EXEC_TTL))


# ★ 2026-10-29 15:55：東尼的 MAC（用來從 ARP 找它現在的 IP）
_WHEEL_MAC = "3c-e9-0e-86-68-98"


def _wheel_find_ip():
    """從 ARP 表找出東尼現在的 IP（DHCP 會換，不能寫死）。"""
    try:
        import subprocess
        out = subprocess.run(["arp", "-a"], capture_output=True,
                             timeout=12, text=True, errors="replace").stdout
        for ln in (out or "").splitlines():
            if _WHEEL_MAC in ln.lower().replace(":", "-"):
                parts = ln.split()
                if parts and parts[0].count(".") == 3:
                    return parts[0]
    except Exception as e:
        print("  !! [wheel] 查 ARP 失敗:", repr(e)[:80])
    return ""


def _wheel_target():
    """回 (ip, port) 或 ("", 0)。優先手動登記，其次 ARP 自動找。"""
    if _exec_alive():
        return _WHEEL_EXEC["ip"], _WHEEL_EXEC["port"]
    ip = _wheel_find_ip()
    port = _WHEEL_EXEC["port"] or 8788
    return ip, port


def _license_call(site, dry_run=False, timeout=900):
    """叫公司電腦跑 license 流程。回 (ok, dict)。一律不丟例外。

    ★ 這條走的是東尼的 HTTP（跟 /check 同一條），不是 registry 那條。
      為什麼要 900 秒：license 九步裡有 FTP 上傳、兩段 sftp/ssh、
      LT ALL（可能幾分鐘）、installKeyFile、invl。
      /check 只要 240 秒，license 不夠。
    """
    ip, port = _wheel_target()
    if not ip or not port:
        return False, {"error": "找不到東尼（ARP 沒有 " + _WHEEL_MAC + "）"}

    q = "site=%s" % urllib.parse.quote(site)
    if dry_run:
        q += "&dry=1"
    url = "http://%s:%d/license?%s" % (ip, port, q)
    t0 = time.time()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
        j = json.loads(body)
    except Exception as e:
        msg = "%r" % (e,)
        _WHEEL_EXEC["last_err"] = msg[:200]
        print("  !! [license] 打東尼 %s:%d 失敗: %s" % (ip, port, msg[:140]))
        return False, {"error": "東尼沒有回應（%s:%d）" % (ip, port),
                       "detail": msg[:200]}

    ms = int((time.time() - t0) * 1000)
    if not j.get("ok"):
        err = (j.get("err") or "").strip() or "公司電腦回報失敗"
        print("  !! [license] %s 失敗: %s" % (site, err))
        return False, {"error": err, "site": site, "ms": ms}

    b64 = j.get("b64") or ""
    log_txt = ""
    if b64:
        try:
            log_txt = base64.b64decode(b64).decode("utf-8", "replace")
        except Exception as e:
            print("  !! [license] base64 解碼失敗:", repr(e)[:80])

    print("  [license] %s 完成 %dms  len=%d  trunc=%s"
          % (site, ms, len(log_txt), j.get("trunc")))
    return True, {"ok": True, "site": site, "ms": ms,
                  "raw": log_txt, "raw_len": len(log_txt),
                  "trunc": bool(j.get("trunc"))}


def _screenshot_call(width=1280, quality=60, timeout=60):
    """叫公司電腦截圖。回 (ok, dict)。一律不丟例外。

    ★ 2026-12-30 新增（雙向確認）：比照 _license_call 走東尼 HTTP 第二路由，
      目標是公司電腦執行端 wheel_httpd 的 /screenshot。
      注意：若 _wheel_target 指到的是東尼 ESP32 本體（ARP 找到的），
      韌體還沒有 /screenshot 路由，會回 404 —— 要先確認執行端已登記
      （/wheel_exec 看 ip 是不是公司電腦）或幫韌體加路由。
    """
    ip, port = _wheel_target()
    if not ip or not port:
        return False, {"error": "找不到東尼（ARP 沒有 " + _WHEEL_MAC + "）"}

    url = "http://%s:%d/screenshot?w=%d&q=%d" % (ip, port, width, quality)
    t0 = time.time()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
        j = json.loads(body)
    except Exception as e:
        msg = "%r" % (e,)
        _WHEEL_EXEC["last_err"] = msg[:200]
        print("  !! [screenshot] 打東尼 %s:%d 失敗: %s" % (ip, port, msg[:140]))
        return False, {"error": "東尼沒有回應（%s:%d）" % (ip, port),
                       "detail": msg[:200]}

    ms = int((time.time() - t0) * 1000)
    if not j.get("ok"):
        err = (j.get("error") or "").strip() or "公司電腦截圖失敗"
        return False, {"error": err, "ms": ms}
    j["ms"] = ms
    print("  [screenshot] %dx%d %d bytes %dms"
          % (j.get("w", 0), j.get("h", 0), j.get("bytes", 0), ms))
    return True, j


def _license_say(site, j):
    """把 license 執行結果轉成一句話（Jarvis 會唸這句）。"""
    raw = (j.get("raw") or "")
    if not raw:
        if j.get("dry_run"):
            return "報告，%s 的 license 流程檢查完成" % site
        return "報告，%s 的 license 沒有回報結果" % site

    # 先抓程式寫的結構化欄位（這樣最準，不靠猜）
    def _field(name):
        m = re.search(r"^\s*%s\s*:\s*(.+)$" % re.escape(name), raw, re.M)
        return m.group(1).strip() if m else ""

    state = _field("LicenseState")
    fp = _field("FingerPrint")
    result = _field("結果")
    dry = "DRY-RUN" in raw

    if dry:
        return ("報告，%s 的 license 流程檢查完成，檔案都在，"
                "還沒有真的安裝。" % site)

    if result == "成功" or state.upper() == "NORMAL":
        s = "報告，%s 的 license 裝好了" % site
        if state:
            s += "，狀態 %s" % state
        if fp:
            s += "，指紋 %s" % fp
        s += "。cell 沒動。"
        return s

    if state:
        return ("報告，%s 的 license 沒裝成功，狀態是 %s。"
                "詳細要看紀錄。" % (site, state))
    return "報告，%s 的 license 執行失敗，詳細要看紀錄。" % site


def _license_log_to_speech(site, log_txt):
    """把「license 執行報告」的文字轉成一句話給 Jarvis 唸。

    ★ 2026-11-04 14:40 新增。為什麼需要：
      板子把 license 報告也用 /wheel_log 送上來，而那個端點原本只認
      AMOS 告警格式。結果 license 明明成功，卻被 parse_alarms 判成
      status=unknown，唸出「查詢沒有正常完成，看不到告警資料」。
      這裡直接從報告文字抓結論，完全不碰告警邏輯。
    """
    raw = log_txt or ""

    def _field(name):
        m = re.search(r"^\s*%s\s*[:：]\s*(.+)$" % re.escape(name), raw, re.M)
        return m.group(1).strip() if m else ""

    result = _field("結果")
    state = _field("LicenseState")
    fp = _field("FingerPrint")

    # InstallationTime 是成功的關鍵（主人指定：加 8 小時看是否幾分鐘內）
    inst = ""
    m = re.search(r"InstallationTime=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})",
                  raw)
    if m:
        inst = m.group(1)
    if not inst:
        m = re.search(r"InstallationTime\s*[:：]\s*(\d{4}-\d{2}-\d{2}"
                      r"[ T]\d{2}:\d{2}:\d{2})", raw)
        if m:
            inst = m.group(1)

    # 卡在哪一步
    #   ★ 2026-11-04 14:45 實測兩次都抓錯：
    #     - 取第一個 → 講「卡在 FTP」，實際早就過了
    #     - 取最後一個 → 講「卡在 st cell」，但那是失敗後才跑的收尾步驟
    #   正解：找「出錯的位置」，再取它之前的最後一個步驟。
    step = ""
    marks = ["讀不到", "沒有出現", "被拒", "LICENSE_FAIL", "沒有正常完成",
             "解析失敗", " = ? "]
    body = raw
    i = raw.find("步驟記錄")
    if i > 0:
        body = raw[i:]
    err_pos = -1
    for mk in marks:
        p2 = body.find(mk)
        if p2 >= 0 and (err_pos < 0 or p2 < err_pos):
            err_pos = p2
    steps = [(mm.start(), mm.group(2).strip())
             for mm in re.finditer(r"\[(\d+)%\]\s*([^\n]+)", body)]
    if steps:
        if err_pos >= 0:
            before = [s for pos, s in steps if pos <= err_pos]
            step = before[-1] if before else steps[0][1]
        else:
            step = steps[-1][1]

    # 失敗原因（報告最後常有一行 ERR）
    why = ""
    m = re.search(r"(?:LICENSE_FAIL|ERR)\s*([^\n]{0,60})", raw)
    if m:
        why = m.group(1).strip()

    if "DRY-RUN" in raw:
        return ("報告，%s 的 license 流程檢查完成，檔案都在，還沒有真的安裝。"
                % site)

    ok = (result == "成功") or (state.upper() == "NORMAL")
    if ok:
        s = "報告，%s 的 license 裝好了" % site
        if inst:
            s += "，安裝時間 %s" % inst
        if state:
            s += "，狀態 %s" % state
        s += "。"
        return s

    # 沒成功：講清楚卡在哪，不要含糊
    s = "報告，%s 的 license 沒裝成功" % site
    if step:
        s += "，卡在%s" % step
    if why:
        s += "，%s" % why
    s += "。詳細要看紀錄。"
    return s


def _exec_call(site, timeout=240, want_raw=True):
    """打東尼的 /check，回傳 (ok, dict)。一律不丟例外。

    ★ 打的是「東尼」，不是公司電腦 —— 公司電腦在另一個網路，
      只有東尼這條 USB 才到得了。
    """
    ip, port = _wheel_target()
    if not ip or not port:
        return False, {"error": "找不到東尼（ARP 沒有 " + _WHEEL_MAC + "）"}

    url = "http://%s:%d/check?site=%s" % (ip, port, urllib.parse.quote(site))
    t0 = time.time()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
        j = json.loads(body)
    except Exception as e:
        msg = "%r" % (e,)
        _WHEEL_EXEC["last_err"] = msg[:200]
        print("  !! [wheel] 打東尼 %s:%d 失敗: %s" % (ip, port, msg[:140]))
        return False, {"error": "東尼沒有回應（%s:%d）" % (ip, port),
                       "detail": msg[:200]}

    ms = int((time.time() - t0) * 1000)

    if not j.get("ok"):
        err = (j.get("err") or "").strip() or "東尼回報失敗"
        print("  !! [wheel] %s 失敗: %s" % (site, err))
        return False, {"error": err, "site": site, "ms": ms}

    # ★ 東尼回的是 base64 的 LOG → 解碼成文字再分析
    b64 = j.get("b64") or ""
    log_txt = ""
    if b64:
        try:
            log_txt = base64.b64decode(b64).decode("utf-8", "replace")
        except Exception as e:
            print("  !! [wheel] base64 解碼失敗:", repr(e)[:80])

    print("  [wheel] %s 完成 %dms  len=%d  trunc=%s"
          % (site, ms, len(log_txt), j.get("trunc")))

    out = {"ok": True, "site": site, "ms": ms,
           "log_txt": log_txt, "trunc": bool(j.get("trunc")),
           "raw_len": len(log_txt)}

    # 本機解析，拿到確定的事實（跟第一條路由共用同一套）
    try:
        import wheel_parse as _wp
        p = _wp.parse_alarms(log_txt)
        out.update({"total": p.get("total", 0),
                    "critical": p.get("critical", 0),
                    "major": p.get("major", 0),
                    "minor": p.get("minor", 0),
                    "status": p.get("status", "ok"),
                    "say": _wp.build_speech(site, p)})
    except Exception as e:
        print("  !! [wheel] wheel_parse 失敗:", repr(e)[:100])
        out.update({"total": 0, "status": "unknown",
                    "say": "報告，%s 的查詢沒有正常完成" % site})

    return True, out


def _exec_say(site, j):
    """把結果轉成一句話。_exec_call 已用 wheel_parse 組好就直接用。"""
    if j.get("say"):
        return j["say"]
    try:
        import wheel_parse as _wp
        parsed = {"alarms": [], "total": j.get("total", 0),
                  "critical": j.get("critical", 0),
                  "major": j.get("major", 0),
                  "minor": j.get("minor", 0),
                  "status": j.get("status", "ok")}
        return _wp.build_speech(site, parsed)
    except Exception:
        return "報告，%s 有 %d 個告警" % (site, j.get("total", 0))


def _radio_intent(text):
    """回 True=播 / False=停 / None=不是電台意圖"""
    s = (text or "").replace(" ", "")
    if not s:
        return None
    for k in _RADIO_ID_KEYS:      # 先排除「聽歌辨識」
        if k in s:
            return None
    for k in _RADIO_OFF_WORDS:    # 先判停，再判播
        if k in s:
            return False
    for pat in _RADIO_ON_PATTERNS:   # ★ 正則片語（吃自然說法）
        if re.search(pat, s):
            return True
    return None

# ---- 語音指令判斷 ----
CAPTURE_WORDS = ["拍照", "看一下", "看看", "這是什麼", "這是甚麼", "拍個", "拍張",
                 "拍一下", "鏡頭", "前面", "眼前", "辨識", "猜猜",
                 "拍一張", "拍張照", "照片", "照一張", "照張相", "拍相片",
                 "來一張", "給我看", "看一下這裡", "拍給我看",
                 "照相", "拍照片", "照個相", "拍相"]

# ★ 2026-10-17 二次修正：主人說「幫我拍一張照片」竟然回「我沒有相機」
#   根因1：原本只有「拍張/拍個/拍一下」，沒有「拍一張」這種講法
#   根因2：STT 把「照」聽成「找」（實測：幫我照一張 → 幫我找一張）
#   → 補字串 + regex 兕底 + 同音字容忍
import re as _re

# 同音字誤聽：[被誤聽] + 拍照量詞/名詞
#   注意：只認「找一張/找張照/找相片」這種拍照語型，
#         「找一下/找資料」不納入，避免把查資料誤當拍照
_HOMO_SHOT = _re.compile(r"[找招兆爪]\s*(一張|張照|張照|照|相片|照片|個照)")
_HOMO_PAI = _re.compile(r"[排白百牌]\s*(一張|張照|照|相片|照片)")


def is_capture_intent(text: str) -> bool:
    t = (text or "").replace(" ", "")
    if not t:
        return False
    # 先撇除明顯不是拍照的（錄影/錄音自有一套）
    if any(w in t for w in ("錄影", "錄音", "錄一段")):
        return False
    # ★ 2026-10-25 15:12：聽歌/測噪音也不是拍照
    #   實測「這是什麼歌」被 STT 截成「這是什麼」→ 命中「這是什麼」→ 跑去拍照
    if any(w in t for w in ("什麼歌", "哪首歌", "哪一首歌", "誰的歌",
                            "猜歌", "辨識歌曲", "這首歌")):
        return False
    if any(w in t for w in ("噪音", "底噪", "環境音", "背景音",
                            "多吵", "吵不吵", "分貝")):
        return False
    # ★ 2026-10-19：排除問句型，避免把「分析…為什麼…」當成拍照
    #   實測 11:05 主人問「分析一下今天國際2327為什麼封牌」
    #   → CAPTURE_WORDS 含「分析」→ 誤判為拍照 → 回「我看不到，請再試一次」
    #   規則：有問句/分析意圖、且沒有真正拍照詞 → 不是拍照
    _ANALYZE_WORDS = ("為什麼", "為何", "怎麼", "如何", "原因", "分析",
                      "解釋", "說明", "看法", "崩盤", "崩", "跌停", "漲停")
    _PHOTO_STRONG = ("拍照", "拍張", "拍個", "拍一張", "拍一下", "拍照片",
                     "拍相片", "照一張", "照個相", "照相", "相片", "照片",
                     "鏡頭", "拍給我看")
    if any(w in t for w in _ANALYZE_WORDS) and not any(w in t for w in _PHOTO_STRONG):
        return False
    if any(w in t for w in CAPTURE_WORDS):
        return True
    # 同音字容忍（照→找、拍→排 等 STT 常見誤聽）
    if _HOMO_SHOT.search(t) or _HOMO_PAI.search(t):
        return True
    # 兕底：含「拍」或「照」且含照片/相片/圖等字
    if ("拍" in t or "照" in t or "鏡頭" in t):
        if any(w in t for w in ("照片", "相片", "圖", "一張", "張照", "看看", "一下")):
            return True
    return False


# ★ 2026-10-17：純拍照指令不可原樣丟給看圖模型
#   實測 20:01 使用者說「幫我拍照」→ 整句被當成「問題」送進 vision
#   → 模型回「很抱歉，我無法幫你拍照…」共 424 字（唸了 18 秒）
#   修法：先剝掉「幫我／請／你」等祈使詞，若剩下的就是拍照動作
#   本身（拍照／看一下／拍張…），改用預設描述問題。
_PURE_CAPTURE = ["拍照", "拍一張", "拍一張照", "拍個照", "拍拍", "來一張",
                 "拍張照", "照一張", "照張相", "拍張相", "看看", "看一下",
                 "給我看", "看一下這裡", "鏡頭看一下"]

# ★ 2026-10-18：純拍照判定漏了幾個口語說法
#   實測漏掉：「照相」「拍一下」「照個相」「拍照片」「幫我照相」
#   → 整句被當成問題送進 vision → 開始描述照片
#   修法：整句只有拍照意圖、且不含疑問詞 → 視為純拍照
_QUESTION_WORDS = ("什麼", "甚麼", "多少", "幾個", "幾點", "哪", "嗎", "呢",
                   "如何", "怎麼", "為何", "為什麼", "是否", "有沒有", "誰", "幾")


def sanitize_question(q: str) -> str:
    """把語音指令後面的「問題」清乾淨，避免模型誤解成要它去拍照。"""
    t = (q or "").strip()
    if not t:
        return DEFAULT_Q

    # ★★★ 2026-10-25 14:30 修正（主人實測抓到，重要）
    #
    #  主人：「幫我看看這個化石是真的還假的」
    #  舊程式：is_capture_intent=True，且沒有任何「問句關鍵詞」
    #          → 判定為純拍照 → 拍完只回「拍好了」，【完全不分析】
    #
    #  主人要的是：它用板子的鏡頭看，看不清也要給「該看哪裡」的建議。
    #  所以「帶有分析/判断意圖」的句子，必須保留問題、送去 vision。
    _ANALYZE_WORDS = (
        "真", "假", "真的", "假的", "真偽", "真假", "仿", "偽",
        "値", "值錢", "價格", "多少錢", "行情", "貴不貴",
        "幾歲", "年紀", "多大", "多年輕",
        "判斷", "鑑定", "鑑別", "鉴定", "分辨", "分得出",
        "建議", "推荐", "推薦", "注意", "看哪", "哪裡要", "要看什麼",
        "好不好", "行不行", "行嗎", "可以嗎", "適合", "選択",
        "品質", "品相", "保存", "破損", "裂", "修復",
        "是什麼", "哪一種", "類別", "品種",
    )
    _is_analysis = any(w in t for w in _ANALYZE_WORDS)

    # 去掉祈使前綴
    for p in ("幫我", "幫", "請你", "請", "你可以", "你", "麻煩", "麻煩你",
              "我看看", "我看一下", "我看", "你看", "看一下", "看看"):
        while t.startswith(p):
            t = t[len(p):].strip()
    t = t.strip(" ，,。.!！?？")

    # ★ 分析類問題：即使開頭是「看看」也要保留（優先於後面的純拍照判定）
    if _is_analysis:
        # 「看看」「看一下」這些開頭字抽掉，留下真正的問題
        for w in ("看看", "看一下", "看一看", "看個", "看一下下"):
            if t.startswith(w):
                t = t[len(w):].strip()
        t = t.strip(" ，,。.!！?？")
        if t:
            return t
        return q.strip()

    # 剩下的是純拍照動作 → 用預設描述
    if not t or t in _PURE_CAPTURE:
        return DEFAULT_Q
    # 同音字誤聽版（幫我找一張 → 照一張）也算純拍照
    if _HOMO_SHOT.fullmatch(t) or _HOMO_PAI.fullmatch(t) or \
       _HOMO_SHOT.match(t) or _HOMO_PAI.match(t):
        return DEFAULT_Q
    if len(t) <= 6 and any(w in t for w in ("拍照", "拍張", "拍個", "看看",
                                             "一張", "照片", "相片")):
        return DEFAULT_Q
    # ★ 2026-10-18：整句只是拍照意圖、且沒有疑問詞 → 純拍照
    #   修「照相」「拍一下」「照個相」「拍照片」被送去描述的問題
    if is_capture_intent(t) and not any(w in t for w in _QUESTION_WORDS):
        return DEFAULT_Q
    # 「這是什麼」「前面有什麼」這種本來就是問題 → 保留
    return t if t else q.strip()


def local_datetime_answer(text: str):
    """日期/時間問題直接用本機時鐘回答，不經 AI（保證正確、不會空白）。"""
    t = text.replace(" ", "")
    # 相對日期：明天/後天/昨天/前天
    off, label = 0, "今天"
    if "明天" in t or "明日" in t:
        off, label = 1, "明天"
    elif "後天" in t or "后天" in t:
        off, label = 2, "後天"
    elif "大後天" in t:
        off, label = 3, "大後天"
    elif "昨天" in t or "昨日" in t:
        off, label = -1, "昨天"
    elif "前天" in t:
        off, label = -2, "前天"

    lt  = time.localtime(time.time() + off * 86400)
    ymd = time.strftime("%Y年%m月%d日", lt)
    wd  = "一二三四五六日"[lt.tm_wday]
    hm  = time.strftime("%H點%M分", time.localtime())

    ask_date = any(k in t for k in ("幾月幾號", "幾月幾日", "今天日期", "今天幾號",
                                    "什麼日期", "日期是", "今天是幾", "幾年幾月",
                                    "幾號", "幾月"))
    ask_week = any(k in t for k in ("星期幾", "禮拜幾", "周幾", "週幾"))
    ask_time = any(k in t for k in ("幾點", "什麼時間", "現在時間", "現在幾"))

    if ask_date or ask_week:
        return label + "是" + ymd + "，星期" + wd + "。"
    if ask_time:
        return "現在是" + hm + "。"
    return None


# ---- 喚醒詞（要喊名字才會理你）----
# 注意：STT（Google）對罕見字「珠珢」辨識不佳，實測常聽成「輸匏」等，
#       因此除了別名清單，還加上「拼音模糊比對」：只要發音對就算喚醒。
DEFAULT_WAKES = ["珠珢", "豬豬", "小豬", "小助手", "助手", "小幫手", "幫手", "防走",
                 "小幫", "幫幫", "小巴士", "小巴", "巴士",
                 "哈囉", "小愛", "小白"]
WAKES         = CFG.get("wake_words") or DEFAULT_WAKES
FOLLOWUP_SEC  = int(CFG.get("followup_seconds", 25))
NEARFIELD_ACCEPT = bool(CFG.get("nearfield_accept", True))
NEARFIELD_RMS    = int(CFG.get("nearfield_rms", 6000))
LAST_WAKE     = {}          # client ip -> 最後一次被喚醒的時間


def _py_offsets(t: str):
    """回傳 [(char_index, py_start, py_end), ...] 與總拼音長度。
       讓拼音命中位置能精準換算回字元位置。"""
    try:
        from pypinyin import lazy_pinyin
    except Exception:
        return None, 0
    offs = []
    pos = 0
    for i, ch in enumerate(t):
        py = "".join(lazy_pinyin(ch))
        offs.append((i, pos, pos + len(py)))
        pos += len(py)
    return offs, pos


def _py_span_to_chars(t: str, i0: int, i1: int):
    """拼音區間 [i0,i1) -> 對應字元區間 (ci, cend)"""
    offs, tot = _py_offsets(t)
    if not offs:
        ratio = len(t) / max(1, tot)
        return int(i0 * ratio), int(i1 * ratio)
    ci = cend = len(t)
    for idx, ps, pe in offs:
        if pe > i0 and ci == len(t):
            ci = idx
        if pe >= i1:
            cend = idx + 1
            break
    return ci, cend


def _pinyin(s: str) -> str:
    """取拼音（無聲調），失敗則回傳原字串"""
    try:
        from pypinyin import lazy_pinyin
        return " ".join(lazy_pinyin(s))
    except Exception:
        return s


# 預先算好各喚醒詞的拼音
_WAKE_PY = {w: _pinyin(w).replace(" ", "") for w in WAKES}


def strip_wake(text: str):
    """找到喚醒詞 -> (True, 剩下的指令)；否則 (False, 原文)
       比對順序：①完全包含 ②拼音包含（容錯同音字）"""
    t = (text or "").replace(" ", "").strip()
    if not t:
        return False, t

    # ① 直接包含
    for w in WAKES:
        i = t.find(w)
        if i >= 0:
            rest = (t[:i] + t[i + len(w):]).strip("，,。.!！?？、")
            return True, rest

    # ② 拼音比對：把整句轉拼音後找喚醒詞的拼音（逐字精準對位）
    tpy = _pinyin(t).replace(" ", "")
    for w, wpy in _WAKE_PY.items():
        i = tpy.find(wpy)
        if i >= 0:
            ci, cend = _py_span_to_chars(t, i, i + len(wpy))
            rest = (t[:ci] + t[cend:]).strip("，,。.!！?？、")
            return True, rest

    # ③ 開頭模糊：STT 常把小幫手聽成小巴士/小八/小幫…，
    #    只要開頭拼音接近就視為有喊（命令照原文送 AI）
    _PREFIX_KEYS = ["xiaobangshou", "xiaobangsho", "xiaobangshe",
                    "xiaobang", "xiaoban", "xiaoba", "bangshou", "bangsho"]
    for k in _PREFIX_KEYS:
        if tpy.startswith(k):
            ci, cend = _py_span_to_chars(t, 0, len(k))
            rest = t[max(0, cend):].strip("，,。.!！?？、")
            return True, rest
    for k in ("xiaobangshou", "bangshou", "xiaobang"):
        i = tpy.find(k)
        if i >= 0:
            ci, cend = _py_span_to_chars(t, i, i + len(k))
            rest = (t[:ci] + t[cend:]).strip("，,。.!！?？、")
            return True, rest

    return False, t


# ============================================================
#  「聽」的待處理狀態  ★ 2026-10-25 15:00 新增
#  原因：主人說「這是什麼歌」之後，板子要先錄音，錄完 /rec 才知道要做什麼。
#       知道一次指令會晚一回合，用一個帶 TTL 的小檔案記著。
# ============================================================
LISTEN_STATE = os.path.join(ROOT, "listen_state.json")


def _set_listen_pending(mode: str, ttl: int = 180):
    try:
        with open(LISTEN_STATE, "w", encoding="utf-8") as f:
            json.dump({"mode": mode, "exp": time.time() + ttl}, f)
    except Exception as e:
        print("  !! set listen pending:", repr(e)[:90])


def _take_listen_pending(mode: str = None) -> bool:
    """取走待處理狀態（取完就清掉）。過期視同沒有。"""
    try:
        with open(LISTEN_STATE, encoding="utf-8") as f:
            d = json.load(f) or {}
    except Exception:
        return False
    try:
        os.remove(LISTEN_STATE)
    except Exception:
        pass
    if float(d.get("exp", 0)) < time.time():
        return False
    if mode and d.get("mode") != mode:
        return False
    return True


# ★★★ 2026-11-04 13:23 主人：「一直問我查告警還是查 license，
#   我都有說要打 license」
#
#   原因：反問「要查 X 的告警，還是打 license？」之後，
#   主人只回「打 license」—— 這句話沒站號
#   → 判斷出 license 但抓不到站 → 又反問「要哪一個站台」
#   → 主人再講一次「打 license」→ 又反問…… 無限循環。
#
#   修法：反問時把那個站號記下來（ttl 2 分鐘），
#   下一句只要認出是 license / 告警，就沿用剛才的站號。
WHEEL_PENDING = os.path.join(ROOT, "wheel_pending.json")


# ★ 2026-11-04 15:00 主人指定：東尼判斷不出「打 license 還是查告警」時的固定回覆。
#   主人原話（照抄）：「若是判斷不出就回復：賤俾聽不清楚 ! 請主人再說一次!」
_WHEEL_UNSURE = "賤俾聽不清楚！請主人再說一次！"


def _set_wheel_pending(site: str, task: str = "", ttl: int = 120):
    try:
        with open(WHEEL_PENDING, "w", encoding="utf-8") as f:
            json.dump({"site": site, "task": task,
                       "exp": time.time() + ttl}, f)
    except Exception as e:
        print("  !! set wheel pending:", repr(e)[:90])


def _take_wheel_pending():
    """取走待處理站號（取完就清）。回 (site, task)，沒有就 ("", "")。"""
    try:
        with open(WHEEL_PENDING, encoding="utf-8") as f:
            d = json.load(f) or {}
    except Exception:
        return "", ""
    try:
        os.remove(WHEEL_PENDING)
    except Exception:
        pass
    if float(d.get("exp", 0)) < time.time():
        return "", ""
    return d.get("site", "") or "", d.get("task", "") or ""


# ★★★ 2026-11-04 13:32：bridge 自己背景執行 license。
#   為什麼不叫板子做：Jarvis 韌體沒有 wheel_license 這支 action，
#   而且它的 app 分區只剩 117KB（3%），不值得為此重燒。
#   結果用 extras.queue_say 排進提醒佇列，Jarvis 下次輪詢就會唸。
def _start_license_bg(site, dry_run=False):
    def _worker():
        try:
            ok, j = _license_call(site, dry_run=dry_run, timeout=900)
            if not ok:
                msg = "報告，%s 的 license 沒成功：%s" % (site, j.get("error"))
                print("  [license-bg] %s 失敗：%s" % (site, j.get("error")))
            else:
                say = _license_say(site, j)
                msg = say
                print("  [license-bg] %s → %s" % (site, say))
            try:
                extras.queue_say(msg)
                print("  [license-bg] 已排入提醒佇列")
            except Exception as _e:
                print("  !! [license-bg] queue_say 失敗:", repr(_e)[:80])
        except Exception as _e:
            print("  !! [license-bg] 例外:", repr(_e)[:120])

    threading.Thread(target=_worker, daemon=True).start()


def tg_send_text(text: str) -> bool:
    """傳純文字到主人的 Telegram（聽歌結果等即時回報用）。"""
    try:
        tok = _tg_token()
        if not tok:
            return False
        body = json.dumps({"chat_id": TG_CHAT_ID, "text": text},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            "https://api.telegram.org/bot" + tok + "/sendMessage",
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"})
        urllib.request.urlopen(req, timeout=15)
        return True
    except Exception as e:
        print("  !! tg_send_text:", repr(e)[:110])
        return False


def pcm_to_wav(pcm: bytes, rate: int = 16000, ch: int = 1, bits: int = 16) -> bytes:
    """把原始 PCM 包成 WAV"""
    ba = ch * (bits // 8)
    hdr = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
    hdr += struct.pack("<IHHIIHH", 16, 1, ch, rate, rate * ba, ba, bits)
    hdr += b"data" + struct.pack("<I", len(pcm))
    return hdr + pcm


def rgb565_to_image(buf: bytes, w: int, h: int) -> Image.Image:
    """ESP32 小端 RGB565 → PIL RGB"""
    if len(buf) < w * h * 2:
        raise ValueError(f"buffer too small: {len(buf)} < {w*h*2}")
    img = Image.frombytes("RGB", (w, h), buf, "raw", "BGR;16")
    return img


def _pick_text(data: dict) -> str:
    """從 API 回應取答案。推理模型可能把 token 全花在 reasoning_content，
       此時 content 為空 -> 退而取 reasoning 的『最後一段』當答案。"""
    try:
        ch = data["choices"][0]
        msg = ch.get("message") or {}
        txt = (msg.get("content") or "").strip()
        if txt:
            return txt
        rc = (msg.get("reasoning_content") or "").strip()
        if rc:
            import re as _re
            # 取最後一個完整句子（通常結論在最後）
            parts = [p.strip() for p in _re.split(r"[。！？\n]", rc) if p.strip()]
            if parts:
                return parts[-1][:120]
    except Exception:
        pass
    return ""


# ============================================================
#  Provider 化（★ 2026-10-23 17:10）
#
#  主人要求：Groq 當主要、DeepSeek 當第 2、額度用完自動切換並通知。
#
#  ★ 為什麼看圖一定留在 DeepSeek：
#    Groq 目前 11 個模型裡沒有【任何看圖模型】
#    （allam / orpheus / prompt-guard / gpt-oss / qwen / whisper），
#    所以 call_vision() 固定走 vision_provider，不參與切換。
# ============================================================
# ★ 2026-10-23 17:15：Groq 走 Cloudflare，會擋掉 Python 預設 UA
#   （實測回 HTTP 403 error code: 1010）。加一般瀏覽器 UA 就正常。
HTTP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

def _mk_prov(d):
    if not isinstance(d, dict):
        return None
    p = {"name": d.get("name") or "?",
         "base": (d.get("api_base") or "").rstrip("/"),
         "key": d.get("api_key") or "",
         "model": d.get("text_model") or d.get("vision_model") or ""}
    if not (p["base"] and p["key"] and p["model"]):
        return None
    return p


PROV_TEXT = _mk_prov(CFG.get("text_provider"))
PROV_FB   = _mk_prov(CFG.get("text_fallback"))
PROV_VIS  = _mk_prov(CFG.get("vision_provider"))
if PROV_TEXT is None:      # 舊格式：向下相容
    PROV_TEXT = {"name": "primary", "base": API_BASE, "key": API_KEY, "model": TEXT}
if PROV_VIS is None:
    PROV_VIS = {"name": "primary", "base": API_BASE, "key": API_KEY, "model": VISION}

_prov_state = {"active": PROV_TEXT, "switched_at": 0.0, "notified": False}
SWITCH_RETRY_SEC = 600     # 切到備援後，多久試回主要

# 這些錯誤代表「該切備援」：額度用完 / key 失效 / 被限流
_QUOTA_CODES = {401, 402, 403, 429}
_QUOTA_WORDS = ("quota", "insufficient", "balance", "exhausted",
                "rate limit", "rate_limit", "credit", "billing",
                "too many requests", "invalid_api_key", "invalid api key")


def _is_quota_error(err) -> bool:
    code = getattr(err, "code", None)
    if code in _QUOTA_CODES:
        return True
    return any(w in repr(err).lower() for w in _QUOTA_WORDS)


def _notify_switch(from_p, to_p, reason):
    """切換 provider 時通知主人（Telegram）。只通知一次，不洗訊息。"""
    if _prov_state.get("notified"):
        return
    _prov_state["notified"] = True
    txt = ("⚠️ AI 已自動切換\n"
           "原本：%s（%s）\n"
           "改用：%s（%s）\n"
           "原因：%s" % (from_p["name"], from_p["model"],
                         to_p["name"], to_p["model"], reason))
    print("  ★★ " + txt.replace("\n", " | "))
    try:
        tok = _tg_token()
        if not tok:
            print("  !! 沒有 telegram token，無法通知")
            return
        body = json.dumps({"chat_id": TG_CHAT_ID, "text": txt}).encode()
        req = urllib.request.Request(
            "https://api.telegram.org/bot" + tok + "/sendMessage",
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"})
        urllib.request.urlopen(req, timeout=15)
        print("  已通知主人")
    except Exception as e:
        print("  !! 通知失敗:", repr(e)[:110])


def _chat_with(prov, messages, max_tokens, timeout):
    """單純呼叫指定 provider，不做切換"""
    payload = {"model": prov["model"], "messages": messages,
               "max_tokens": max_tokens, "temperature": 0.3}
    req = urllib.request.Request(
        prov["base"] + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + prov["key"],
                 "User-Agent": HTTP_UA,
                 "Accept": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", errors="replace"))
    return _pick_text(data), data


def _chat_once(prov, messages, max_tokens: int, timeout: int) -> tuple:
    """prov 可以是 provider dict，也可以是舊的 model 字串（相容用）"""
    global _prov_state

    # 舊呼叫方式傳字串 → 轉成主要 provider
    if isinstance(prov, str):
        prov = dict(PROV_TEXT, model=prov)

    # 看圖：固定走 vision provider，不切換
    if prov is PROV_VIS or prov.get("model") == (PROV_VIS or {}).get("model"):
        return _chat_with(prov, messages, max_tokens, timeout)

    # 冷卻時間到 → 先試回主要
    if (PROV_FB and PROV_TEXT and _prov_state["active"] is PROV_FB
            and time.time() - _prov_state["switched_at"] > SWITCH_RETRY_SEC):
        print("  -> 冷卻時間到，試回主要 provider（%s）" % PROV_TEXT["name"])
        _prov_state["active"] = PROV_TEXT
        _prov_state["notified"] = False

    try:
        return _chat_with(prov, messages, max_tokens, timeout)
    except urllib.error.HTTPError as e:
        if not _is_quota_error(e) or PROV_FB is None or prov is PROV_FB:
            raise
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:180]
        except Exception:
            pass
        reason = "HTTP %s%s" % (e.code, ("：" + body) if body else "")
        print("  !! %s 無法使用（%s）→ 切到 %s" % (
            prov["name"], reason[:80], PROV_FB["name"]))
        _prov_state["active"] = PROV_FB
        _prov_state["switched_at"] = time.time()
        _notify_switch(prov, PROV_FB, reason[:60])
        return _chat_with(PROV_FB, messages, max_tokens, timeout)


def call_vision(img: Image.Image, question: str, timeout: int = 90) -> str:
    bio = io.BytesIO()
    img.convert("RGB").save(bio, format="JPEG", quality=82)
    b64 = base64.b64encode(bio.getvalue()).decode()

    payload = {
        "model": VISION,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": question},
                {"type": "image_url",
                 "image_url": {"url": "data:image/jpeg;base64," + b64}},
            ],
        }],
    }
    msgs = [{
        "role": "user",
        "content": [
            {"type": "text", "text": question},
            {"type": "image_url",
             "image_url": {"url": "data:image/jpeg;base64," + b64}},
        ],
    }]
    # 推理模型：token 要留夠思考空間，否則 content 會是空的
    _vp = PROV_VIS or {"name": "vision", "base": API_BASE,
                       "key": API_KEY, "model": VISION}
    txt, data = _chat_once(_vp, msgs, 1600, timeout)
    if not txt:
        fr = (data.get("choices") or [{}])[0].get("finish_reason")
        print("  !! vision empty (finish=%s) -> 重試 3000" % fr)
        txt, _ = _chat_once(_vp, msgs, 3000, timeout)
    return txt


# ============================================================
#  對話記憶（★ 2026-10-23 13:35 新增）
#
#  主人原話：「問他很多事情，他都不理解也沒辦法回答」
#
#  實測原因：call_text() 每次都只送一則全新的 user 訊息，
#  程式裡連一個 history 變數都沒有（搜尋 HISTORY = 0 筆）。
#  所以「那明天呢？」「為什麼？」這類追問，模型完全沒有上下文。
#
#  做法：每個來源 IP 各自保留最近 5 輪，10 分鐘沒講話就清空。
#  只存在記憶體，重啟就忘 —— 這種陪伴裝置不需要長期記憶。
# ============================================================
CHAT_HIST = {}
# ★ 2026-10-25 13:25 主人回報「智商有點低落」→ 加長短期記憶
#   原本 5 輪 / 10 分鐘，主人隔一陣子再講話就等於「第一次見面」。
#   12 輪 = 24 則訊息，足夠接住「那明天呢」「為什麼」這類追問。
#   成本：每次多送約 250 tokens（flash 等級模型幾乎無感）。
HIST_TURNS = 12         # 保留幾輪（1 輪 = 1 問 + 1 答）
HIST_TTL   = 1800       # 幾秒沒互動就清空（30 分鐘）


# ★ 2026-10-25 13:25 新增：主人檔案（長期記憶）
#   存在硬碟上的 user_profile.md，bridge 重啟也不會忘。
#   只快取 mtime，檔案一改下次對話就自動重讀，不用重啟。
PROFILE_FILE = os.path.join(HERE, "user_profile.md")
_PROFILE = {"mtime": 0, "text": ""}


# ★ 2026-10-25 13:25 第三項：自動學習
#   只在「主人講的是關於自己的事」時才學，避免亂記一堆廢話。
#   寫在背景執行緒，不阻塞回覆（延遲不變）。
#   為了安全：
#     · 只追加到 user_profile.md 尾端的「自動學習」區塊
#     · 同內容不重複寫
#     · 上限 120 條，滿了不再加（避免無限長大）
#     ★ 2026-10-25 14:03 主人要求 30 → 120
#       理由：跟人相處也要三四個月才認識對方，120 條正常使用約 2~4 個月填滿。
#       代價：每次多約 1,000 tokens（每月多約 NT$10~15），延遲無感。
LEARN_FILE = os.path.join(HERE, "user_profile.md")
LEARN_MAX  = 120
_learn_lock = __import__("threading").Lock()

# 明確的「關於我」信號詞 —— 沒命中就不學
# ★ 2026-10-25 14:10 修正（實測抓到漏記）
#   舊版用固定字串比對，漏掉三種很常見的說法：
#     「我很討厭…」→ 中間多一個「很」→ 「我討厭」對不上
#     「我住在台北」→ 只有 5 字，被長度門檻擋掉
#     「我喜歡強素」→ 同上
#   改成正則表達式，容許「很/超/最/鬘/挺/比較」等程度副詞。
_LEARN_RE = _re.compile(
    r"我(?:很|超|最|鬘|挺|比較|非常|真的|都|平常|平時|最近|現在|以前|最後|之後)?\s*"
    r"(?:喜歡|愛|討厭|不喜歡|不愛|恨|習慣|都是|都|每天|通常|都會|會|"
    r"住|住在|叫|是|現在|以前|以前都|最近)"
    r"|我的|記住|記得我|以後"
)


def _learn_candidate(said: str):
    """判斷這句話值不值得學。回傳 (bool, 原因)"""
    s = (said or "").strip()
    if len(s) < 4:
        return False, "too-short"
    if len(s) > 120:
        return False, "too-long"
    # ★ 2026-10-25 14:16 修正（實測抓到）
    #   「我是誰你知道嗎我有養寵物叫什麼」被學進去了 —— 它是問句，不是陳述。
    #   舊版只看「結尾」，但中文問句常常把疑問詞放在中間。
    #   改為：只要句中有疑問詞或問號，就不學。
    if any(q in s for q in ("嗎", "呢", "什麼", "甚麼", "誰", "哪",
                            "幾點", "幾個", "多少", "怎麼", "為什麼",
                            "是不是", "有沒有", "?", "？")):
        return False, "question"
    if not _LEARN_RE.search(s):
        return False, "no-hint"
    return True, "ok"


def _learn_async(said: str, ans: str) -> None:
    """背景學習：主人在講自己的事 → 追加到檔案（不阻塞回覆）"""
    ok, why = _learn_candidate(said)
    if not ok:
        if why == "ok":
            pass
        return
    s = (said or "").strip()

    def _worker():
        try:
            with _learn_lock:
                try:
                    with io.open(LEARN_FILE, encoding="utf-8") as f:
                        cur = f.read()
                except Exception:
                    cur = ""
                if s in cur:            # 已經記過
                    return
                marker = "\n## 自動學習（Jarvis 自己記的）\n"
                if marker not in cur:
                    cur = cur.rstrip() + "\n" + marker
                body = cur.split(marker, 1)[1]
                n = sum(1 for ln in body.splitlines() if ln.strip().startswith("- "))
                if n >= LEARN_MAX:
                    return
                stamp = time.strftime("%m/%d")
                cur = cur.rstrip() + "\n- （%s）%s\n" % (stamp, s)
                with io.open(LEARN_FILE, "w", encoding="utf-8") as f:
                    f.write(cur)
                print("  [learn] 記住了:", s[:40])
        except Exception as e:
            print("  !! learn failed:", repr(e)[:80])

    try:
        th = __import__("threading").Thread(target=_worker, daemon=True)
        th.start()
    except Exception:
        pass


def _profile_get():
    """讀主人檔案（有快取；檔案變更才重讀）"""
    try:
        mt = os.path.getmtime(PROFILE_FILE)
    except Exception:
        return ""
    if mt == _PROFILE["mtime"]:
        return _PROFILE["text"]
    try:
        with io.open(PROFILE_FILE, encoding="utf-8") as f:
            t = f.read().strip()
        _PROFILE["mtime"] = mt
        _PROFILE["text"] = t
        print("  [profile] 已載入主人檔案 %d 字" % len(t))
        return t
    except Exception as e:
        print("  !! profile 讀取失敗:", repr(e)[:80])
        return ""


def _hist_get(key):
    it = CHAT_HIST.get(key)
    if not it:
        return []
    if time.time() - it.get("t", 0) > HIST_TTL:
        CHAT_HIST.pop(key, None)
        return []
    return it.get("m", [])


def _hist_put(key, role, text):
    it = CHAT_HIST.setdefault(key, {"t": 0, "m": []})
    it["t"] = time.time()
    it["m"].append({"role": role, "content": text})
    lim = HIST_TURNS * 2          # 只留最近 5 輪
    if len(it["m"]) > lim:
        it["m"] = it["m"][-lim:]


def _hist_clear(key):
    CHAT_HIST.pop(key, None)


def call_text(prompt: str, timeout: int = 90, history=None,
              max_tokens: int = 1600) -> str:
    """prompt 當 system 指令；history 是最近幾輪（可省略）

    ★ 沒有 history 時維持舊行為（prompt 當 user），
      因為瀏覽器 8779 的「問一句」功能也是走這支。

    ★ 2026-10-28 11:26 修正（主人：「分析只寫一半就斷了」）
      text_model 是 reasoning 型：會先吃掉一大段 token 思考，剩的才寫正文。
      原本寫死 1600（失敗才 3000）→ 8 分鐘會議的分析被 reasoning 吃光，
      變成 finish=length、正文只吐 631 字、句尾被切掉（「歐影穎、歐影畫」）。

      修法：max_tokens 改成參數（會議分析會傳 8000），
            並且 finish=length 且有正文時，自動放大一倍重試一次。
    """
    if history:
        msgs = [{"role": "system", "content": prompt}] + list(history)
    else:
        msgs = [{"role": "user", "content": prompt}]

    _mt = int(max_tokens)
    txt, data = _chat_once(PROV_TEXT, msgs, _mt, timeout)
    fr = ((data.get("choices") or [{}])[0].get("finish_reason") or "")

    if not txt:
        print("  !! text empty (finish=%s) -> 重試 %d" % (fr, max(_mt * 2, 3000)))
        txt, data = _chat_once(PROV_TEXT, msgs, max(_mt * 2, 3000), timeout)
        fr = ((data.get("choices") or [{}])[0].get("finish_reason") or "")

    # finish=length 且已經有正文 → 被截斷，放大 token 再要一次完整版
    if txt and fr == "length" and _mt < 16000:
        _mt2 = min(_mt * 2, 16000)
        print("  !! 回答被截斷（finish=length，%d 字）-> 放大到 %d 重試"
              % (len(txt), _mt2))
        t2, d2 = _chat_once(PROV_TEXT, msgs, _mt2, timeout)
        f2 = ((d2.get("choices") or [{}])[0].get("finish_reason") or "")
        # 新的至少不比舊的短才採用，避免越試越糟
        if t2 and len(t2) >= len(txt):
            print("  -> 採用重試版（finish=%s，%d 字）" % (f2, len(t2)))
            txt = t2

    return txt


# ★ 2026-10-28 10:42：把會議記錄需要的依賴注入模組（此時函式都已定義）
try:
    meeting.init(
        SAVE_DIR,
        pcm_to_wav,
        # ★ 2026-10-28 11:12 修正（主人：「錄了8分鐘，轉出來的文字零零落落」）
        #   原本注入 whisper_text()：那套幻覺防護是為 3~8 秒語音指令設計的，
        #   拿來判 30 秒會議口語 → 17 段裡 16 段被誤殺，只剩下 118 字。
        #   改用 whisper_meeting()：不做幻覺過濾、beam_size=5、開 VAD。
        lambda pcm, rate, ch: audio_util.whisper_meeting(pcm, rate, ch),
        call_text,
    )
    print("  [meeting] 已就緒 %s" % os.path.join(SAVE_DIR, "meeting"))
except Exception as _e:
    print("  !! [meeting] 初始化失敗: %r" % (_e,))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        try:
            _ip = self.client_address[0]
        except Exception:
            _ip = "?"
        try:
            _ua = (self.headers.get("User-Agent") or "-")[:28]
        except Exception:
            _ua = "?"
        _who = "BOARD" if _ua in ("-", "?") or "esp" in _ua.lower() else "PC"
        sys.stdout.write("[%s] %s %s [%s] %s\n"
                         % (time.strftime("%H:%M:%S"), _ip, _who, _ua, fmt % args))
        sys.stdout.flush()

    def _send(self, code: int, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    # ---------- GET ----------
    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/ping", "/"):
            try:
                _due = extras.due_reminders()
            except Exception:
                _due = []
            _pub = ""
            try:
                _p = os.path.join(HERE, "public_url.txt")
                if os.path.exists(_p):
                    _pub = io.open(_p, encoding="utf-8-sig").read().strip()
                    _pub = _pub.lstrip("\ufeff")
            except Exception:
                _pub = ""
            _lip = ""
            try:
                _ips = _local_ips()
                _lip = _ips[0] if _ips else ""
            except Exception:
                _lip = ""
            self._json(200, {"ok": True, "vision": VISION, "wake_words": WAKES,
                             "due": _due, "public_url": _pub,
                             "lan_host": _lip, "lan_port": PORT,
                             "time": time.strftime("%Y-%m-%d %H:%M:%S")})
            return
        if u.path == "/cmd":
            # /cmd?set=capture  下指令；/cmd 查目前佇列
            qs = parse_qs(u.query)
            if "set" in qs:
                v = (qs.get("set", [""])[0] or "").strip()
                _set_cmd(v)
                # ★ 哨兵指令：立刻更新狀態檔，網頁才會即時反映
                if v == "sentinel":
                    _sent_set_on(True)
                elif v == "sentinel_off":
                    _sent_set_on(False)
                print("  [cmd] 已排入遠端指令:", v,
                      "(TTL %.0fs)" % _cmd_ttl_for(v))
                self._json(200, {
                    "ok": True,
                    "cmd": v,
                    "queued": True,
                    "ttl": _cmd_ttl_for(v),
                    "note": "已送出，等板子下次輪詢（約 60 秒內）取用",
                })
            else:
                self._json(200, {"cmd": _peek_cmd()})
            return

        if u.path == "/reminders":
            # ★ 只有「板子」(ESP32 UA) 能把提醒標記為已播；
            #   PC 端診斷查詢一律唯讀，避免把提醒吃掉
            _ua = (self.headers.get("User-Agent") or "").lower()
            # ★ keep_blank_values=True 是關鍵：新韌體沒東西要 ack 時會送 ?last=（空值），
            #   預設的 parse_qs 會把空值參數整個丟掉，
            #   於是「有沒有 last」判斷永遠是 False → 被誤判成舊韌體 → 重送完全失效。
            _qs2 = parse_qs(u.query, keep_blank_values=True)
            _claim = ("esp" in _ua)
            if "claim" in _qs2:
                _claim = _qs2.get("claim", ["0"])[0] == "1"
            try:
                due = extras.due_reminders(claim=_claim)
            except Exception as e:
                print("  !! reminders error:", repr(e)[:80])
                due = []
            # ★ 2026-10-24：板子回報上一條指令已執行 + 真實哨兵狀態
            #   用「有沒有 last 這個參數」判斷新舊韌體，不看值是不是空字串
            _hasLast = ("last" in _qs2)
            _last = (_qs2.get("last", [""])[0] or "").strip()
            _sent = (_qs2.get("sent", [""])[0] or "").strip()
            if _sent in ("0", "1"):
                _apply_board_sentinel(_sent == "1")
            # ★ 遠端指令：只有板子(ESP32)取走
            _cmd = _take_cmd(last=_last, reliable=_hasLast) if _claim else _peek_cmd()
            self._json(200, {"due": due, "count": len(due), "cmd": _cmd})
            return

        # ---- /stock：待機畫面第 4 顆按鈕（股票查詢）----
        #   板子按鈕不便用語音指定股票，預設查台積電；
        #   也可 /stock?q=2330 指定代號或股名。
        if u.path == "/stock":
            qs = parse_qs(u.query)
            q = unquote(qs.get("q", [""])[0]).strip() or "台積電"
            try:
                ans = extras.stock_answer(q)
            except Exception as e:
                print("  !! stock error:", repr(e)[:100])
                ans = "我現在查不到股價，請稍後再試。"
            tts = audio_util.tts_bytes(ans) or b""
            print(f"  → 股票 {q} -> {ans[:40]} ({len(tts)}B wav)")
            self._json(200, {"ok": True, "q": q, "text": ans,
                             "wav_bytes": len(tts)})
            return
        # ---- /stockboard：股票面板（7 檔，給板子排版顯示）----
        #   ★ 2026-10-25 17:00 主人要求：點第四個 icon 就顯示
        #     6 檔個股 + 大盤走勢與原因
        if u.path == "/stockboard":
            try:
                d = extras.stock_board(analyze=True)
            except Exception as e:
                print("  !! stockboard error:", repr(e)[:120])
                d = {"rows": [], "note": "查不到資料", "at": "", "date": ""}
            print("  → 股票面板 %d 筆  大盤:%s" %
                  (len(d.get("rows") or []), (d.get("note") or "")[:30]))
            self._json(200, d)
            return

        if u.path == "/tts":
            # /tts?text=...  → 16kHz mono WAV
            qs = parse_qs(u.query)
            text = unquote(qs.get("text", [""])[0])
            if not text:
                self._send(400, b"no text", "text/plain")
                return
            wav = audio_util.tts_bytes(text)
            if not wav:
                self._send(500, b"tts failed", "text/plain")
                return
            print(f"  → TTS {len(text)}字 -> {len(wav)}B wav")
            self._send(200, wav, "audio/wav")
            return

        # ---- /radio：警廣交通網即時串流（PCM 16k mono s16le，無限長）----
        #   ★ 2026-10-18：板子沒有 MP3 解碼器（專案只有 camera/jpeg/esp-sr）
        #      → 由筆電 ffmpeg 即時轉 PCM，HTTP 邊送邊播
        if u.path == "/radio":
            import subprocess
            ff = _ffmpeg()
            if not ff:
                self._json(500, {"ok": False, "error": "ffmpeg not found"})
                return
            cmd = [ff, "-hide_banner", "-loglevel", "error",
                   "-i", RADIO_URL,
                   "-ar", "16000", "-ac", "1",
                   "-f", "s16le", "pipe:1"]
            print("  >> 電台串流開始 %s" % RADIO_URL)
            try:
                pr = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, bufsize=0)
            except Exception as e:
                print("  !! ffmpeg 啟動失敗:", repr(e)[:110])
                self._json(500, {"ok": False, "error": "spawn failed"})
                return
            # 不給 Content-Length → 客戶端讀到連線關閉為止（可無限播放）
            self.send_response(200)
            self.send_header("Content-Type", "audio/L16")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            total = 0
            try:
                while True:
                    d = pr.stdout.read(6400)      # 0.2 秒
                    if not d:
                        break
                    self.wfile.write(d)
                    self.wfile.flush()
                    total += len(d)
                    if total > 16000 * 2 * 600:   # 保險上限 10 分鐘
                        print("  >> 電台達 10 分鐘上限，自動結束")
                        break
            except (BrokenPipeError, ConnectionResetError):
                print("  >> 板子端離線，停止串流")
            except Exception as e:
                print("  !! 電台串流異常:", repr(e)[:110])
            finally:
                try:
                    pr.kill()
                except Exception:
                    pass
                print("  >> 電台串流結束，共送 %d bytes (%.1f 秒音訊)"
                      % (total, total / 32000.0))
            return

        # ---- /ufo：飛碟電台（語音「放歌」專用，與 /radio 完全獨立）----
        #   ★ 2026-10-27 08:40 主人要求：
        #     icon #4 的警廣不能被取代，所以語音放歌走這條獨立端點。
        #     板子端 ufo.c 也只認這條，兩邊旗標、UI 全都自己一份。
        if u.path == "/ufo":
            import subprocess
            ff = _ffmpeg()
            if not ff:
                self._json(500, {"ok": False, "error": "ffmpeg not found"})
                return
            cmd = [ff, "-hide_banner", "-loglevel", "error",
                   "-i", UFO_URL,
                   "-ar", "16000", "-ac", "1",
                   "-f", "s16le", "pipe:1"]
            print("  >> 飛碟電台串流開始 %s" % UFO_URL)
            try:
                pr = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, bufsize=0)
            except Exception as e:
                print("  !! 飛碟 ffmpeg 啟動失敗:", repr(e)[:110])
                self._json(500, {"ok": False, "error": "spawn failed"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/L16")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            total = 0
            try:
                while True:
                    d = pr.stdout.read(6400)
                    if not d:
                        break
                    self.wfile.write(d)
                    self.wfile.flush()
                    total += len(d)
                    if total > 16000 * 2 * 1800:   # 上限 30 分鐘
                        print("  >> 飛碟電台達 30 分鐘上限，自動結束")
                        break
            except (BrokenPipeError, ConnectionResetError):
                print("  >> 板子端離線，停止飛碟串流")
            except Exception as e:
                print("  !! 飛碟電台串流異常:", repr(e)[:110])
            finally:
                try:
                    pr.kill()
                except Exception:
                    pass
                print("  >> 飛碟電台串流結束，共送 %d bytes (%.1f 秒音訊)"
                      % (total, total / 32000.0))
            return

        # ★ 2026-10-29 15:32：公司電腦開機時登記「直接查詢」位址
        if u.path == "/wheel_register":
            qs = parse_qs(u.query)
            ip = (qs.get("ip", [""])[0] or "").strip()
            try:
                port = int(qs.get("port", ["0"])[0] or 0)
            except Exception:
                port = 0
            if ip and port:
                _exec_set(ip, port)
                self._json(200, {"ok": True, "ip": ip, "port": port})
            else:
                self._json(400, {"ok": False, "error": "缺 ip 或 port"})
            return

        # ★ 2026-10-29 15:36：由 bridge 主動觸發一次查詢（第二條路由）
        #   用途：Jarvis 帶回家後，主人直接叫我查，不再需要 ESP-NOW。
        if u.path == "/wheel_check":
            qs = parse_qs(u.query)
            site = (qs.get("site", [""])[0] or "").strip().upper()
            try:
                nolt = int(qs.get("nolt", ["0"])[0] or 0) == 1
            except Exception:
                nolt = False
            want_say = (qs.get("say", ["1"])[0] or "1") != "0"
            if not site:
                self._json(400, {"ok": False, "error": "缺少 site 參數"})
                return

            ok, j = _exec_call(site, timeout=240, want_raw=True)
            if not ok:
                print("  [exec] %s 查詢失敗：%s" % (site, j.get("error")))
                self._json(200, {"ok": False, "site": site,
                                 "error": j.get("error"),
                                 "detail": j.get("detail", "")})
                return

            say = _exec_say(site, j)
            print("  [exec] %s → %s" % (site, say))
            if want_say:
                try:
                    extras.queue_say(say)
                    print("  [exec] 已排入提醒佇列，Jarvis 下次輪詢會唸")
                except Exception as _e:
                    print("  !! [exec] queue_say 失敗:", repr(_e)[:80])

            self._json(200, {"ok": True, "site": site, "say": say,
                             "total": j.get("total", 0),
                             "critical": j.get("critical", 0),
                             "major": j.get("major", 0),
                             "minor": j.get("minor", 0),
                             "ms": j.get("ms", 0),
                             "raw_len": j.get("raw_len", 0)})
            return

        # ★ 2026-10-29 15:32：查第二條路由狀態
        if u.path == "/wheel_exec":
            self._json(200, {"ok": True, "alive": _exec_alive(),
                             "ip": _WHEEL_EXEC["ip"],
                             "port": _WHEEL_EXEC["port"],
                             "last_err": _WHEEL_EXEC["last_err"],
                             "age_sec": (int(time.time() - _WHEEL_EXEC["ts"])
                                         if _WHEEL_EXEC["ts"] else -1)})
            return

        # ★ 2026-11-04：打站台 license（第二條路由）
        #   /license?site=LS720446[&dry=1][&say=1]
        if u.path == "/license":
            qs = parse_qs(u.query)
            site = (qs.get("site", [""])[0] or "").strip().upper()
            dry = (qs.get("dry", ["0"])[0] or "0") == "1"
            want_say = (qs.get("say", ["1"])[0] or "1") != "0"
            if not site:
                self._json(400, {"ok": False, "error": "缺少 site 參數"})
                return
            if not re.match(r"^[A-Za-z0-9_\-]{2,32}$", site):
                self._json(400, {"ok": False, "error": "站台格式不對"})
                return

            ok, j = _license_call(site, dry_run=dry, timeout=900)
            if not ok:
                print("  [license] %s 失敗：%s" % (site, j.get("error")))
                self._json(200, {"ok": False, "site": site,
                                 "error": j.get("error"),
                                 "detail": j.get("detail", "")})
                return

            say = _license_say(site, j)
            j["say"] = say
            print("  [license] %s → %s" % (site, say))
            if want_say:
                try:
                    extras.queue_say(say)
                    print("  [license] 已排入提醒佇列")
                except Exception as _e:
                    print("  !! [license] queue_say 失敗:", repr(_e)[:80])

            self._json(200, {"ok": True, "site": site, "say": say,
                             "dry_run": dry,
                             "ms": j.get("ms", 0),
                             "raw_len": j.get("raw_len", 0),
                             "raw": (j.get("raw") or "")[:60000]})
            return

        # ★ 2026-12-30：東尼截圖（雙向確認）
        #   /screenshot[?w=1280&q=60]      → JSON {ok,w,h,bytes,b64,...}
        #   /screenshot?raw=1              → 直接回 image/jpeg（瀏覽器看）
        if u.path == "/screenshot":
            qs = parse_qs(u.query)
            try:
                width = int((qs.get("w", ["1280"])[0] or "1280"))
                quality = int((qs.get("q", ["60"])[0] or "60"))
            except ValueError:
                self._json(400, {"ok": False, "error": "w/q 必須是數字"})
                return
            want_raw = (qs.get("raw", ["0"])[0] or "0") == "1"

            ok, j = _screenshot_call(width=width, quality=quality,
                                     timeout=60)
            if not ok:
                self._json(200, {"ok": False, "error": j.get("error"),
                                 "detail": j.get("detail", "")})
                return
            if want_raw:
                try:
                    img = base64.b64decode(j.get("b64") or "")
                except Exception:
                    img = b""
                self._send(200, img, "image/jpeg")
                return
            self._json(200, {"ok": True, "w": j.get("w", 0),
                             "h": j.get("h", 0),
                             "bytes": j.get("bytes", 0),
                             "quality": j.get("quality", quality),
                             "engine": j.get("engine", ""),
                             "time": j.get("time", ""),
                             "ms": j.get("ms", 0),
                             "b64": j.get("b64", "")})
            return

        self._json(404, {"error": "not found"})

    # ---------- POST ----------
    def do_POST(self):
        u = urlparse(self.path)

        # ---- /voice：原始 PCM → 語音辨識 → 決定動作 ----
        if u.path == "/voice":
            qs  = parse_qs(u.query)
            sr  = int(qs.get("sr", ["16000"])[0])
            # 板子已在本地（ESP-SR 喚醒詞）判斷叫醒 → 直接視為後續對話，
            # 不再要求音訊裡出現喚醒詞（否則永遠被判 ignore）
            dev_woke = qs.get("woke", ["0"])[0] == "1"
            key = self.client_address[0]
            n   = int(self.headers.get("Content-Length", "0"))
            # ★ 先印表頭（還沒讀 body）→ 可分辨「根本沒到」vs「到了但上傳卡住」
            print(f"  <- voice 表頭 CL={n} 來源={key} UA={self.headers.get('User-Agent','-')[:24]}")
            sys.stdout.flush()
            pcm = self.rfile.read(n) if n else b""
            print(f"  <- voice PCM {len(pcm)}B @ {sr}Hz")
            # ---- 存原始錄音（診斷用，只留最近 10 個）----
            try:
                import glob as _glob
                _pcmdir = os.path.join(SAVE_DIR, "pcm")
                os.makedirs(_pcmdir, exist_ok=True)
                _fn = os.path.join(_pcmdir, time.strftime("%Y%m%d-%H%M%S") + ".pcm")
                with open(_fn, "wb") as _f:
                    _f.write(pcm)
                _old = sorted(_glob.glob(os.path.join(_pcmdir, "*.pcm")))
                for _o in _old[:-10]:
                    try: os.remove(_o)
                    except Exception: pass
            except Exception as _e:
                print("  !! pcm dump faile:", repr(_e)[:80])
            if len(pcm) < 2000:
                # 板子已被喚醒詞叫醒 = 使用者確實想講話 -> 不能靜默
                if dev_woke:
                    # ★ 2026-10-26 15:40 不再出聲（見下方 STT 空白說明）
                    print("  -> 錄音過短，螢幕提示（不出聲）")
                    self._json(200, {"heard": "", "wake": True,
                                     "action": "quiet",
                                     "hint": "太小聲，請再說一次"})
                else:
                    self._json(200, {"heard": "", "wake": False,
                                     "action": "ignore", "text": ""})
                return
            t0 = time.time()
            heard = audio_util.stt_text(pcm_to_wav(pcm, sr))
            print(f"  -> 聽到的:「{heard}」 ({int((time.time()-t0)*1000)}ms)")
            if not heard:
                # 已被喚醒卻聽不懂 -> 要出聲，否則使用者以為壞了
                if dev_woke:
                    # ★★★ 2026-10-26 15:40 主人回報「沒說話也一直被觸發」
                    #
                    #  原本這裡回 action=answer + 「我沒聽清楚，請再說一次」，
                    #  板子就用喇叭播出來。但 CoreS3 的喇叭與麥克風共用 I2S，
                    #  播出的聲音會被自己再收一次 → 又判定喚醒 → 再錄 → 再播，
                    #  形成「没人說話卻一直講話」的循環。
                    #
                    #  實測：15:01–15:02 連續兩輪，上傳的 PCM 峰值只有
                    #        -22.7 / -26.3 dBFS（純底噪），確認沒人講話。
                    #
                    #  修法：改成 action=quiet，只在螢幕顯示提示、不出聲。
                    #        麥克風聽不到自己，循環自然斷開。
                    _dur = len(pcm) / float(sr * 2)
                    print("  -> STT 空白（錄音 %.2f 秒），螢幕提示（不出聲）" % _dur)
                    self._json(200, {"heard": "", "wake": True,
                                     "action": "quiet",
                                     "hint": "沒聽清楚，請再說一次"})
                else:
                    self._json(200, {"heard": "", "wake": False,
                                     "action": "ignore", "text": ""})
                return

            woke, cmd = strip_wake(heard)
            now = time.time()
            in_followup = (now - LAST_WAKE.get(key, 0)) < FOLLOWUP_SEC
            if dev_woke:
                # 板子本地已喚醒：視為已喊過喚醒詞，整句都是指令
                woke = True
                in_followup = True
                cmd = heard

            # 保險：STT 常把開頭的喚醒詞吃掉（實測錄音包絡顯示開頭很大聲）
            # → 只辨識錄音「開頭 1.5 秒」再試一次
            if not woke and not in_followup:
                try:
                    _head = pcm[: int(sr * 1.5) * 2]
                    if len(_head) > sr:
                        _h2 = audio_util.stt_text(pcm_to_wav(_head, sr))
                        if _h2:
                            _w2, _c2 = strip_wake(_h2)
                            if _w2:
                                print("  -> 開頭重試命中喚醒詞:「%s」" % _h2)
                                woke = True
                                cmd = _c2 if _c2 else heard
                except Exception as _e:
                    print("  !! head retry fail:", repr(_e)[:90])

            if not woke and not in_followup and NEARFIELD_ACCEPT:
                # 近距離保險：大聲講 + 有指令意圖 -> 視為已喚醒
                # （STT 常吃掉開頭喚醒詞；遠處交談音量達不到，公開空間保護仍在）
                try:
                    _lv = audio_util.nearfield_level(pcm, sr)
                    # 只認明確意圖（避免房間閒聊被誤判）
                    _intent = (is_capture_intent(heard)
                               or local_datetime_answer(heard) is not None
                               or any(k in heard for k in ("幾月", "幾號", "幾日", "幾點",
                                                           "星期", "禮拜", "日期",
                                                           "現在時間", "今天")))
                    if _lv >= NEARFIELD_RMS and _intent:
                        print("  -> 近距離保險：音量%d >= %d 且有指令意圖 -> 視為喚醒"
                              % (_lv, NEARFIELD_RMS))
                        woke = True
                        cmd  = heard
                except Exception as _e:
                    print("  !! nearfield check fail:", repr(_e)[:90])

            if not woke and not in_followup:
                print("  -> 沒喊喚醒詞，忽略")
                self._json(200, {"heard": heard, "wake": False,
                                 "action": "ignore", "text": ""})
                return

            LAST_WAKE[key] = now
            if woke and not cmd:
                print("  -> 只喊了名字")
                self._json(200, {"heard": heard, "wake": True,
                                 "action": "wake", "text": "我在，請說。"})
                return

            said = cmd if cmd else heard

            # ============================================================
            #  ★ 2026-10-23 13:50 Google 聽錯字的「第二意見」
            #
            #  實測：「錄影20秒」→ Google 聽成「露營20秒」→ 落到一般問答，
            #        板子什麼都沒做（主人感受：講了它不理我）。
            #  Google 這裡有回字（只是錯），所以不會觸發「空白才補」的後備。
            #
            #  條件（兩個都成立才做，避免拖慢一般問答）：
            #    ① 看起來像指令：短句（≤10 字）或含數字／秒／分鐘
            #    ② 現有四個意圖都沒命中
            #  動作：叫 Whisper 再聽一次，若它的版本能命中就換掉。
            # ============================================================
            try:
                def _any_intent(t):
                    return bool(is_capture_intent(t)
                                or extras.is_video_intent(t)
                                or extras.is_record_intent(t)
                                or extras.sentinel_intent(t)
                                or extras.is_volume_intent(t))

                _t = (said or "").replace(" ", "")
                # ★ 2026-10-23 13:56 收緊：只對「含數字/秒/分鐘」做第二意見
                #   原本連短句也做 → 實測「我要回家」多花 7.2 秒（3.4s+3.8s）。
                #   純短句（沒有數字）就算 Google 聽成別的字，
                #   也只是進 AI 問答，不會「該錄影卻沒錄」這種靜默失敗，
                #   所以不值得為它多付 3 秒。
                _numish = any(c.isdigit() for c in _t) or ("秒" in _t) or ("分鐘" in _t)
                if _numish and not _any_intent(said):
                    _w2 = None
                    try:
                        _w2 = audio_util.whisper_text(pcm, sr, 1)
                    except Exception as _e2:
                        print("  !! 第二意見失敗:", repr(_e2)[:90])
                    if _w2 and _w2 != said and _any_intent(_w2):
                        print("  -> 第二意見採納：「%s」→「%s」" % (said, _w2))
                        said = _w2
                        heard = _w2
            except Exception as _e:
                print("  !! 第二意見區塊錯誤:", repr(_e)[:110])

            # ============================================================
            #  ★ 2026-10-25 15:00 「聽」的兩個能力（主人：叫他聽東西都不會動）
            #
            #  為什麼以前不會動：這兩個分支根本不存在，
            #  句子落到最後的 LLM 聊天 → 它只回「好」，板子什麼都沒做。
            #
            #  ① 測噪音：這次上傳的 PCM 就是它剛聽到的聲音，直接算，立即回答
            #  ② 聽歌  ：改叫板子錄 8 秒，/rec 收完再由 Shazam 辨識
            # ============================================================
            try:
                if extras.is_noise_intent(said):
                    _nz = listen_util.noise_report(pcm, sr, 1)
                    print("  -> 測噪音:", _nz)
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "answer", "text": _nz})
                    return
            except Exception as _e:
                print("  !! noise intent error:", repr(_e)[:110])

            try:
                # ★ 2026-10-28 10:47 會議記錄意圖（主人要求）
                #   說法：「幫我記錄下列對話」「幫我分析下列談話」「幫我會議記錄」
                #        「幫我分析以下對話」「幫我分析對話」…
                #   放在電台之前：「分析這段對話」不能被當成別的意圖。
                #   回 action=meeting，板子收到就靜默開錄 + 耳朵紅燈。
                _mt = meeting.detect_intent(said)
                if _mt == "start":
                    print("  -> 會議記錄：開始")
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "meeting", "on": True,
                                     "text": "好，開始記錄，點我一下就會停"})
                    return
                if _mt == "stop":
                    print("  -> 會議記錄：停止")
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "meeting", "on": False,
                                     "text": "好，記錄結束，我來整理"})
                    return
            except Exception as _e:
                print("  !! meeting intent error:", repr(_e)[:110])

            try:
                # ★ 2026-10-27 08:20 電台意圖（放歌 → 直接放 UFO_NAME）
                #   放在「聽歌辨識」之前，但 _radio_intent 自己會排除辨識句，
                #   所以「這是什麼歌」仍走原本的聽歌流程。
                #   ★ 2026-10-27 13:57 修正（主人：「為什麼還是說放飛碟電台」）：
                #     TTS 字面原本寫死「飛碟電台」，改讀 UFO_NAME，
                #     以後換電台只改一個變數，不會再出現這種漏改。
                _rd = _radio_intent(said)
                if _rd is not None:
                    print("  -> 電台意圖：%s" % ("播放" if _rd else "停止"))
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "radio", "on": _rd,
                                     "text": (("好，放" + UFO_NAME) if _rd
                                              else ("好，" + UFO_NAME + "已經關掉了"))})
                    return
            except Exception as _e:
                print("  !! radio intent error:", repr(_e)[:110])

            try:
                # ★ 2026-10-25 15:15 STT 常把「這是什麼歌」截成「這是什麼」
                #   只要前一句剛講過歌、或這句短到只剩問句尾巴，仍算聽歌。
                _song_yes = extras.is_song_intent(said)
                if not _song_yes:
                    _bare = (said or "").replace(" ", "").strip(" ，,。.!！?？")
                    if _bare in ("這是什麼", "這是什麼呢", "這什麼", "這是啥",
                                 "這首", "這一首", "這是哪首"):
                        # 有音樂正在播時主人幾乎都這樣問；不要掉到拍照
                        _song_yes = True
                        print("  -> 聽歌：短句補救「%s」" % _bare)
                if _song_yes:
                    _set_listen_pending("song", ttl=180)
                    print("  -> 聽歌意圖：叫板子錄 8 秒")
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "record", "secs": 8,
                                     "text": "好，我聽一下，播音樂吧"})
                    return
            except Exception as _e:
                print("  !! song intent error:", repr(_e)[:110])

            try:
                # ★ 2026-10-28 16:38 東尼查告警（主人指定流程）
                #   放在拍照之前：這句話不能被當成拍照或普通問句。
                #
                # ★ 2026-11-04：先判斷「要做什麼」再抓站號。
                #   沒有這一步，打 license 的句子會被當成查告警執行
                #   （實測舊程式對「叫東尼幫我打LS720446的LICENSE」
                #     回傳 LS720446，上層一律當查告警）。
                _wtask = _wheel_task(said)
                _ws = _wheel_intent(said)
                if not _ws:
                    # ★ 2026-10-29 11:16：STT 把「LS」整個吃掉時的最後補救
                    _ws = _wheel_intent_loose(said)

                # ★★★ 2026-11-04 13:23：主人只回「打 license」而沒重講站號時，
                #   沿用剛剛反問過的那個站，終結無限反問。
                if not _ws and _wtask in ("license", "alarm"):
                    _ps, _pt = _take_wheel_pending()
                    if _ps:
                        _ws = _ps
                        print("  -> 沿用剛才反問的站號：%s（%s）" % (_ps, _wtask))

                if _ws and _wtask == "license":
                    # ★★★ 2026-11-04 13:32 主人：「交代了她說好，接下來公司電腦端都沒回應」
                    #
                    #   根因：Jarvis 韌體只認 action="wheel"，根本沒有
                    #   "wheel_license" 這一支（main.c:4925 只有 wheel），
                    #   所以板子只唸「好，我叫東尼打…」就結束了，
                    #   從來沒去打 bridge 的 /license。
                    #
                    #   修法：不要叫板子做事 —— bridge 自己背景執行，
                    #   結果用提醒佇列讓 Jarvis 下次輪詢唸出來。
                    #   這樣不必重燒 Jarvis（它的 app 分區只剩 3%）。
                    print("  -> 東尼打 license（bridge 背景執行）：%s" % _ws)
                    _start_license_bg(_ws)
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "answer",
                                     "text": "好，我叫東尼打 %s 的 license，"
                                             "結果出來我再跟您報告。" % _ws})
                    return
                if _ws and _wtask == "alarm":
                    print("  -> 東尼查告警：%s" % _ws)
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "wheel", "site": _ws,
                                     "text": "好，我叫東尼查 %s" % _ws})
                    return
                if _ws and _wtask is None:
                    # ★★ 2026-11-04 15:00 主人指定：
                    #   「他要能判斷是要打 license 還是查告警，
                    #     若是判斷不出就回覆：賤俾聽不清楚！請主人再說一次！」
                    #   → 不再問「查告警還是打 license」，一律講這句。
                    print("  ?? 有站號(%s)但判不出任務，回聽不清楚" % _ws)
                    _set_wheel_pending(_ws, ttl=120)
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "answer",
                                     "text": _WHEEL_UNSURE})
                    return

                # ★★★ 2026-11-04 13:19 主人抓到：「為什麼一直說車牌我記下了?」
                #   根因：STT 把 license 聽成 Lexus，而且站號被截短
                #   （720446 → 60446，只有 5 位）。
                #   此時 _wtask="license" 但 _ws=None，舊程式繼續往下掉，
                #   最後落到 AI 聊天 → 模型自行把「60446的Lexus」
                #   解釋成「Lexus 車牌 60446」→ 回「好，主人，我記下了」。
                #   修法：只要判定出是 license / 告警任務、卻抓不到站號，
                #   就直接反問站號，絕不讓它掉進 AI 聊天去亂編。
                if _wtask in ("license", "alarm") and not _ws:
                    # ★★ 2026-11-04 15:00 主人指定同一句（見上）
                    print("  ?? 判定為 %s 但抓不到站號 → 回聽不清楚" % _wtask)
                    self._json(200, {
                        "heard": heard, "wake": woke,
                        "action": "answer",
                        "text": _WHEEL_UNSURE,
                    })
                    return
            except Exception as _e:
                print("  !! wheel intent error:", repr(_e)[:110])

            if is_capture_intent(said):
                self._json(200, {"heard": heard, "wake": woke,
                                 "action": "capture", "text": "好的，我幫你看看。"})
                return

            # ---- 錄影（幫我錄影 N 秒）----
            try:
                if extras.is_video_intent(said):
                    _vsecs = extras.parse_video_secs(said)
                    print("  -> 錄影意圖，%d 秒" % _vsecs)
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "video", "secs": _vsecs,
                                     "text": "好，開始錄影"})
                    return
            except Exception as _e:
                print("  !! video intent error:", repr(_e)[:110])

            # ---- 錄音（幫我錄音 N 秒）----
            try:
                if extras.is_record_intent(said):
                    _secs = extras.parse_record_secs(said)
                    print("  -> 錄音意圖，%d 秒" % _secs)
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "record", "secs": _secs,
                                     "text": "好，開始錄音"})
                    return
            except Exception as _e:
                print("  !! record intent error:", repr(_e)[:110])

            # ---- 哨兵模式（開啟／解除）★ 2026-10-23 13:05 新增 ----
            #   主人：「叫他開啟哨兵模式，他說好的已開啟，然後就沒有開啟」
            #   → 這條分支以前根本不存在，AI 才會只動嘴不動手。
            #
            # ★★★ 2026-10-26 10:45 修正（主人實測：無故開啟哨兵）
            #
            #  事件：10:12 一段 3.5 秒模糊語音被 Whisper 幻覺成
            #        「常見詞：哨兵模式、開啟哨兵模式、…」→ 哨兵真的開了。
            #
            #  兩層防護：
            #    ① audio_util 丟棄幻覺（已做，但可能漏）
            #    ② 這裡再加「像人講的句子」檢查：
            #       哨兵會持續拍照、耗電，誤開代價高 → 寧可漏執行，不要誤執行。
            try:
                _snt = extras.sentinel_intent(said)
                if _snt and not _danger_cmd_sane(said):
                    print("  -> 哨兵指令可疑，不執行：「%s」" % (said or "")[:50])
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "answer",
                                     "text": "我沒聽清楚，要開呡或關閉哨兵請再說一次"})
                    return
                if _snt:
                    _want = (_snt == "on")
                    _sent_set_on(_want)          # 網頁狀態立刻同步
                    print("  -> 哨兵意圖：%s" % ("開啟" if _want else "解除"))
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "sentinel", "on": _want,
                                     "text": ("哨兵模式已啟動" if _want
                                              else "哨兵模式已解除")})
                    return
            except Exception as _e:
                print("  !! sentinel intent error:", repr(_e)[:110])

            # ---- 螢幕亮度（五段）----
            #  ★ 2026-11-02 10:50：必須在音量之前判斷。
            #    亮度只認「亮度/螢幕/背光/太亮/太暗」，
            #    「調小」「大聲」那些仍是音量，不會互相搶。
            try:
                _br = extras.brightness_answer(said) if extras.is_brightness_intent(said) else None
                if _br:
                    print("  -> 亮度:", _br)
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "brightness",
                                     "bright": _br["bright"],
                                     "text": _br["text"]})
                    return
            except Exception as _e:
                print("  !! brightness error:", repr(_e)[:110])

            # ---- 音量調整（五段）----
            try:
                _vol = extras.volume_answer(said) if extras.is_volume_intent(said) else None
                if _vol:
                    print("  -> 音量:", _vol)
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "volume",
                                     "vol": _vol["vol"],
                                     "text": _vol["text"]})
                    return
            except Exception as _e:
                print("  !! volume error:", repr(_e)[:110])

            _local = local_datetime_answer(said)
            if _local:
                self._json(200, {"heard": heard, "wake": woke,
                                 "action": "answer", "text": _local})
                return

            # ---- 擴充功能分流（提醒 > 天氣 > 股價 > 查資料）----
            try:
                _extra = None
                # ★ 2026-11-02 10:45：取消提醒必須在「新增」之前判斷。
                #   否則「取消我剛才10點預約尿尿的」會被 is_reminder_intent
                #   當成「有時間表達式的新提醒」，反向新增一筆垃圾。
                if extras.is_cancel_reminder_intent(said):
                    print("  -> 取消提醒意圖")
                    _extra = extras.cancel_reminder(said)
                elif extras.is_reminder_intent(said):
                    _extra = extras.add_reminder(said) or "請說「提醒我10分鐘後…」這樣的說法。"
                elif extras.is_balance_intent(said):
                    _extra = extras.balance_answer(said)
                elif extras.is_weather_intent(said):
                    _extra = extras.weather_answer(said)
                elif extras.is_stock_intent(said):
                    _extra = extras.stock_answer(said)
                elif extras.is_lookup_intent(said):
                    _extra = extras.lookup_answer(said)
                if _extra:
                    print("  -> 擴充功能回應:", _extra[:60])
                    self._json(200, {"heard": heard, "wake": woke,
                                     "action": "answer", "text": _extra})
                    return
            except Exception as _e:
                print("  !! extras error:", repr(_e)[:110])

            try:
                _wd = "一二三四五六日"[time.localtime().tm_wday]
                _now = time.strftime("%Y年%m月%d日", time.localtime())
                _hm  = time.strftime("%H點%M分", time.localtime())
                # ★ 2026-10-25 13:25 改寫提示：把「絕對不可以」的死板規則
                #   改成自然指示，並接上主人檔案（長期記憶）。
                #   主人原話：「智商好像有點低落」—— 原本一直在閃避、否定自己能力，
                #   聽起來很笨。改成「先答應、系統會執行」的正向說法。
                _prof = _profile_get()
                prompt = ("你是 Jarvis，主人的隨身語音助理。沉穩、簡潔、有點幽默。"
                          "【現在時間】" + _now + " 星期" + _wd + " " + _hm + "（台北時間）。"
                          "問日期、星期、時間就以這個為準，直接答。"
                          "\n【你的能力】你有相機、麥克風、喇叭。"
                          "主人要拍照、錄音、錄影、設提醒、開哨兵，"
                          "你就簡短答應（例：「好」「拍了」），系統會自己執行。"
                          "不要說「我沒有這個功能」「請你自己做」這類話。"
                          "\n【怎麼講話】主人是用講話跟你互動，看不到畫面，所以："
                          "用繁體中文、口語化，不要條列、不要 markdown。"
                          "簡單問題一句話（25 字內）答完；要解釋的講 2~3 句（80 字內），講重點。"
                          "主人講話很短，不要反問「你是指什麼」，聽不清就猜最合理的直接答。"
                          "\n【追問】這句如果是在接前面的話題（「那明天呢」「為什麼」），"
                          "就看下面的對話歷史直接接，不要說聽不懂。"
                          + (("\n\n【關於主人】（這是你已經知道的，不用再問）\n" + _prof)
                             if _prof else ""))
                # ★ 把最近幾輪真的送進去（這是「聽不懂追問」的解方）
                # ★ 2026-10-23 13:42 修：原本只送歷史，漏了「這一句」
                #   → 模型收到的是空的當下問題，才會回「好喔，我是 Jarvis」
                _hist = _hist_get(key) + [{"role": "user", "content": said}]
                ans = call_text(prompt, history=_hist)
                if ans and ans.strip():
                    _hist_put(key, "user", said)
                    _hist_put(key, "assistant", ans.strip())
                    # ★ 2026-10-25 13:25 第三項：自動學習（背景執行，不阻塞回覆）
                    #   只在「主人講了關於自己的事」時才寫入，避免亂記。
                    try:
                        _learn_async(said, ans)
                    except Exception:
                        pass
            except Exception as e:
                ans = "我現在連不上大腦，請稍後再試。"
                print("  !! text model error:", repr(e)[:120])
            if not ans or not ans.strip():
                ans = "抱歉，我一時想不出來，請你再說一次。"
            self._json(200, {"heard": heard, "wake": woke,
                             "action": "answer", "text": ans})
            return

        # ---- /rec：分段收到 PCM → 串接成 WAV（錄音功能）----
        # ---- /sentinel：哨兵模式拍照 → 判別有沒有人 ----
        #
        #  ★ 2026-10-22 22:20 主人要求
        #
        #  板子每 60 秒拍一張丟過來，這裡用 vision 判別：
        #    有人 → 存檔 + 轉 Telegram，回 {"person": true}
        #           板子收到後再補錄 20 秒音檔
        #    沒人 → 只存檔（不傳 Telegram），回 {"person": false}
        #
        #  ★ 為什麼判斷放伺服器：
        #    CoreS3 跑不動人形模型。板子只負責拍跟傳。
        if u.path == "/sentinel":
            qs = parse_qs(u.query)
            w = int(qs.get("w", ["320"])[0])
            h = int(qs.get("h", ["240"])[0])
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n) if n else b""

            if not body:
                self._json(400, {"ok": False, "error": "empty", "person": False})
                return

            st = _sent_load()
            st["last_shot"] = time.time()
            st["shots"] = int(st.get("shots", 0)) + 1

            try:
                img = Image.open(io.BytesIO(body)).convert("RGB")
            except Exception as e:
                print("  !! sentinel 影像解不開:", repr(e)[:90])
                _sent_save(st)
                self._json(200, {"ok": False, "person": False,
                                 "note": "bad image"})
                return

            # 存檔（不論有沒有人，都留一份以便事後回看）
            stamp = time.strftime("%Y%m%d-%H%M%S")
            sdir = os.path.join(SAVE_DIR, "sentinel")
            os.makedirs(sdir, exist_ok=True)
            img_path = os.path.join(sdir, "s-%s.jpg" % stamp)
            img.save(img_path, quality=85)

            # ★ 2026-10-23 08:45 主人要求：最多留 500 張，超過就取代最舊的
            _sent_prune(sdir, 500)

            # ---- 判別（本機模型，不呼叫 API）----
            person = False
            engine = "none"
            score = 0.0

            if SENT_DETECT is not None:
                try:
                    r = SENT_DETECT.detect_person(img)
                    person = bool(r.get("person"))
                    score = float(r.get("score") or 0.0)
                    engine = r.get("backend") or "local"
                    print("  → 哨兵判別(本機/%s): score=%.3f %dms → %s" % (
                        engine, score, int(r.get("ms") or 0),
                        "有人" if person else "無人"))
                except Exception as e:
                    print("  !! 本機偵測失敗:", repr(e)[:110])
                    if not SENT_ALLOW_API_FALLBACK:
                        st["last_note"] = "本機判別失敗"
                        _sent_save(st)
                        self._json(200, {"ok": False, "person": False,
                                         "note": "local detect error"})
                        return
                    SENT_DETECT_LOCAL_OK = False
                    engine = "api-fallback"
                    try:
                        ans = call_vision(
                            img,
                            "這是監視畫面。請只回答一個字：畫面中有沒有人在？"
                            "如果有任何人的身影就回答「有」，只有空景或物品就回答「無」。"
                            "不要解釋，只回答「有」或「無」。",
                            timeout=45,
                        )
                        person = (ans or "").strip().startswith("有")
                        score = 1.0 if person else 0.0
                        print("  → 哨兵判別(API退回): %s" % (ans or "").strip()[:16])
                    except Exception as e2:
                        print("  !! API 退回也失敗:", repr(e2)[:110])
                        st["last_note"] = "判別失敗"
                        _sent_save(st)
                        self._json(200, {"ok": False, "person": False,
                                         "note": "vision error"})
                        return
            elif SENT_ALLOW_API_FALLBACK:
                # 模組不可用 → 退回 API（保持可用，但要錢）
                engine = "api"
                try:
                    ans = call_vision(
                        img,
                        "這是監視畫面。請只回答一個字：畫面中有沒有人在？"
                        "如果有任何人的身影就回答「有」，只有空景或物品就回答「無」。"
                        "不要解釋，只回答「有」或「無」。",
                        timeout=45,
                    )
                    person = (ans or "").strip().startswith("有")
                    score = 1.0 if person else 0.0
                    print("  → 哨兵判別(API): %s" % (ans or "").strip()[:16])
                except Exception as e:
                    print("  !! sentinel vision 失敗:", repr(e)[:110])
                    st["last_note"] = "判別失敗"
                    _sent_save(st)
                    self._json(200, {"ok": False, "person": False, "note": "vision error"})
                    return
            else:
                st["last_note"] = "無判別引擎"
                _sent_save(st)
                self._json(200, {"ok": False, "person": False, "note": "no engine"})
                return

            notify = False
            if person:
                st["hits"] = int(st.get("hits", 0)) + 1
                st["last_person"] = time.time()

                # ★ 冷卻判斷：只有過了 ALARM_GAP 才真的通知 + 錄音
                now = time.time()
                since = now - float(st.get("last_alert") or 0)
                if since >= ALARM_GAP:
                    notify = True
                    st["last_alert"] = now
                    st["last_note"] = "偵測到人 → 已通知"
                    tg_send_photo(img_path, "⚠ 哨兵：偵測到人")
                else:
                    # 冷卻中：照樣記錄，但不吵主人
                    st["last_note"] = "偵測到人（冷卻中，%d 秒後可再通知）" % int(ALARM_GAP - since)
                    print("  → 哨兵：人在畫面，但冷卻中（剩 %d 秒）" % int(ALARM_GAP - since))
            else:
                st["last_note"] = "畫面無人"

            _sent_save(st)

            # ★ 2026-10-23 10:20 主人要求：逐張記下判定，網頁才能標注
            _sent_meta_set(os.path.basename(img_path), person, score, engine, notify)

            # ★ 只有 notify=True 才回 person=true → 板子才會錄 20 秒
            self._json(200, {"ok": True, "person": bool(notify),
                             "seen": bool(person),
                             "engine": engine, "score": round(score, 3),
                             "shots": st["shots"], "hits": st["hits"]})
            return

        # ---- /meeting：會議記錄（音訊分段上傳，獨立於 /rec）----
        #   ★ 2026-10-28 10:45 主人要求：
        #     「語音內容會傳回伺服器存檔並轉成文字後分析對話內容」
        #     板子邊錄邊傳，伺服器累積成一個 wav，結束後背景轉文字+分析。
        #   ★ 刻意不重用 /rec：
        #     /rec 是固定秒數錄音、會傳 Telegram、也會觸發聽歌辨識，
        #     會議記錄不能寄 Telegram，也不能被聽歌搶走。
        if u.path == "/meeting":
            qs   = parse_qs(u.query)
            act  = (qs.get("act", [""])[0] or "").strip()
            sid  = (qs.get("id", [""])[0] or "").strip()
            sr   = int(qs.get("sr", ["16000"])[0])

            try:
                if act == "start":
                    sid = meeting.start(sr=sr, note=qs.get("note", [""])[0])
                    self._json(200, {"ok": True, "id": sid, "sr": sr})
                    return

                if act == "chunk":
                    n = int(self.headers.get("Content-Length", "0"))
                    pcm = self.rfile.read(n) if n else b""
                    ok, secs = meeting.append(sid, pcm, sr)
                    self._json(200, {"ok": ok, "secs": round(secs, 1),
                                     "bytes": len(pcm)})
                    return

                if act == "stop":
                    m = meeting.finish(sid)
                    self._json(200, {"ok": True, "session": m})
                    return

                if act == "list":
                    self._json(200, {"ok": True,
                                     "sessions": meeting.list_sessions(),
                                     "stats": meeting.stats()})
                    return

                self._json(400, {"ok": False, "error": "unknown act"})
            except Exception as e:
                print("  !! meeting error:", repr(e)[:130])
                self._json(500, {"ok": False, "error": str(e)})
            return

        # ---- /wheel_log：東尼回傳的 AMOS 告警 LOG → 分析 → 回短句 ----
        #   ★ 2026-10-28 16:00 主人指定流程的第 ⑥ 步：
        #     「Jarvis 分析告警並簡短念出」
        #
        #   Jarvis 收到 LOG（ESP-NOW）→ POST 到這裡 → 拿回一句話 → 用喇叭唸。
        #   分析在這裡做（電腦端有 call_text），板子只負責轉送與發聲。
        if u.path == "/wheel_log":
            qs = parse_qs(u.query)
            site = unquote(qs.get("site", [""])[0]).strip() or "未知機站"
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n) if n else b""
            try:
                log_txt = body.decode("utf-8", "replace")
            except Exception:
                log_txt = ""

            print("  <- wheel_log site=%s %d bytes" % (site, len(body)))

            if not log_txt.strip():
                self._json(200, {"ok": False, "say": "沒收到告警內容",
                                 "total": 0})
                return

            # ★ 2026-11-04 14:40 主人問「成功了為啥語音回報沒有完成？
            #   啥告警資料？跟告警啥關係？」
            #   真因：板子把「license 執行報告」也用 /wheel_log 送進來，
            #   而這裡一律當成「AMOS 告警紀錄」丟給 parse_alarms()。
            #   license 報告裡沒有告警格式 → status=unknown
            #   → build_speech 回「查詢沒有正常完成，看不到告警資料」。
            #   結果 license 明明成功，卻被唸成告警失敗。
            #   修法：先認出 license 報告，直接講 license 結果，不做告警解析。
            if "===== LICENSE " in log_txt or "LICENSE " in log_txt[:80]:
                _say = _license_log_to_speech(site, log_txt)
                print("  → 判定為 license 報告，直接講: %s" % _say[:60])
                self._json(200, {"ok": True, "say": _say, "kind": "license",
                                 "status": "ok", "total": 0,
                                 "critical": 0, "major": 0, "alarms": 0})
                return

            # ---- 存檔（事後可查）----
            try:
                wdir = os.path.join(SAVE_DIR, "wheel_log")
                os.makedirs(wdir, exist_ok=True)
                fn = os.path.join(
                    wdir, "%s_%s.log" % (site, time.strftime("%Y%m%d-%H%M%S")))
                io.open(fn, "w", encoding="utf-8").write(log_txt)
                print("  → 已存 %s" % fn)
            except Exception as _e:
                print("  !! wheel_log 存檔失敗:", repr(_e)[:100])

            # ---- 先做本機解析，拿到確定的事實 ----
            #   即使 LLM 掛掉，這些數字仍然可信 → 可以退成規則式摘要
            try:
                import wheel_parse as _wp
                _p = _wp.parse_alarms(log_txt)
            except Exception as _e:
                print("  !! wheel_parse 失敗（用空結果）:", repr(_e)[:100])
                _p = {"alarms": [], "total": 0, "critical": 0, "major": 0}

            _total = _p.get("total", 0)
            _crit = _p.get("critical", 0)
            _major = _p.get("major", 0)
            # ★ 2026-10-29 10:57：這次查詢到底成不成功
            #   ok=真的查完（0 就是真的 0）；not_found / conn_fail / unknown
            #   一律不可以講「沒有告警」，否則等於報假訊息。
            _status = _p.get("status", "ok")

            # ★ 2026-10-29 11:18：真的查成功過 → 記得這個站
            #   下次 STT 把 LS 吃掉時（729983 這種），才救得回來。
            if _status == "ok" and site:
                _remember_site(site)

            # ---- 規則式摘要（保底，一定唸得出來）----
            #   ★ 直接用 wheel_parse.build_speech：那裡已經處理
            #     「站台不存在 / 連不上 / 查詢沒完成」的講法。
            def _fallback():
                try:
                    return _wp.build_speech(site, _p)
                except Exception:
                    if _total == 0:
                        return "報告，%s 目前沒有告警" % site
                    return "報告，%s 有 %d 個告警" % (site, _total)

            say = _fallback()

            # ---- ★ 真的 0 告警也不問 LLM ----
            #   實測 LLM 只回「沒有告警。」，沒講哪一台；
            #   主人有多個站，聽了會分不清 → 用規則式（含站台名）。
            if _status == "ok" and _total == 0:
                print("  → 0 告警，直接用規則式（含站台名）: %s" % say[:40])
                self._json(200, {"ok": True, "say": say, "status": _status,
                                 "total": 0, "critical": 0, "major": 0,
                                 "alarms": 0})
                return

            # ---- ★ 查失敗時不問 LLM ----
            #   失敗 LOG 常常只有一行 ssh 錯誤，丟給 LLM 會被腦補成
            #   「有幾件告警」。寧可講固定的失敗句，也不要編。
            if _status != "ok":
                print("  → 查詢未成功（%s），跳過 LLM，直接講: %s"
                      % (_status, say[:40]))
                self._json(200, {"ok": True, "say": say, "status": _status,
                                 "total": 0, "critical": 0, "major": 0,
                                 "alarms": 0})
                return

            # ---- LLM 分析（讓講法更自然、抓得住重點）----
            try:
                _prompt = (
                    "你是電信網管助理。以下是一台基地台的 AMOS 告警紀錄。\n"
                    "請用【繁體中文、台灣用語】講給工程師聽，規則：\n"
                    "1. 只講重點：有沒有事、幾件、嚴不嚴重、可能是什麼問題。\n"
                    "2. 全部用嘴巴講得出來的句子，不要列點、不要 markdown、不要表格。\n"
                    "3. 最多 60 字。超過就會被截斷，所以務必簡短。\n"
                    "4. 不要複述英文告警全名，翻成人話（例："
                    "External Link to GNodeB Failure → 對鄰近基地台的 X2 連線異常）。\n"
                    "5. 沒有告警就只講「沒有告警」，後面不要加任何其他字。\n"
                    "6. 只能講紀錄裡真的有的東西。看不懂的英文就照字面略過，\n"
                    "   絕對不要猜、不要自己補詞（曾出現亂補「零件」這種錯）。\n"
                    "7. 講完就好，不要加問句、不要加建議、不要加「請確認」。\n\n"
                    "機站：%s\n\n告警紀錄：\n%s\n" % (site, log_txt[:6000])
                )
                _ans = call_text(_prompt, timeout=60, max_tokens=3000) or ""
                _ans = _ans.strip()
                # 去掉可能的 markdown 符號，避免唸出「星號」
                _ans = _ans.replace("*", "").replace("#", "").replace("`", "")
                _ans = _ans.replace("\n", " ").strip()
                if _ans:
                    # 太長就截斷（板子端也要限制，這裡先做）
                    if len(_ans) > 120:
                        _ans = _ans[:120].rstrip() + "…"
                    say = _ans
                    print("  → LLM 分析完成（%d 字）" % len(_ans))
                else:
                    print("  !! LLM 回空，用規則式摘要")
            except Exception as _e:
                print("  !! wheel_log LLM 失敗（用規則式）:", repr(_e)[:120])

            self._json(200, {"ok": True, "say": say,
                             "status": _status,
                             "total": _total, "critical": _crit,
                             "major": _major,
                             "alarms": len(_p.get("alarms") or [])})
            return

        if u.path == "/rec":
            qs   = parse_qs(u.query)
            sr   = int(qs.get("sr", ["16000"])[0])
            sid  = (qs.get("id", ["0"])[0] or "0").strip()
            part = int(qs.get("part", ["0"])[0])
            last = qs.get("last", ["0"])[0] == "1"
            n    = int(self.headers.get("Content-Length", "0"))
            pcm  = self.rfile.read(n) if n else b""
            print(f"  <- rec part={part} last={last} {len(pcm)}B @ {sr}Hz id={sid}")
            if not pcm:
                self._json(400, {"ok": False, "error": "empty"})
                return
            try:
                recdir = os.path.join(SAVE_DIR, "rec")
                os.makedirs(recdir, exist_ok=True)
                # ★ 分段累積檔名只能用 id（sid），不可含時間戳
                #   否則每段跨過一秒就寫到不同檔 → 只會存到最後一段
                raw_path = os.path.join(recdir, "rec-%s.pcm" % sid)
                with open(raw_path, "ab") as f:
                    f.write(pcm)
                total = os.path.getsize(raw_path)
                if last:
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    wav_path = os.path.join(recdir, "%s-%s.wav" % (stamp, sid))
                    raw = open(raw_path, "rb").read()
                    with open(wav_path, "wb") as f:
                        f.write(pcm_to_wav(raw, sr))
                    try:
                        os.remove(raw_path)
                    except Exception:
                        pass
                    secs = round(len(raw) / float(sr * 2), 1)
                    print(f"  → 錄音完成 {wav_path}  {secs} 秒  {len(raw)}B")
                    tg_send_audio(wav_path, "Jarvis 錄音 %.1f 秒" % secs)

                    # ★ 2026-10-25：如果剛才是「聽歌」，就順便辨識
                    _say_now = ""
                    try:
                        if _take_listen_pending("song"):
                            print("  -> 聽歌：開始辨識（%d bytes）" % len(raw))
                            _song = listen_util.song_identify(raw, sr, 1)
                            print("  -> 聽歌結果:", _song)
                            tg_send_text("🎵 " + _song)
                            # ★ 2026-10-25 16:26 主人：「他是用提醒的方式耶」
                            #   改成直接放在 /rec 回應的 say 欄位，
                            #   板子收到就唸，不必等到下一次 60 秒輪詢。
                            _say_now = _song
                    except Exception as _e:
                        print("  !! 聽歌辨識錯誤:", repr(_e)[:130])
                    _r = {"ok": True, "path": wav_path,
                          "secs": secs, "size": len(raw)}
                    if _say_now:
                        _r["say"] = _say_now
                    self._json(200, _r)
                else:
                    self._json(200, {"ok": True, "part": part, "total": total})
            except Exception as e:
                print("  !! rec save error:", repr(e)[:130])
                self._json(500, {"ok": False, "error": str(e)})
            return

        # ---- /vid：批次收 JPEG 畫格（長度前綴容器）→ ffmpeg 組 MP4 ----
        if u.path == "/vid":
            qs    = parse_qs(u.query)
            sid   = (qs.get("id", ["0"])[0] or "0").strip()
            start = int(qs.get("start", ["0"])[0])
            fps   = int(qs.get("fps", ["5"])[0])
            last  = qs.get("last", ["0"])[0] == "1"
            secs  = float(qs.get("secs", ["0"])[0] or 0)
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n) if n else b""

            viddir = os.path.join(SAVE_DIR, "vid", "v-" + sid)
            os.makedirs(viddir, exist_ok=True)

            # ---- 解析容器：[u32 len][jpeg]... ----
            got = 0
            try:
                if body:
                    off = 0
                    cur = start
                    while off + 4 <= len(body):
                        ln = struct.unpack("<I", body[off:off + 4])[0]
                        off += 4
                        if ln == 0 or off + ln > len(body):
                            print("  !! /vid 容器不完整 off=%d ln=%d" % (off, ln))
                            break
                        fp = os.path.join(viddir, "f_%04d.jpg" % cur)
                        with open(fp, "wb") as f:
                            f.write(body[off:off + ln])
                        off += ln
                        cur += 1
                        got += 1
                    print(f"  <- vid start={start} got={got} {len(body)}B last={last}")
            except Exception as e:
                print("  !! vid save error:", repr(e)[:130])
                self._json(500, {"ok": False, "error": str(e)})
                return

            total = len([x for x in os.listdir(viddir) if x.endswith(".jpg")])

            if not last:
                self._json(200, {"ok": True, "got": got, "total": total})
                return

            # ---- 收尾：組 MP4 ----
            try:
                jpgs = sorted([f for f in os.listdir(viddir) if f.endswith(".jpg")])
                print(f"  <- vid 收尾 id={sid} 共 {len(jpgs)} 張（本次 +{got}）")
                if len(jpgs) < 2:
                    self._json(400, {"ok": False, "error": "too few frames",
                                     "got": len(jpgs)})
                    return
                ff = _ffmpeg()
                if not ff:
                    self._json(500, {"ok": False, "error": "ffmpeg not found"})
                    return
                real_fps = float(len(jpgs)) / max(secs, 0.5)
                real_fps = max(1.0, min(30.0, real_fps))
                stamp = time.strftime("%Y%m%d-%H%M%S")
                mp4 = os.path.join(SAVE_DIR, "vid", "%s-%s.mp4" % (stamp, sid))
                import subprocess
                cmd = [ff, "-y", "-hide_banner", "-loglevel", "error",
                       "-framerate", "%.3f" % real_fps,
                       "-i", os.path.join(viddir, "f_%04d.jpg"),
                       "-c:v", "libx264", "-preset", "veryfast",
                       "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                       mp4]
                pr = subprocess.run(cmd, capture_output=True, timeout=300)
                if pr.returncode != 0 or not os.path.exists(mp4):
                    err = (pr.stderr or b"").decode("utf-8", "replace")[:400]
                    print("  !! ffmpeg 失敗:", err)
                    self._json(500, {"ok": False, "error": "ffmpeg failed",
                                     "detail": err})
                    return
                sz = os.path.getsize(mp4)
                dur = len(jpgs) / real_fps
                print(f"  -> 錄影完成 {mp4}  {len(jpgs)} 張 / {dur:.1f} 秒 / "
                      f"{sz/1024:.0f} KB @ {real_fps:.1f}fps")
                for f in jpgs:
                    try:
                        os.remove(os.path.join(viddir, f))
                    except Exception:
                        pass
                try:
                    os.rmdir(viddir)
                except Exception:
                    pass
                tg_send_video(mp4, "Jarvis 錄影 %d 張 / %.1f 秒" % (len(jpgs), dur))
                self._json(200, {"ok": True, "path": mp4, "frames": len(jpgs),
                                 "secs": round(dur, 1), "size": sz})
            except Exception as e:
                print("  !! vid finalize error:", repr(e)[:140])
                self._json(500, {"ok": False, "error": str(e)})
            return

        if u.path not in ("/ask", "/say"):
            self._json(404, {"error": "not found"})
            return

        qs = parse_qs(u.query)
        w   = int(qs.get("w", ["320"])[0])
        h   = int(qs.get("h", ["240"])[0])
        fmt = qs.get("fmt", ["rgb565"])[0].lower()
        q_raw = unquote(qs.get("q", [""])[0])
        q   = sanitize_question(q_raw)
        # ★ 2026-10-17：若是「純拍照」請求（清洗後變成預設描述問題），
        #   就不要叫 vision 描述畫面（主人只想要照片，不想聽描述），
        #   照片已由 tg_send_photo 傳到 Telegram，回一句「拍好了」即可。
        pure_photo = (q == DEFAULT_Q)
        n   = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n) if n else b""

        t0 = time.time()
        try:
            if fmt == "rgb565":
                img = rgb565_to_image(body, w, h)
            elif fmt in ("jpg", "jpeg"):
                img = Image.open(io.BytesIO(body)).convert("RGB")
            else:
                self._json(400, {"error": "unsupported fmt: " + fmt})
                return

            stamp = time.strftime("%Y%m%d-%H%M%S")
            img_path = os.path.join(SAVE_DIR, f"{stamp}.jpg")
            img.save(img_path, quality=88)

            # 轉傳到主人的 Telegram（板子請它「看看」時）
            tg_send_photo(img_path, q_raw[:80] if not pure_photo else "拍好了")

            if pure_photo:
                # 只是要照片 → 不呼叫 vision、不唸描述
                ms = int((time.time() - t0) * 1000)
                print(f"  → {w}x{h} {len(body)}B  純拍照（不描述）  {ms}ms")
                self._json(200, {"text": "拍好了", "ms": ms, "shot": img_path,
                                 "pure": True})
                return

            # ★ 2026-10-25 14:42 修正（主人實測抓到，重要）
            #
            #  主人：「我剛才叫他幫我看看有沒有穿衣服，
            #          他竟然給我回說畫面看起來皮膚偏白有傷口」
            #
            #  真因：上一版不管問什麼，都在問題後面強殖一段
            #       「形狀、破損、裂紋、邊緣是否自然、真假、價值」的模板。
            #       模型被這段帶跑，只好往「皮膚、傷口」硬接。
            #       → 不是模型笨，是我把提示詞寫死了。
            #
            #  新做法：依問題類型分三套，互不污染。
            _APPRAISE = ("真假", "真偽", "真的", "假的", "仿", "偽",
                         "值錢", "行情", "多少錢", "有價值", "値多少",
                         "鑑定", "鑑別", "分辨", "品相", "品種", "產地",
                         "修復", "破損", "裂紋", "材質")
            # ★ 2026-10-25 14:46 修正（主人第二次抓到的「多嘴」）
            #
            #  主人：「他有回答了，但是後面不用再加上大概幾歲吧，
            #          因為我又沒有問他我幾歲」
            #
            #  真因：人物類提示裡寫了「問幾歲就給一個範圍」，
            #       模型把它當成「順便也要講一下年齡」。
            #  新做法：年齡單獨一類，只有主人真的問年齡才准講；
            #       其他一律「只回答被問的那一項」，不准補充。
            _AGE = ("幾歲", "年紀", "多大歲數", "多大", "多年輕",
                    "幾年生", "幾歲了", "年齡")
            _PERSON = ("穿", "衣服", "褲", "裙", "外套", "帽子",
                       "表情", "帥", "漂亮", "好看", "男女", "男生", "女生",
                       "是誰", "長相", "頭髮", "眼鏡", "戴口罩", "在做什麼")

            if any(w in q for w in _APPRAISE):
                _HINT = (
                    "\n\n【回答方式】用口語，不要列點、不要 markdown，120 字內。\n"
                    "1. 先講你【看得出來】的。\n"
                    "2. 再講【看不清楚】的，不要硬猜。\n"
                    "3. 告訴主人自己該注意哪裡。\n"
                    "光看照片無法完全確定就直說，但要給傾向和理由。"
                )
            elif any(w in q for w in _AGE):
                _HINT = (
                    "\n\n【回答方式】用口語，40 字內，像朋友講話。\n"
                    "只回答年齡，給一個範圍（例如「大概三、四十」），\n"
                    "並說明這只是看照片的估計。\n"
                    "不要講穿著、身材、長相這種主人沒問的。\n"
                    "畫面裡沒有人或看不清楚，就直接說看不到人。"
                )
            elif any(w in q for w in _PERSON):
                _HINT = (
                    "\n\n【回答方式】用口語，40 字內，像朋友講話。\n"
                    "只回答主人問的那一項，其他一律不講。\n"
                    "例如只問有沒有穿衣服，就只講衣服，\n"
                    "絕對不要順便補充年齡、身材、皮膚、長相。\n"
                    "畫面裡沒有人、或被擋住、太模糊，就直接說看不到人。"
                )
            else:
                _HINT = (
                    "\n\n【回答方式】用口語，40 字內，像朋友講話。\n"
                    "只回答主人問的那一件事。\n"
                    "只講照片裡【實際看得到】的內容。\n"
                    "看不清、被擋住、或不在畫面裡，就直接說看不到，\n"
                    "絕對不要編造，也不要講主人沒問的東西。"
                )
            answer = call_vision(img, q + _HINT)
            ms = int((time.time() - t0) * 1000)
            print(f"  → {w}x{h} {len(body)}B  問題: {q[:40]}  回覆 {ms}ms")
            self._json(200, {"text": answer, "ms": ms, "shot": img_path})
        except Exception as e:
            print("  !! ERROR:", repr(e))
            self._json(500, {"error": str(e)})


def main():
    try:
        _exec_load()
    except Exception:
        pass
    print("=" * 60)
    print("  M5Stack CoreS3 橋接伺服器")
    print("=" * 60)
    print(f"  監聽埠   : {PORT}")
    print(f"  視覺模型 : {VISION}")
    print(f"  文字模型 : {TEXT}")
    print(f"  照片存到 : {SAVE_DIR}")
    print(f"  語音 TTS : {audio_util.DEFAULT_VOICE}")
    print(f"  喚醒詞   : {' / '.join(WAKES)}")
    print(f"  後續對話 : 喚醒後 {FOLLOWUP_SEC} 秒內免再喊")
    print("=" * 60)
    for ip in _local_ips():
        print(f"  板子請連 : http://{ip}:{PORT}/ping")
    print("=" * 60)
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.serve_forever()


def _local_ips():
    import socket
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    return ips


if __name__ == "__main__":
    main()
