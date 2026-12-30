# -*- coding: utf-8 -*-
"""
wheel_screenshot.py — 東尼執行端螢幕截圖（2026-12-30 新增，雙向確認用）

用途：截公司值班電腦全螢幕（多螢幕取虛擬桌面全範圍）→ 縮圖 → JPEG，
      給 HTTP /screenshot（大圖）與序列 SCREEN 指令（小圖）共用。

實作順序（盡量不依賴第三方套件）：
  1. PIL.ImageGrab —— 有裝 Pillow 時最穩，順便縮圖/壓 JPEG。
  2. 純標準庫 ctypes：Win32 BitBlt 截圖 + StretchBlt 縮圖 +
     Windows 內建 GDI+ 編 JPEG —— 沒裝 Pillow 也能跑，不用另外安裝。
  兩條路都失敗才丟例外，由呼叫端回 ERR / 500，不讓執行端掛掉。

注意：GDI 截圖抓不到硬體加速的 overlay / DRM 保護畫面（會是黑的），
      一般桌面、瀏覽器、終端機、AMOS 視窗都沒問題。
      螢幕鎖定（Win+L）時截到的是登入畫面或黑畫面，這是 Windows 的限制。
"""
import io
import os
import sys


def capture_jpeg(max_w=1280, quality=60, max_bytes=150 * 1024):
    """截全螢幕回 JPEG。

    回傳 dict: {data: bytes, w, h, bytes, quality, engine}
    若成品超過 max_bytes，自動降品質、再降寬度重壓，直到塞得下
    （或降到下限為止，仍回傳最小的那張）。
    """
    max_w = max(320, min(int(max_w or 1280), 2560))
    quality = max(15, min(int(quality or 60), 92))

    w_try, q_try = max_w, quality
    best = None
    for _ in range(8):
        data, w, h, engine = _capture_once(w_try, q_try)
        best = {"data": data, "w": w, "h": h, "bytes": len(data),
                "quality": q_try, "engine": engine}
        if len(data) <= max_bytes:
            return best
        if q_try > 30:
            q_try -= 12
        elif w_try > 480:
            w_try = int(w_try * 0.8)
            q_try = max(q_try, 35)
        else:
            break
    return best


def _capture_once(max_w, quality):
    try:
        return _capture_pil(max_w, quality)
    except ImportError:
        pass
    return _capture_gdiplus(max_w, quality)


# ---------------------------------------------------------------- PIL 路徑
def _capture_pil(max_w, quality):
    from PIL import ImageGrab  # ImportError → 走 GDI+ 路徑
    img = ImageGrab.grab(all_screens=True)
    img = img.convert("RGB")
    if img.width > max_w:
        h = max(1, int(img.height * max_w / img.width))
        img = img.resize((max_w, h))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue(), img.width, img.height, "pil"


# ------------------------------------------------- 純標準庫 ctypes 路徑
def _capture_gdiplus(max_w, quality):
    if os.name != "nt":
        raise RuntimeError("截圖只支援 Windows（目前系統 %s）" % sys.platform)
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    gdiplus = ctypes.WinDLL("gdiplus", use_last_error=True)

    # 虛擬桌面範圍（多螢幕）
    SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
    SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79
    x = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    y = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    sw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
    sh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
    if sw <= 0 or sh <= 0:                      # 退回主螢幕
        x, y = 0, 0
        sw = user32.GetSystemMetrics(0)
        sh = user32.GetSystemMetrics(1)
    if sw <= 0 or sh <= 0:
        raise RuntimeError("讀不到螢幕尺寸")

    if sw > max_w:
        tw = max_w
        th = max(1, int(sh * max_w / sw))
    else:
        tw, th = sw, sh

    SRCCOPY = 0x00CC0020
    HALFTONE = 4
    hdc_screen = user32.GetDC(None)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, tw, th)
    old = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        gdi32.SetStretchBltMode(hdc_mem, HALFTONE)
        ok = gdi32.StretchBlt(hdc_mem, 0, 0, tw, th,
                              hdc_screen, x, y, sw, sh, SRCCOPY)
        if not ok:
            raise RuntimeError("StretchBlt 失敗 err=%d" % ctypes.get_last_error())
        gdi32.SelectObject(hdc_mem, old)
        old = None
        data = _gdiplus_jpeg(ctypes, wintypes, gdiplus, ole32, kernel32,
                             hbmp, quality)
        return data, tw, th, "gdiplus"
    finally:
        if old:
            gdi32.SelectObject(hdc_mem, old)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        if hdc_screen:
            user32.ReleaseDC(None, hdc_screen)


class _GUID(object):
    pass


