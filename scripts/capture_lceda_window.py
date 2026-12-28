"""
零外部依赖 Win32 PrintWindow 抓取嘉立创 EDA Pro 主窗口工具。
仅供 WishForge 演示截图与视频录制复用，避免误抓桌面其他窗口。
"""

from __future__ import annotations

import ctypes
import re
import struct
import zlib
from ctypes import wintypes
from typing import Optional, Tuple


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


def find_lceda_hwnd(project_hint: str = "") -> Optional[int]:
    """查找可见的 JLCEDA Pro 主窗口句柄（优先匹配当前工程名并自动恢复最小化窗口）。"""
    user32 = ctypes.windll.user32
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    candidates = []
    hint = str(project_hint or "").strip().lower()

    def _cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                title = buf.value
                low = title.lower()
                if any(k in title for k in ("JLCEDA", "嘉立创EDA", "EasyEDA")) or (hint and hint in low):
                    rect = wintypes.RECT()
                    user32.GetWindowRect(hwnd, ctypes.byref(rect))
                    w = rect.right - rect.left
                    h = rect.bottom - rect.top
                    if user32.IsIconic(hwnd) or (w >= 400 and h >= 300):
                        score = 0
                        if hint and hint in low:
                            score += 500000
                        elif not re.match(r"^嘉立创EDA\(专业版\)(?:\s*-\s*V[\d.]+)?$", title.strip()) and title.strip() != "JLCEDA Pro":
                            score += 100000
                        score += max(0, w * h // 1000)
                        candidates.append((score, hwnd))
        return True

    user32.EnumWindows(EnumWindowsProc(_cb), 0)
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return int(candidates[0][1])


def capture_window_bgra(maximize: bool = False, project_hint: str = "") -> Optional[Tuple[int, int, bytes]]:
    """抓取嘉立创 EDA Pro 窗口像素数据 (width, height, BGRA bytes)。"""
    hwnd = find_lceda_hwnd(project_hint=project_hint)
    if not hwnd:
        return None
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    if maximize:
        user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w = int(rect.right - rect.left)
    h = int(rect.bottom - rect.top)
    if w <= 0 or h <= 0:
        return None

    hdc_win = user32.GetWindowDC(hwnd)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
    old_obj = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        ok = user32.PrintWindow(hwnd, hdc_mem, 2)  # PW_RENDERFULLCONTENT
        if not ok:
            ok = user32.PrintWindow(hwnd, hdc_mem, 0)
        if not ok:
            return None
        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
        return w, h, bytes(buf)
    finally:
        gdi32.SelectObject(hdc_mem, old_obj)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(hwnd, hdc_win)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)


def save_lceda_window_png(out_path: str, maximize: bool = True, project_hint: str = "") -> bool:
    """将嘉立创 EDA Pro 窗口直接保存为 PNG（零第三方库依赖）。"""
    cap = capture_window_bgra(maximize=maximize, project_hint=project_hint)
    if not cap:
        return False
    w, h, bgra = cap
    stride = w * 4
    raw_rows = bytearray()
    for y in range(h):
        raw_rows.append(0)
        row_start = y * stride
        row = bytearray(bgra[row_start:row_start + stride])
        # BGRA -> RGBA
        row[0::4], row[2::4] = row[2::4], row[0::4]
        raw_rows.extend(row)
    ihdr = struct.pack("!IIBBBBB", w, h, 8, 6, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6))
        + _png_chunk(b"IEND", b"")
    )
    with open(out_path, "wb") as f:
        f.write(png_bytes)
    return True