def _guid(ctypes, s):
    """'{557cf401-1a04-11d3-9a73-0000f81ef32e}' → ctypes GUID 結構。"""
    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                    ("Data3", ctypes.c_ushort),
                    ("Data4", ctypes.c_ubyte * 8)]
    p = s.strip("{}").split("-")
    g = GUID()
    g.Data1 = int(p[0], 16)
    g.Data2 = int(p[1], 16)
    g.Data3 = int(p[2], 16)
    tail = bytes.fromhex(p[3] + p[4])
    for i in range(8):
        g.Data4[i] = tail[i]
    return g


def _gdiplus_jpeg(ctypes, wintypes, gdiplus, ole32, kernel32, hbmp, quality):
    """HBITMAP → JPEG bytes（GDI+ 內建編碼器，免 Pillow）。"""

    class GdiplusStartupInput(ctypes.Structure):
        _fields_ = [("GdiplusVersion", ctypes.c_uint32),
                    ("DebugEventCallback", ctypes.c_void_p),
                    ("SuppressBackgroundThread", ctypes.c_int),
                    ("SuppressExternalCodecs", ctypes.c_int)]

    class EncoderParameter(ctypes.Structure):
        _fields_ = [("Guid", type(_guid(ctypes,
                                         "{00000000-0000-0000-0000-000000000000}"))),
                    ("NumberOfValues", ctypes.c_ulong),
                    ("Type", ctypes.c_ulong),
                    ("Value", ctypes.c_void_p)]

    class EncoderParameters(ctypes.Structure):
        _fields_ = [("Count", ctypes.c_uint),
                    ("Parameter", EncoderParameter * 1)]

    token = ctypes.c_size_t(0)
    inp = GdiplusStartupInput(1, None, 0, 0)
    st = gdiplus.GdiplusStartup(ctypes.byref(token), ctypes.byref(inp), None)
    if st != 0:
        raise RuntimeError("GdiplusStartup 失敗 status=%d" % st)
    try:
        bmp = ctypes.c_void_p(0)
        st = gdiplus.GdipCreateBitmapFromHBITMAP(
            ctypes.c_void_p(hbmp), None, ctypes.byref(bmp))
        if st != 0 or not bmp:
            raise RuntimeError("GdipCreateBitmapFromHBITMAP 失敗 status=%d" % st)
        try:
            stream = ctypes.c_void_p(0)
            hr = ole32.CreateStreamOnHGlobal(None, True, ctypes.byref(stream))
            if hr != 0 or not stream:
                raise RuntimeError("CreateStreamOnHGlobal 失敗 hr=0x%08x"
                                   % (hr & 0xFFFFFFFF))

            jpeg_clsid = _guid(ctypes,
                               "{557cf401-1a04-11d3-9a73-0000f81ef32e}")
            quality_guid = _guid(ctypes,
                                 "{1d5be4b5-fa4a-452d-9cdd-5db35105e7eb}")
            qval = ctypes.c_ulong(int(quality))
            params = EncoderParameters()
            params.Count = 1
            params.Parameter[0].Guid = quality_guid
            params.Parameter[0].NumberOfValues = 1
            params.Parameter[0].Type = 4          # EncoderParameterValueTypeLong
            params.Parameter[0].Value = ctypes.cast(
                ctypes.byref(qval), ctypes.c_void_p)

            st = gdiplus.GdipSaveImageToStream(
                bmp, stream, ctypes.byref(jpeg_clsid), ctypes.byref(params))
            if st != 0:
                raise RuntimeError("GdipSaveImageToStream 失敗 status=%d" % st)

            hg = ctypes.c_void_p(0)
            hr = ole32.GetHGlobalFromStream(stream, ctypes.byref(hg))
            if hr != 0 or not hg:
                raise RuntimeError("GetHGlobalFromStream 失敗 hr=0x%08x"
                                   % (hr & 0xFFFFFFFF))
            size = kernel32.GlobalSize(hg)
            ptr = kernel32.GlobalLock(hg)
            try:
                return ctypes.string_at(ptr, size)
            finally:
                kernel32.GlobalUnlock(hg)
        finally:
            gdiplus.GdipDisposeImage(bmp)
    finally:
        gdiplus.GdiplusShutdown(token)


if __name__ == "__main__":
    # 手動測試：python wheel_screenshot.py [寬] [品質] → 存 screen_test.jpg
    _w = int(sys.argv[1]) if len(sys.argv) > 1 else 1280
    _q = int(sys.argv[2]) if len(sys.argv) > 2 else 60
    _r = capture_jpeg(_w, _q)
    with open("screen_test.jpg", "wb") as _f:
        _f.write(_r["data"])
    print("ok %(w)dx%(h)d %(bytes)d bytes q=%(quality)d engine=%(engine)s"
          " → screen_test.jpg" % _r)
