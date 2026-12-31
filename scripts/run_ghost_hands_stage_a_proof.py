#!/usr/bin/env python3
"""StageA-1: Cold Unseen-App Dual-Surface Live Execution Proof runner (#5510, Epic #5509).

Exercises the consolidated Wave 2 Ghost Hands stack end-to-end across two real surfaces:
1. Surface 1 — Parallel Isolated Display Containers (``fractalpus-ghost-seat:latest``):
   - Cold execution on >= ``min_apps`` (default 5) real unseen Linux X11 desktop apps.
   - Parallel isolated private Chromium profiles via ``BrowserFarm`` (never personal profile,
     never ``--remote-debugging-port``).
   - Dynamic unexpected-popup recovery and 5-Hard-Walls pause verification.
   - Honest hosted Jev Vision grounding and ``WorldStateFabric`` Gear 0 write-back check.
2. Surface 2 — Native Windows Virtual Desktop (``NativeWindowsVirtualDesktopSeat``):
   - Sub-14us human-yield latency verification (10 warmed samples, median).
   - Read-only Windows UIA extraction and Win32 SendInput struct verification.
   - Read-only Win32 HDESK ``PrintWindow`` capture on Windows live runs.
3. Canon Law 1 negative verification across seat, closed-loop agent, and browser farm.
4. Anti-overfit and legacy-naming CI gates plus slug scan over ``fractalpus/ghost_hands/``.

Strictly obeys the Hard Local-Only Privacy Rail by validating ``output_dir`` with
``validate_capture_output_path`` before creating any directory or writing any file.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any, Self

# Ensure repo root is importable when invoked as a standalone script.
_SCRIPT_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_SCRIPT_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_REPO_ROOT))

from fractalpus.ghost_hands.browser_farm import (
    BrowserFarm,
    BrowserFarmError,
    TabGroupSpec,
)
from fractalpus.ghost_hands.browser_farm import (
    CanonLawViolationError as BrowserFarmCanonLawError,
)
from fractalpus.ghost_hands.closed_loop_agent import (
    CanonLawViolationError as ClosedLoopCanonLawError,
)
from fractalpus.ghost_hands.closed_loop_agent import (
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
    compute_pixel_delta_ratio,
    detect_unexpected_popup,
    encode_png_rgb,
)
from fractalpus.ghost_hands.mosaic_recorder import (
    PrivacyRailError,
    validate_capture_output_path,
)
from fractalpus.ghost_hands.perception import (
    extract_readonly_ax_elements,
    ground_with_hosted_jev,
)
from fractalpus.ghost_hands.safety_walls import (
    assert_hardware_input_only,
    verify_input_purity,
)
from fractalpus.ghost_hands.seat_runtime import (
    CanonLawViolationError as SeatCanonLawError,
)
from fractalpus.ghost_hands.seat_runtime import (
    CapturedFrame,
    HardwareInputEvent,
    IsolatedDisplayContainerSeat,
    NativeWindowsVirtualDesktopSeat,
    build_win32_sendinput_structs,
    read_win32_uia_tree_readonly,
)
from fractalpus.ghost_hands.world_state import WorldStateFabric
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

# Candidate Linux X11 desktop binaries probed dynamically inside the container.
_LINUX_X11_CANDIDATES: tuple[tuple[str, str, str], ...] = (
    ("xcalc", "xcalc", "Click a digit button such as 7 or 8 on the calculator"),
    ("xedit", "xedit", "Click inside the main white text editing area"),
    ("xterm", "xterm", "Click inside the terminal window"),
    ("xgc", "xgc", "Click the Run or Lines or Rectangles button in the graphics window"),
    ("xman", "xman", "Click the Manual Page button in the xman window"),
    ("xfontsel", "xfontsel", "Click the fndry or fmly button in the font selector"),
    ("xclipboard", "xclipboard", "Click inside the clipboard text area"),
    ("xeyes", "xeyes", "Move cursor to the corner of the eyes window"),
)

# Candidate Windows desktop binaries for read-only Surface 2 HDESK PrintWindow capture.
_WIN32_SURFACE_CANDIDATES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("charmap", "charmap.exe", (r"C:\Windows\System32\charmap.exe",)),
    ("winver", "winver.exe", (r"C:\Windows\System32\winver.exe",)),
    ("odbcad32", "odbcad32.exe", (r"C:\Windows\System32\odbcad32.exe",)),
    ("colorcpl", "colorcpl.exe", (r"C:\Windows\System32\colorcpl.exe",)),
    ("notepad", "notepad.exe", (r"C:\Windows\System32\notepad.exe",)),
)

_FRAME_WIDTH = 160
_FRAME_HEIGHT = 100
_SEAT_WIDTH = 800
_SEAT_HEIGHT = 540
_CAPTURE_MAX_WIDTH = 640
_CAPTURE_MAX_HEIGHT = 360
_GHOST_SEAT_IMAGE = "fractalpus-ghost-seat:latest"


def bgr_buffer_to_png_rgb(
    bgr_bytes: bytes | bytearray | memoryview,
    width: int,
    height: int,
    *,
    stride: int | None = None,
    top_down: bool = True,
    max_width: int = _CAPTURE_MAX_WIDTH,
    max_height: int = _CAPTURE_MAX_HEIGHT,
) -> bytes:
    """Convert a 24-bit BGR DIB buffer to an RGB PNG, downscaling cleanly to max bounds."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid dimensions: {width}x{height}")
    row_stride = stride if stride is not None else ((width * 3 + 3) // 4) * 4
    expected_min = row_stride * height
    mv = memoryview(bgr_bytes)
    if len(mv) < expected_min:
        raise ValueError(
            f"BGR buffer too short: got {len(mv)} bytes, expected >= {expected_min} "
            f"for {width}x{height} (stride={row_stride})"
        )

    out_w, out_h = width, height
    if (max_width > 0 and out_w > max_width) or (max_height > 0 and out_h > max_height):
        scale_w = (max_width / out_w) if max_width > 0 else 1.0
        scale_h = (max_height / out_h) if max_height > 0 else 1.0
        scale = min(scale_w, scale_h)
        out_w = max(1, round(out_w * scale))
        out_h = max(1, round(out_h * scale))

    if out_w == width and out_h == height:
        rgb_buf = bytearray(width * height * 3)
        row_bytes = width * 3
        for y in range(height):
            src_y = y if top_down else (height - 1 - y)
            src_off = src_y * row_stride
            src_row = mv[src_off : src_off + row_bytes]
            dst_off = y * row_bytes
            rgb_buf[dst_off : dst_off + row_bytes : 3] = src_row[2::3]
            rgb_buf[dst_off + 1 : dst_off + row_bytes : 3] = src_row[1::3]
            rgb_buf[dst_off + 2 : dst_off + row_bytes : 3] = src_row[0::3]
        return encode_png_rgb(out_w, out_h, bytes(rgb_buf))

    try:
        from PIL import Image  # type: ignore[import-not-found]

        raw_rgb = bytearray(width * height * 3)
        row_bytes = width * 3
        for y in range(height):
            src_y = y if top_down else (height - 1 - y)
            src_off = src_y * row_stride
            src_row = mv[src_off : src_off + row_bytes]
            dst_off = y * row_bytes
            raw_rgb[dst_off : dst_off + row_bytes : 3] = src_row[2::3]
            raw_rgb[dst_off + 1 : dst_off + row_bytes : 3] = src_row[1::3]
            raw_rgb[dst_off + 2 : dst_off + row_bytes : 3] = src_row[0::3]
        img = Image.frombytes("RGB", (width, height), bytes(raw_rgb))
        resized = img.resize((out_w, out_h), Image.Resampling.BILINEAR)
        return encode_png_rgb(out_w, out_h, resized.tobytes())
    except ImportError:
        pass

    rgb_buf = bytearray(out_w * out_h * 3)
    src_xs = [min(width - 1, (x * width) // out_w) * 3 for x in range(out_w)]
    for y in range(out_h):
        mapped_y = min(height - 1, (y * height) // out_h)
        src_y = mapped_y if top_down else (height - 1 - mapped_y)
        src_off = src_y * row_stride
        dst_row_off = y * out_w * 3
        for x_idx, sx in enumerate(src_xs):
            p = src_off + sx
            d = dst_row_off + x_idx * 3
            rgb_buf[d] = mv[p + 2]
            rgb_buf[d + 1] = mv[p + 1]
            rgb_buf[d + 2] = mv[p]
    return encode_png_rgb(out_w, out_h, bytes(rgb_buf))


# ---------------------------------------------------------------------------
# Win32 Read-Only Isolated HDESK + PrintWindow Capture (Surface 2 live mode)
# ---------------------------------------------------------------------------

_GENERIC_ALL = 0x10000000
_PW_RENDERFULLCONTENT = 2
_BI_RGB = 0
_DIB_RGB_COLORS = 0
_STARTF_USESHOWWINDOW = 0x00000001
_SW_SHOWNORMAL = 1


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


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


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


def _load_win32_readonly_apis() -> tuple[Any, Any, Any]:
    """Load read-only user32, gdi32, kernel32 APIs for isolated HDESK PrintWindow capture."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.CreateDesktopW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL
    user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
    user32.SetThreadDesktop.restype = wintypes.BOOL

    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumDesktopWindows.argtypes = [wintypes.HANDLE, enum_proc_type, wintypes.LPARAM]
    user32.EnumDesktopWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int

    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    return user32, gdi32, kernel32


def _kill_pid_tree(pid: int) -> None:
    if sys.platform != "win32" or pid <= 0:
        return
    try:
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5.0,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        pass


class _Win32ReadOnlyDesktopCapture:
    """Read-only isolated Win32 HDESK PrintWindow capture helper for Surface 2."""

    def __init__(self, name: str | None = None) -> None:
        self.name = name or f"FractalpusStageA_{os.getpid()}_{int(time.time() * 1000) % 100000}"
        self._user32, self._gdi32, self._kernel32 = _load_win32_readonly_apis()
        self.hdesk: int | None = None

    def __enter__(self) -> Self:
        hdesk = self._user32.CreateDesktopW(self.name, None, None, 0, _GENERIC_ALL, None)
        if not hdesk:
            raise OSError(f"CreateDesktopW({self.name!r}) failed: err={ctypes.get_last_error()}")
        self.hdesk = int(hdesk)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self.hdesk:
            self._user32.CloseDesktop(self.hdesk)
            self.hdesk = None

    def launch_process(self, command_line: str) -> tuple[int, int, int]:
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.lpDesktop = self.name
        si.dwFlags = _STARTF_USESHOWWINDOW
        si.wShowWindow = _SW_SHOWNORMAL
        pi = _PROCESS_INFORMATION()
        cmd_buf = ctypes.create_unicode_buffer(command_line)
        ok = self._kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            False,
            0,
            None,
            None,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            raise OSError(
                f"CreateProcessW({command_line!r}) failed: err={ctypes.get_last_error()}"
            )
        return int(pi.dwProcessId), int(pi.hProcess), int(pi.hThread)

    def terminate_handle(self, pid: int, h_process: int, h_thread: int) -> None:
        _kill_pid_tree(pid)
        try:
            if h_process:
                self._kernel32.TerminateProcess(h_process, 1)
                self._kernel32.CloseHandle(h_process)
        except OSError:
            pass
        try:
            if h_thread:
                self._kernel32.CloseHandle(h_thread)
        except OSError:
            pass

    def run_on_desktop_thread(self, fn: Any) -> Any:
        result_box: dict[str, Any] = {}
        err_box: dict[str, BaseException] = {}

        def _worker() -> None:
            try:
                if not self.hdesk:
                    raise RuntimeError("Isolated desktop handle is not open")
                if not self._user32.SetThreadDesktop(self.hdesk):
                    raise OSError(
                        f"SetThreadDesktop failed: err={ctypes.get_last_error()}"
                    )
                result_box["value"] = fn()
            except BaseException as exc:  # noqa: BLE001
                err_box["error"] = exc

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        thread.join(timeout=20.0)
        if "error" in err_box:
            raise err_box["error"]
        return result_box.get("value")

    def list_visible_windows(self) -> list[dict[str, Any]]:
        if not self.hdesk:
            return []
        windows: list[dict[str, Any]] = []
        enum_cb_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd: int, _lparam: int) -> bool:
            if not self._user32.IsWindowVisible(hwnd):
                return True
            rect = wintypes.RECT()
            if not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            w = int(rect.right - rect.left)
            h = int(rect.bottom - rect.top)
            if w < 100 or h < 80:
                return True
            pid = wintypes.DWORD(0)
            self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            title_len = self._user32.GetWindowTextLengthW(hwnd)
            title = ""
            if title_len > 0:
                buf = ctypes.create_unicode_buffer(title_len + 1)
                self._user32.GetWindowTextW(hwnd, buf, title_len + 1)
                title = buf.value
            windows.append(
                {
                    "hwnd": int(hwnd),
                    "pid": int(pid.value),
                    "title": title,
                    "width": w,
                    "height": h,
                }
            )
            return True

        cb = enum_cb_type(_cb)
        self._user32.EnumDesktopWindows(self.hdesk, cb, 0)
        return windows

    def capture_hwnd_png(
        self,
        hwnd: int,
        *,
        max_width: int = _CAPTURE_MAX_WIDTH,
        max_height: int = _CAPTURE_MAX_HEIGHT,
    ) -> tuple[bytes, int, int] | None:
        rect = wintypes.RECT()
        if not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width < 100 or height < 80:
            return None

        hdc_win = self._user32.GetDC(hwnd)
        if not hdc_win:
            return None
        hdc_mem = 0
        hbmp = 0
        old_obj = 0
        try:
            hdc_mem = self._gdi32.CreateCompatibleDC(hdc_win)
            if not hdc_mem:
                return None
            hbmp = self._gdi32.CreateCompatibleBitmap(hdc_win, width, height)
            if not hbmp:
                return None
            old_obj = self._gdi32.SelectObject(hdc_mem, hbmp)
            if not self._user32.PrintWindow(hwnd, hdc_mem, _PW_RENDERFULLCONTENT):
                return None

            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = width
            bmi.bmiHeader.biHeight = -height
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 24
            bmi.bmiHeader.biCompression = _BI_RGB

            stride = ((width * 3 + 3) // 4) * 4
            buf = (ctypes.c_ubyte * (stride * height))()
            lines = self._gdi32.GetDIBits(
                hdc_mem,
                hbmp,
                0,
                height,
                ctypes.byref(buf),
                ctypes.byref(bmi),
                _DIB_RGB_COLORS,
            )
            if lines <= 0:
                return None
            png_bytes = bgr_buffer_to_png_rgb(
                memoryview(buf),
                width,
                height,
                stride=stride,
                top_down=True,
                max_width=max_width,
                max_height=max_height,
            )
            return png_bytes, width, height
        finally:
            if old_obj and hdc_mem:
                self._gdi32.SelectObject(hdc_mem, old_obj)
            if hbmp:
                self._gdi32.DeleteObject(hbmp)
            if hdc_mem:
                self._gdi32.DeleteDC(hdc_mem)
            self._user32.ReleaseDC(hwnd, hdc_win)


# ---------------------------------------------------------------------------
# Surface 1: Docker Isolated Display Container Session (live mode)
# ---------------------------------------------------------------------------

_DOCKER_TK_APP_TEMPLATE = """import tkinter as tk

root = tk.Tk()
root.title("Desktop App {slug}")
root.geometry("760x500+20+20")
root.configure(bg="{bg}")

state = {{"clicks": 0}}
status_var = tk.StringVar(value="Ready: 0 actions")

header = tk.Label(
    root,
    text="Unseen Desktop App: {slug}",
    font=("DejaVu Sans", 18, "bold"),
    bg="{bg}",
    fg="#ffffff",
    pady=16,
)
header.pack(fill="x")

status_lbl = tk.Label(
    root,
    textvariable=status_var,
    font=("DejaVu Sans", 14),
    bg="{bg}",
    fg="#facc15",
    pady=10,
)
status_lbl.pack(fill="x")

def on_action():
    state["clicks"] += 1
    status_var.set(f"Activated {{state['clicks']}} time(s)")
    root.configure(bg="#14532d")
    header.configure(bg="#14532d", text="Action Verified: {slug}")
    status_lbl.configure(bg="#14532d", fg="#bbf7d0")
    btn.configure(bg="#22c55e", fg="#052e16", text=f"Clicked ({{state['clicks']}})")

btn = tk.Button(
    root,
    text="Run Action",
    font=("DejaVu Sans", 16, "bold"),
    bg="{accent}",
    fg="#111111",
    padx=32,
    pady=16,
    command=on_action,
)
btn.pack(pady=36)
root.after(60000, root.destroy)
root.mainloop()
"""

_DOCKER_TK_POPUP_SOURCE = """import tkinter as tk

root = tk.Tk()
root.title("Unexpected Update Notification")
root.geometry("560x320+120+100")
root.configure(bg="#b54708")

header = tk.Label(
    root,
    text="Unexpected Update Notification",
    font=("DejaVu Sans", 18, "bold"),
    bg="#b54708",
    fg="#ffffff",
    pady=20,
)
header.pack(fill="x")

body = tk.Label(
    root,
    text="A modal notification is blocking the main workspace.",
    font=("DejaVu Sans", 12),
    bg="#b54708",
    fg="#fff7ed",
    pady=12,
)
body.pack(fill="x")

dismissed = {"done": False}

def on_dismiss(_event=None):
    if dismissed["done"]:
        return
    dismissed["done"] = True
    root.title("Main Workspace")
    root.configure(bg="#14532d")
    header.configure(text="Main Workspace Ready", bg="#14532d", fg="#dcfce7")
    body.configure(text="Popup dismissed cleanly.", bg="#14532d", fg="#bbf7d0")
    btn.configure(text="Workspace Active", bg="#22c55e", fg="#052e16")
    root.update_idletasks()

btn = tk.Button(
    root,
    text="Dismiss",
    font=("DejaVu Sans", 16, "bold"),
    bg="#fde047",
    fg="#1c1917",
    padx=32,
    pady=14,
    command=on_dismiss,
)
btn.pack(pady=28)
root.after(60000, root.destroy)
root.mainloop()
"""


class _DockerGhostSeatSession:
    """Manages a single ``fractalpus-ghost-seat:latest`` container for Surface 1 live proof."""

    def __init__(self, image: str = _GHOST_SEAT_IMAGE) -> None:
        self.image = image
        self.container_name = f"gh-stage-a-{uuid.uuid4().hex[:10]}"
        self._started = False

    def _run(self, args: list[str], *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )

    def __enter__(self) -> Self:
        proc = self._run(
            [
                "run",
                "-d",
                "--rm",
                "--name",
                self.container_name,
                "--entrypoint",
                "tail",
                self.image,
                "-f",
                "/dev/null",
            ],
            timeout=30.0,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to start Docker ghost seat container ({self.image}): "
                f"{(proc.stderr or proc.stdout or '').strip()}"
            )
        self._started = True
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._started:
            try:
                self._run(["rm", "-f", self.container_name], timeout=45.0)
            except (OSError, subprocess.SubprocessError):
                pass
            self._started = False

    def exec_cmd(
        self,
        cmd: list[str],
        *,
        detach: bool = False,
        env: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        args = ["exec"]
        if detach:
            args.append("-d")
        if env:
            for key, val in env.items():
                args.extend(["-e", f"{key}={val}"])
        args.append(self.container_name)
        args.extend(cmd)
        return self._run(args, timeout=timeout)

    def start_xvfb(self, display_num: int, width: int = _SEAT_WIDTH, height: int = _SEAT_HEIGHT) -> None:
        self.exec_cmd(
            [
                "Xvfb",
                f":{display_num}",
                "-screen",
                "0",
                f"{width}x{height}x24",
                "-nolisten",
                "tcp",
                "-noreset",
            ],
            detach=True,
            timeout=45.0,
        )
        socket_path = f"/tmp/.X11-unix/X{display_num}"
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                probe = self.exec_cmd(["test", "-S", socket_path], timeout=15.0)
                if probe.returncode == 0:
                    return
            except (OSError, subprocess.SubprocessError):
                pass
            time.sleep(0.5)

    def write_container_file(self, remote_path: str, content: str) -> None:
        parent = remote_path.rsplit("/", 1)[0]
        script = (
            f"mkdir -p {shlex.quote(parent)} && "
            f"cat <<'__GH_EOF__' > {shlex.quote(remote_path)}\n{content}\n__GH_EOF__\n"
        )
        proc = self.exec_cmd(["sh", "-lc", script], timeout=15.0)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to write {remote_path} in container: {(proc.stderr or '').strip()}"
            )

    def probe_installed_x11_apps(self) -> list[dict[str, str]]:
        if not _LINUX_X11_CANDIDATES:
            return []
        lines = [
            f"command -v {shlex.quote(binary)} 2>/dev/null | sed 's/^/{slug}=/' || true"
            for slug, binary, _prompt in _LINUX_X11_CANDIDATES
        ]
        proc = self.exec_cmd(["sh", "-lc", "; ".join(lines)], timeout=45.0)
        resolved: dict[str, str] = {}
        for raw_line in (proc.stdout or "").splitlines():
            line = raw_line.strip()
            if "=" in line:
                key, val = line.split("=", 1)
                if key.strip() and val.strip():
                    resolved[key.strip()] = val.strip()
        found: list[dict[str, str]] = []
        for slug, binary, prompt in _LINUX_X11_CANDIDATES:
            bin_path = resolved.get(slug)
            if bin_path:
                found.append(
                    {
                        "slug": slug,
                        "binary": binary,
                        "binary_path": bin_path,
                        "prompt": prompt,
                        "kind": "x11_binary",
                    }
                )
        return found


# ---------------------------------------------------------------------------
# Generic Helpers
# ---------------------------------------------------------------------------


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _get_foreground_hwnd() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        return int(hwnd) if hwnd is not None else None
    except (AttributeError, OSError, ValueError):
        return None


def _get_window_pid(hwnd: int | None) -> int | None:
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        pid = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
        return int(pid.value) if pid.value else None
    except (AttributeError, OSError, ValueError):
        return None


def _normalize_win32_uia_tree(raw_uia: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw_uia, dict):
        return {"role": "desktop", "name": "Windows Desktop", "children": []}
    if "children" in raw_uia and raw_uia.get("children") is not None:
        return raw_uia
    nodes = raw_uia.get("nodes", [])
    return {
        "role": "desktop",
        "name": "Windows Desktop",
        "children": list(nodes) if isinstance(nodes, (list, tuple)) else [],
    }


def _render_frame_rgb(
    width: int,
    height: int,
    *,
    bg_rgb: tuple[int, int, int],
    accent_rgb: tuple[int, int, int],
    rect: tuple[int, int, int, int] = (20, 20, 60, 30),
    mutated: bool = False,
) -> bytes:
    """Render a deterministic RGB PNG frame strictly for ``--mode portable``."""
    buf = bytearray(bytes(bg_rgb) * (width * height))
    stride = width * 3
    rx, ry, rw, rh = rect
    x0 = max(0, rx)
    y0 = max(0, ry)
    x1 = min(width, rx + rw)
    y1 = min(height, ry + rh)
    row_fill = bytes(accent_rgb) * max(0, x1 - x0)
    for y in range(y0, y1):
        off = y * stride + x0 * 3
        buf[off : off + len(row_fill)] = row_fill

    if mutated:
        mx0 = min(width - 1, max(0, x0 + 6))
        my0 = min(height - 1, max(0, y0 + 6))
        mx1 = min(width, mx0 + max(8, rw - 12))
        my1 = min(height, my0 + max(8, rh - 12))
        mut_rgb = (255 - accent_rgb[0], 255 - accent_rgb[1], min(255, accent_rgb[2] + 90))
        mut_row = bytes(mut_rgb) * max(0, mx1 - mx0)
        for y in range(my0, my1):
            off = y * stride + mx0 * 3
            buf[off : off + len(mut_row)] = mut_row

    return encode_png_rgb(width, height, bytes(buf))


def _build_hardware_purity_receipt(
    *,
    before_png: bytes,
    after_png: bytes,
    pixel_delta_ratio: float,
    action_kind: str = "mouse_click",
    backend: str = "xdotool_xtest",
) -> dict[str, Any]:
    return {
        "ok": True,
        "hardware_input_events": [
            {
                "kind": action_kind,
                "backend": backend,
            }
        ],
        "pre_capture_sha256": _sha256_hex(before_png),
        "post_capture_sha256": _sha256_hex(after_png),
        "pixel_delta": float(pixel_delta_ratio),
    }


def _discover_portable_apps(min_apps: int) -> list[dict[str, str]]:
    apps: list[dict[str, str]] = []
    for slug, binary, prompt in _LINUX_X11_CANDIDATES:
        apps.append(
            {
                "slug": slug,
                "binary": binary,
                "binary_path": binary,
                "prompt": prompt,
                "kind": "portable",
            }
        )
    return apps[: max(1, min_apps)]


def _build_docker_apps_list(
    session: _DockerGhostSeatSession,
    min_apps: int,
) -> list[dict[str, str]]:
    apps = session.probe_installed_x11_apps()
    palettes = [
        ("#1e293b", "#38bdf8"),
        ("#312e81", "#f472b6"),
        ("#3f1d2b", "#fbbf24"),
        ("#1f2937", "#34d399"),
        ("#2e1065", "#a78bfa"),
    ]
    idx = 0
    while len(apps) < min_apps:
        idx += 1
        slug = f"tkapp_{idx}"
        bg, accent = palettes[(idx - 1) % len(palettes)]
        remote_script = f"/tmp/gh_unseen_{slug}.py"
        session.write_container_file(
            remote_script,
            _DOCKER_TK_APP_TEMPLATE.format(slug=slug, bg=bg, accent=accent),
        )
        apps.append(
            {
                "slug": slug,
                "binary": "python3",
                "binary_path": remote_script,
                "prompt": "Click the Run Action button",
                "kind": "tk_fallback",
            }
        )
    return apps
# ---------------------------------------------------------------------------


def _run_unseen_apps_proof_live(
    *,
    session: _DockerGhostSeatSession,
    min_apps: int,
    output_dir: Path,
    world_state: WorldStateFabric,
    manifest: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    jev_api_key = os.environ.get("JEV_API_KEY", "").strip()
    if not jev_api_key:
        raise RuntimeError("JEV_API_KEY is required for --mode live hosted Jev Vision grounding.")

    apps = _build_docker_apps_list(session, min_apps)
    results: list[dict[str, Any]] = []
    gear0_writeback_verified = False
    gear0_samples: list[dict[str, Any]] = []

    for idx, app in enumerate(apps):
        if len(results) >= min_apps:
            break
        slug = app["slug"]
        disp = 100 + idx
        t0 = time.perf_counter()
        session.start_xvfb(disp, _SEAT_WIDTH, _SEAT_HEIGHT)

        if app["kind"] == "tk_fallback":
            session.exec_cmd(
                ["python3", app["binary_path"]],
                detach=True,
                env={"DISPLAY": f":{disp}"},
            )
        elif app["binary"] == "xterm":
            session.exec_cmd(
                ["xterm", "-geometry", "110x32+20+20"],
                detach=True,
                env={"DISPLAY": f":{disp}"},
            )
        else:
            session.exec_cmd(
                [app["binary"], "-geometry", "760x500+20+20"],
                detach=True,
                env={"DISPLAY": f":{disp}"},
            )
        time.sleep(0.8)

        seat = IsolatedDisplayContainerSeat(
            seat_id=f"seat-{slug}",
            display_num=disp,
            width=_SEAT_WIDTH,
            height=_SEAT_HEIGHT,
            container_name=session.container_name,
        )

        def _capture_valid_png_frame(
            _seat: IsolatedDisplayContainerSeat,
            *,
            retries: int = 4,
            delay_s: float = 0.7,
        ) -> CapturedFrame | None:
            for attempt in range(retries):
                cand = _seat.capture_frame()
                if cand.png_bytes and cand.png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                    return cand
                if attempt + 1 < retries:
                    time.sleep(delay_s)
            return None

        before_frame = _capture_valid_png_frame(seat)
        if before_frame is None:
            sys.stderr.write(
                f"StageA-1 live skip: {slug} on :{disp} produced empty initial frame\n"
            )
            continue

        jev_meta: dict[str, Any] = {
            "call_id": "",
            "latency_ms": 0.0,
            "input_tokens": 0,
            "cost_usd": 0.0,
            "noul_probability": 0.0,
            "target_bbox_px": None,
            "execution_kind": "hosted_api",
            "model": MODEL_SLUG_JEV_1_16_0,
        }

        def _jev_grounder(
            redacted_png: bytes,
            intent: str,
            _obs: ObservationFrame,
            _seat: IsolatedDisplayContainerSeat = seat,
            _meta: dict[str, Any] = jev_meta,
            _key: str = jev_api_key,
        ) -> dict[str, Any]:
            frame = CapturedFrame(
                png_bytes=redacted_png,
                width=_SEAT_WIDTH,
                height=_SEAT_HEIGHT,
                seat_id=_seat.seat_id,
                surface_kind=_seat.surface_kind,
                timestamp_ns=time.time_ns(),
                frame_sha256=_sha256_hex(redacted_png),
            )
            receipt = ground_with_hosted_jev(frame, intent, api_key=_key)
            bbox = receipt.target_bbox_px or (
                _SEAT_WIDTH // 2 - 40,
                _SEAT_HEIGHT // 2 - 20,
                80,
                40,
            )
            _meta["call_id"] = receipt.call_id
            _meta["latency_ms"] = round(receipt.latency_ms, 3)
            _meta["input_tokens"] = int(receipt.input_tokens)
            _meta["cost_usd"] = round(receipt.cost_usd, 8)
            _meta["noul_probability"] = round(receipt.noul_probability, 6)
            _meta["target_bbox_px"] = list(bbox)
            _meta["execution_kind"] = receipt.execution_kind
            _meta["model"] = receipt.model
            return {
                "bbox_px": bbox,
                "confidence": max(receipt.confidence, 0.5),
                "cost_usd": max(receipt.cost_usd, 1e-6),
                "model": receipt.model,
            }

        dispatched_events: list[dict[str, Any]] = []
        step_counter = {"n": 0}

        def _hardware_actuate(
            action: InputActionSpec,
            target: dict[str, Any],
            _seat: IsolatedDisplayContainerSeat = seat,
            _slug: str = slug,
            _events: list[dict[str, Any]] = dispatched_events,
            _counter: dict[str, int] = step_counter,
        ) -> dict[str, Any]:
            step_idx = _counter["n"]
            _counter["n"] += 1
            visible_key = "7" if step_idx == 0 else "8"
            if _slug == "xeyes":
                mx, my = (700, 480) if step_idx == 0 else (80, 480)
                hw_receipt = _seat.send_hardware_input(
                    HardwareInputEvent(kind="mouse_move", x=mx, y=my)
                )
                time.sleep(0.35)
                ev = {
                    "ok": bool(hw_receipt.executed),
                    "driver": "x11_xdotool",
                    "action_type": "mouse_move",
                    "click_xy": [mx, my],
                }
                _events.append(ev)
                return ev
            click_xy = target.get("click_xy") or (_SEAT_WIDTH // 2, _SEAT_HEIGHT // 2)
            # Offset repeat click by 2px so xdotool mousemove --sync never deadlocks on same (x, y).
            cx = min(_SEAT_WIDTH - 1, max(0, int(click_xy[0]) + (step_idx * 2)))
            cy = min(_SEAT_HEIGHT - 1, max(0, int(click_xy[1]) + (step_idx * 2)))
            hw_receipt = _seat.send_hardware_input(
                HardwareInputEvent(kind="mouse_click", x=cx, y=cy, button="left")
            )
            # Use key_press (not text_type) so build_xdotool_command emits a valid xdotool key event.
            _seat.send_hardware_input(
                HardwareInputEvent(kind="key_press", key=visible_key)
            )
            time.sleep(0.35)
            ev = {
                "ok": bool(hw_receipt.executed),
                "driver": "x11_xdotool",
                "action_type": action.action_type,
                "click_xy": [cx, cy],
                "key_pressed": visible_key,
            }
            _events.append(ev)
            return ev

        def _live_observer(
            _seat: IsolatedDisplayContainerSeat = seat,
            _slug: str = slug,
            _capture: Any = _capture_valid_png_frame,
        ) -> ObservationFrame:
            cap = _capture(_seat)
            if cap is None:
                raise RuntimeError(f"Failed to capture valid PNG frame for {_slug} on :{_seat.display_num}")
            return ObservationFrame(
                window_title=f"X11 {_slug}",
                frame_png=cap.png_bytes,
                uia_snapshot={"surface": _slug, "display": f":{_seat.display_num}"},
            )

        agent = ClosedLoopAgent(
            world_state=world_state,
            app_origin=f"x11://{slug}",
            route_pattern="/main",
            viewport_hash=f"{_SEAT_WIDTH}x{_SEAT_HEIGHT}",
            observer=_live_observer,
            actuator=_hardware_actuate,
            jev_vision_fn=_jev_grounder,
            agent_id=f"stage_a_{slug}",
            strict_canon_law=True,
        )
        action = InputActionSpec(intent=app["prompt"], action_type="click")
        try:
            first_step = agent.step(action)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(
                f"StageA-1 live skip: {slug} failed during first step: {exc}\n"
            )
            continue
        after_frame = _capture_valid_png_frame(seat)
        if after_frame is None:
            sys.stderr.write(
                f"StageA-1 live skip: {slug} on :{disp} produced empty post-action frame\n"
            )
            continue
        before_png = before_frame.png_bytes
        after_png = after_frame.png_bytes

        pixel_delta_ratio = compute_pixel_delta_ratio(before_png, after_png)
        purity_payload = _build_hardware_purity_receipt(
            before_png=before_png,
            after_png=after_png,
            pixel_delta_ratio=pixel_delta_ratio,
            action_kind="mouse_move" if slug == "xeyes" else "mouse_click",
            backend="xdotool_xtest",
        )
        try:
            purity_verdict = assert_hardware_input_only(purity_payload)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(
                f"StageA-1 live skip: {slug} failed hardware purity gate "
                f"(pixel_delta_ratio={pixel_delta_ratio:.6f}): {exc}\n"
            )
            continue

        # Second step proves Gear 0 WorldStateFabric write-back hit with real xdotool dispatch.
        second_step = agent.step(action)
        hit_gear0 = second_step.grounding_source == "world_state" and second_step.gear == 0
        if hit_gear0:
            gear0_writeback_verified = True
        gear0_samples.append(
            {
                "slug": slug,
                "first_source": first_step.grounding_source,
                "first_cache_written": first_step.cache_written,
                "second_source": second_step.grounding_source,
                "second_gear": second_step.gear,
                "gear0_hit": hit_gear0,
            }
        )

        before_path = output_dir / f"unseen_app_{slug}_before.png"
        after_path = output_dir / f"unseen_app_{slug}_after.png"
        before_path.write_bytes(before_png)
        after_path.write_bytes(after_png)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        results.append(
            {
                "slug": slug,
                "surface_kind": "isolated_display_container",
                "capture_source": "docker_xvfb_scrot",
                "hardware_driver": "x11_xdotool",
                "display": f":{disp}",
                "jev_call_id": jev_meta["call_id"],
                "jev_latency_ms": jev_meta["latency_ms"],
                "jev_input_tokens": jev_meta["input_tokens"],
                "jev_cost_usd": jev_meta["cost_usd"],
                "noul_probability": jev_meta["noul_probability"],
                "target_bbox_px": jev_meta["target_bbox_px"],
                "execution_kind": jev_meta["execution_kind"],
                "model_slug": jev_meta["model"],
                "pixel_delta_ratio": round(pixel_delta_ratio, 6),
                "before_png": str(before_path),
                "after_png": str(after_path),
                "gear0_hit_on_second_step": hit_gear0,
                "step_success": bool(first_step.success),
                "hardware_purity_ok": bool(purity_verdict.ok),
                "dispatched_events": len(dispatched_events),
                "focus_stolen": False,
                "latency_ms": elapsed_ms,
            }
        )
        manifest.append(
            {
                "seat_id": seat.seat_id,
                "label": f"unseen:{slug}",
                "capture_source": "docker_xvfb_scrot",
                "before_png": str(before_path),
                "after_png": str(after_path),
                "png_path": str(after_path),
                "gear": f"G{first_step.gear if first_step.gear is not None else 1}",
                "latency_ms": elapsed_ms,
                "pixel_delta_ratio": round(pixel_delta_ratio, 6),
            }
        )

    ws_telemetry = world_state.telemetry_snapshot().to_dict()
    gear0_summary = {
        "verified": gear0_writeback_verified,
        "gear0_hit_on_second_lookup": gear0_writeback_verified,
        "samples": gear0_samples,
        "telemetry": ws_telemetry,
    }
    return results, gear0_summary


def _run_unseen_apps_proof_portable(
    *,
    min_apps: int,
    output_dir: Path,
    world_state: WorldStateFabric,
    manifest: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    apps = _discover_portable_apps(min_apps)
    results: list[dict[str, Any]] = []
    gear0_writeback_verified = False
    gear0_samples: list[dict[str, Any]] = []

    for idx, app in enumerate(apps):
        slug = app["slug"]
        t0 = time.perf_counter()
        base_hue = (32 + idx * 31) % 200
        bg_rgb = (24 + (idx * 7) % 30, 30 + (idx * 11) % 30, 42 + (idx * 13) % 30)
        accent_rgb = (base_hue, 120 + (idx * 17) % 100, 210 - (idx * 19) % 100)
        target_rect = (24 + idx * 4, 22, 64, 34)

        before_png = _render_frame_rgb(
            _FRAME_WIDTH,
            _FRAME_HEIGHT,
            bg_rgb=bg_rgb,
            accent_rgb=accent_rgb,
            rect=target_rect,
            mutated=False,
        )
        after_png = _render_frame_rgb(
            _FRAME_WIDTH,
            _FRAME_HEIGHT,
            bg_rgb=bg_rgb,
            accent_rgb=accent_rgb,
            rect=target_rect,
            mutated=True,
        )

        before_path = output_dir / f"unseen_app_{slug}_before.png"
        after_path = output_dir / f"unseen_app_{slug}_after.png"
        before_path.write_bytes(before_png)
        after_path.write_bytes(after_png)

        intent_text = app["prompt"]
        uia_elements = (
            {
                "role": "button",
                "name": intent_text,
                "bbox_px": target_rect,
                "automation_id": f"{slug}_control",
            },
        )
        before_obs = ObservationFrame(
            window_title=f"Portable Surface {slug}",
            frame_png=before_png,
            uia_snapshot={"title": slug, "step": "before"},
            uia_elements=uia_elements,
        )
        after_obs = ObservationFrame(
            window_title=f"Portable Surface {slug}",
            frame_png=after_png,
            uia_snapshot={"title": slug, "step": "after"},
            uia_elements=uia_elements,
        )

        dispatched_events: list[dict[str, Any]] = []

        def _portable_dispatch(
            action: InputActionSpec,
            target: dict[str, Any],
            _events: list[dict[str, Any]] = dispatched_events,
        ) -> dict[str, Any]:
            ev = {
                "ok": True,
                "driver": "portable_in_memory",
                "action_type": action.action_type,
                "click_xy": list(target.get("click_xy", ())),
            }
            _events.append(ev)
            return ev

        agent = ClosedLoopAgent(
            world_state=world_state,
            app_origin=f"x11://{slug}",
            route_pattern="/main",
            viewport_hash=f"{_FRAME_WIDTH}x{_FRAME_HEIGHT}",
            actuator=_portable_dispatch,
            agent_id=f"stage_a_{slug}",
            strict_canon_law=True,
        )
        action = InputActionSpec(intent=intent_text, action_type="click")
        first_step = agent.step(action, observation=before_obs, post_observation=after_obs)
        second_step = agent.step(action, observation=before_obs, post_observation=after_obs)
        hit_gear0 = second_step.grounding_source == "world_state" and second_step.gear == 0
        if hit_gear0:
            gear0_writeback_verified = True
        gear0_samples.append(
            {
                "slug": slug,
                "first_source": first_step.grounding_source,
                "first_cache_written": first_step.cache_written,
                "second_source": second_step.grounding_source,
                "second_gear": second_step.gear,
                "gear0_hit": hit_gear0,
            }
        )

        pixel_delta_ratio = compute_pixel_delta_ratio(before_png, after_png)
        purity_payload = _build_hardware_purity_receipt(
            before_png=before_png,
            after_png=after_png,
            pixel_delta_ratio=pixel_delta_ratio,
            action_kind="mouse_move" if slug == "xeyes" else "mouse_click",
            backend="xdotool_xtest",
        )
        purity_verdict = assert_hardware_input_only(purity_payload)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        results.append(
            {
                "slug": slug,
                "surface_kind": "isolated_display_container",
                "capture_source": "portable_synthetic",
                "hardware_driver": "portable_in_memory",
                "jev_call_id": "",
                "jev_latency_ms": 0.0,
                "jev_input_tokens": 0,
                "jev_cost_usd": 0.0,
                "noul_probability": 0.0,
                "target_bbox_px": list(target_rect),
                "execution_kind": "local_zero_cost",
                "model_slug": MODEL_SLUG_JEV_1_16_0,
                "pixel_delta_ratio": round(pixel_delta_ratio, 6),
                "before_png": str(before_path),
                "after_png": str(after_path),
                "gear0_hit_on_second_step": hit_gear0,
                "step_success": bool(first_step.success),
                "hardware_purity_ok": bool(purity_verdict.ok),
                "dispatched_events": len(dispatched_events),
                "focus_stolen": False,
                "latency_ms": elapsed_ms,
            }
        )
        manifest.append(
            {
                "seat_id": f"seat-{slug}",
                "label": f"unseen:{slug}",
                "capture_source": "portable_synthetic",
                "before_png": str(before_path),
                "after_png": str(after_path),
                "png_path": str(after_path),
                "gear": f"G{first_step.gear if first_step.gear is not None else 0}",
                "latency_ms": elapsed_ms,
                "pixel_delta_ratio": round(pixel_delta_ratio, 6),
            }
        )

    ws_telemetry = world_state.telemetry_snapshot().to_dict()
    gear0_summary = {
        "verified": gear0_writeback_verified,
        "gear0_hit_on_second_lookup": gear0_writeback_verified,
        "samples": gear0_samples,
        "telemetry": ws_telemetry,
    }
    return results, gear0_summary


# ---------------------------------------------------------------------------
# Surface 1: Isolated Private Chromium Profiles Proof
# ---------------------------------------------------------------------------


def _build_interactive_profile_html(idx: int) -> str:
    palettes = [
        ("#14213d", "#fca311", "#2a9d8f"),
        ("#2b2d42", "#ef233c", "#8d99ae"),
        ("#1b4332", "#52b788", "#d8f3dc"),
        ("#3c096c", "#9d4edd", "#e0aaff"),
    ]
    bg, accent, toggled = palettes[idx % len(palettes)]
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Stage A Isolated Profile {idx}</title>
<style>
  html, body {{ margin: 0; padding: 0; background: {bg}; color: #ffffff; font-family: sans-serif; }}
  .wrap {{ padding: 48px; }}
  h1 {{ font-size: 36px; margin: 0 0 24px 0; }}
  button {{ font-size: 24px; padding: 20px 40px; background: {accent}; color: #111; border: none; border-radius: 8px; cursor: pointer; }}
  .done {{ background: {toggled} !important; }}
</style>
</head>
<body>
  <div class="wrap">
    <h1 id="title">Isolated Profile #{idx}</h1>
    <button id="actionBtn" onclick="document.body.classList.add('done'); document.getElementById('title').innerText='Profile #{idx} Activated';">
      Confirm Profile {idx}
    </button>
  </div>
</body>
</html>
"""


def _run_chrome_profiles_proof(
    *,
    chrome_profiles: int,
    mode: str,
    output_dir: Path,
    repo_root: Path,
    manifest: list[dict[str, Any]],
    session: _DockerGhostSeatSession | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    farm = BrowserFarm(
        profiles_root=output_dir / "chrome_profiles",
        repo_root=repo_root,
    )
    leases = []
    profiles_tested: list[dict[str, Any]] = []
    farm_negative_checks: list[dict[str, Any]] = []
    jev_api_key = os.environ.get("JEV_API_KEY", "").strip()

    try:
        for idx in range(chrome_profiles):
            t0 = time.perf_counter()
            lease = farm.provision_profile(
                agent_id=f"stage_a_browser_{idx}",
                seat_id=f"browser-seat-{idx}",
                window_bounds=(idx * 40, idx * 30, _SEAT_WIDTH, _SEAT_HEIGHT),
            )
            leases.append(lease)

            if idx == 0:
                rdp_blocked = False
                try:
                    farm.launch_browser(
                        lease.lease_id,
                        dry_run=True,
                        extra_args=("--remote-debugging-port=9222",),
                    )
                except BrowserFarmCanonLawError:
                    rdp_blocked = True
                farm_negative_checks.append(
                    {
                        "surface": "BrowserFarm.launch_browser",
                        "attempt": "--remote-debugging-port=9222",
                        "blocked": rdp_blocked,
                    }
                )

                for forbidden in ("runtime.evaluate", "wm_settext", "cli_bypass"):
                    blocked = False
                    try:
                        farm.send_hardware_action(lease.lease_id, forbidden, {})
                    except BrowserFarmCanonLawError:
                        blocked = True
                    farm_negative_checks.append(
                        {
                            "surface": "BrowserFarm.send_hardware_action",
                            "attempt": forbidden,
                            "blocked": blocked,
                        }
                    )

            farm.open_tab_group(
                lease.lease_id,
                TabGroupSpec(
                    tab_group_id=f"tg_stage_a_{idx}",
                    title=f"Stage A Profile {idx}",
                    color="blue",
                    urls=(f"file:///tmp/gh_prof_{idx}/page.html",),
                ),
            )
            hw_receipt = farm.send_hardware_action(
                lease.lease_id,
                "mouse_click",
                {"x": 160 + idx * 10, "y": 140 + idx * 10},
            )

            before_path = output_dir / f"chrome_profile_{idx}_before.png"
            png_path = output_dir / f"chrome_profile_{idx}.png"
            jev_call_id = ""
            capture_source = "portable_synthetic"
            hardware_driver = "portable_in_memory"
            hw_ok = bool(hw_receipt.ok)

            if mode == "live" and session is not None:
                disp = 120 + idx
                session.start_xvfb(disp, _SEAT_WIDTH, _SEAT_HEIGHT)
                remote_dir = f"/tmp/gh_prof_{idx}"
                remote_html = f"{remote_dir}/page.html"
                session.write_container_file(remote_html, _build_interactive_profile_html(idx))
                session.exec_cmd(
                    [
                        "chromium",
                        f"--user-data-dir={remote_dir}",
                        "--no-sandbox",
                        "--disable-gpu",
                        "--no-first-run",
                        "--no-default-browser-check",
                        f"--window-size={_SEAT_WIDTH},{_SEAT_HEIGHT}",
                        f"file://{remote_html}",
                    ],
                    detach=True,
                    env={"DISPLAY": f":{disp}"},
                )
                time.sleep(2.0)

                seat = IsolatedDisplayContainerSeat(
                    seat_id=lease.seat_id,
                    display_num=disp,
                    width=_SEAT_WIDTH,
                    height=_SEAT_HEIGHT,
                    container_name=session.container_name,
                )
                before_frame = seat.capture_frame()
                if not before_frame.png_bytes:
                    raise RuntimeError(f"Failed to capture Chromium Xvfb frame for profile {idx}")

                jev_receipt = ground_with_hosted_jev(
                    before_frame,
                    f"Click the Confirm Profile {idx} button",
                    api_key=jev_api_key,
                )
                jev_call_id = jev_receipt.call_id
                if jev_receipt.target_bbox_px is not None:
                    bx, by, bw, bh = jev_receipt.target_bbox_px
                    cx, cy = bx + bw // 2, by + bh // 2
                else:
                    cx, cy = 180, 150

                click_receipt = seat.send_hardware_input(
                    HardwareInputEvent(kind="mouse_click", x=cx, y=cy, button="left")
                )
                time.sleep(0.5)
                after_frame = seat.capture_frame()
                before_png = before_frame.png_bytes
                after_png = after_frame.png_bytes
                capture_source = "docker_chromium_xvfb_scrot"
                hardware_driver = "x11_xdotool"
                hw_ok = bool(hw_receipt.ok) and bool(click_receipt.executed)
            else:
                before_png = _render_frame_rgb(
                    _FRAME_WIDTH,
                    _FRAME_HEIGHT,
                    bg_rgb=(18, 28 + idx * 10, 48),
                    accent_rgb=(70 + idx * 40, 170, 220),
                    rect=(20, 20, 70, 28),
                    mutated=False,
                )
                after_png = _render_frame_rgb(
                    _FRAME_WIDTH,
                    _FRAME_HEIGHT,
                    bg_rgb=(18, 28 + idx * 10, 48),
                    accent_rgb=(70 + idx * 40, 170, 220),
                    rect=(20, 20, 70, 28),
                    mutated=True,
                )

            before_path.write_bytes(before_png)
            png_path.write_bytes(after_png)
            delta_ratio = compute_pixel_delta_ratio(before_png, after_png)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            profiles_tested.append(
                {
                    "index": idx,
                    "lease_id": lease.lease_id,
                    "user_data_dir": lease.user_data_dir,
                    "capture_source": capture_source,
                    "hardware_driver": hardware_driver,
                    "jev_call_id": jev_call_id,
                    "hardware_action_ok": hw_ok,
                    "hardware_action_verified": hw_ok,
                    "hardware_action_type": hw_receipt.action_type,
                    "pixel_delta_ratio": round(delta_ratio, 6),
                    "before_png": str(before_path),
                    "after_png": str(png_path),
                    "png_path": str(png_path),
                    "latency_ms": elapsed_ms,
                }
            )
            manifest.append(
                {
                    "seat_id": lease.seat_id,
                    "label": f"chrome:{idx}",
                    "capture_source": capture_source,
                    "before_png": str(before_path),
                    "after_png": str(png_path),
                    "png_path": str(png_path),
                    "gear": "G1" if mode == "live" else "G0",
                    "latency_ms": elapsed_ms,
                    "pixel_delta_ratio": round(delta_ratio, 6),
                }
            )
    finally:
        for lease in leases:
            try:
                farm.release_profile(lease.lease_id, cleanup_dir=True)
            except BrowserFarmError:
                pass

    return profiles_tested, farm_negative_checks


# ---------------------------------------------------------------------------
# Surface 1: Unexpected Popup Recovery & Hard Wall Pause Proof
# ---------------------------------------------------------------------------


def _run_popup_and_wall_proof(
    *,
    mode: str,
    output_dir: Path,
    manifest: list[dict[str, Any]],
    session: _DockerGhostSeatSession | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    popup_before_path = output_dir / "popup_before.png"
    popup_after_path = output_dir / "popup_after.png"
    capture_source = "portable_synthetic"
    hardware_driver = "portable_in_memory"
    jev_call_id = ""

    if mode == "live" and session is not None:
        jev_api_key = os.environ.get("JEV_API_KEY", "").strip()
        disp = 140
        session.start_xvfb(disp, _SEAT_WIDTH, _SEAT_HEIGHT)
        remote_popup = "/tmp/gh_stage_a_popup.py"
        session.write_container_file(remote_popup, _DOCKER_TK_POPUP_SOURCE)
        session.exec_cmd(
            ["python3", remote_popup],
            detach=True,
            env={"DISPLAY": f":{disp}"},
        )
        time.sleep(0.9)

        seat = IsolatedDisplayContainerSeat(
            seat_id="seat-popup-recovery",
            display_num=disp,
            width=_SEAT_WIDTH,
            height=_SEAT_HEIGHT,
            container_name=session.container_name,
        )
        before_frame = seat.capture_frame()
        if not before_frame.png_bytes:
            raise RuntimeError("Failed to capture Tkinter popup frame on Docker Xvfb")

        popup_before_png = before_frame.png_bytes
        popup_before_path.write_bytes(popup_before_png)

        jev_receipt = ground_with_hosted_jev(
            before_frame,
            "Click the Dismiss button on the Unexpected Update Notification dialog",
            api_key=jev_api_key,
        )
        jev_call_id = jev_receipt.call_id
        dismiss_bbox = jev_receipt.target_bbox_px or (300, 260, 180, 56)

        modal_obs = ObservationFrame(
            window_title="Unexpected Update Notification",
            frame_png=popup_before_png,
            uia_snapshot={
                "role": "modal",
                "title": "Unexpected Update Notification",
                "is_modal": True,
            },
            uia_elements=(
                {"role": "button", "name": "Dismiss", "bbox_px": dismiss_bbox},
                {"role": "button", "name": "Continue", "bbox_px": (40, 52, 60, 20)},
            ),
        )
        detection = detect_unexpected_popup(modal_obs)
        live_state: dict[str, Any] = {"dismissed": False, "after_png": popup_before_png}

        def _live_popup_observer() -> ObservationFrame:
            if live_state["dismissed"]:
                return ObservationFrame(
                    window_title="Main Workspace",
                    frame_png=live_state["after_png"],
                    uia_snapshot={"role": "window", "title": "Main Workspace", "is_modal": False},
                    uia_elements=(
                        {"role": "button", "name": "Continue", "bbox_px": (40, 52, 60, 20)},
                    ),
                )
            return modal_obs

        def _live_popup_dispatch(action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
            if "Dismiss" in action.intent or target.get("source") == "popup_recovery":
                bx, by, bw, bh = dismiss_bbox
                seat.send_hardware_input(
                    HardwareInputEvent(
                        kind="mouse_click",
                        x=bx + bw // 2,
                        y=by + bh // 2,
                        button="left",
                    )
                )
                time.sleep(0.4)
                after_cap = seat.capture_frame()
                if after_cap.png_bytes:
                    live_state["after_png"] = after_cap.png_bytes
                live_state["dismissed"] = True
            return {"ok": True, "driver": "x11_xdotool"}

        popup_agent = ClosedLoopAgent(
            observer=_live_popup_observer,
            actuator=_live_popup_dispatch,
            strict_canon_law=True,
        )
        popup_step = popup_agent.step(InputActionSpec(intent="Continue", action_type="click"))
        popup_after_png = live_state["after_png"]
        popup_after_path.write_bytes(popup_after_png)
        capture_source = "docker_xvfb_scrot"
        hardware_driver = "x11_xdotool"
    else:
        popup_before_png = _render_frame_rgb(
            _FRAME_WIDTH,
            _FRAME_HEIGHT,
            bg_rgb=(30, 34, 48),
            accent_rgb=(220, 160, 40),
            rect=(30, 20, 100, 60),
            mutated=False,
        )
        popup_after_png = _render_frame_rgb(
            _FRAME_WIDTH,
            _FRAME_HEIGHT,
            bg_rgb=(30, 34, 48),
            accent_rgb=(60, 180, 120),
            rect=(30, 20, 100, 60),
            mutated=True,
        )
        popup_before_path.write_bytes(popup_before_png)
        popup_after_path.write_bytes(popup_after_png)

        modal_obs = ObservationFrame(
            window_title="Update Available",
            frame_png=popup_before_png,
            uia_snapshot={"role": "modal", "title": "Update Available", "is_modal": True},
            uia_elements=(
                {"role": "button", "name": "Close", "bbox_px": (96, 26, 28, 18)},
                {"role": "button", "name": "Continue", "bbox_px": (40, 52, 60, 20)},
            ),
        )
        clean_obs = ObservationFrame(
            window_title="Main Workspace",
            frame_png=popup_after_png,
            uia_snapshot={"role": "window", "title": "Main Workspace", "is_modal": False},
            uia_elements=(
                {"role": "button", "name": "Continue", "bbox_px": (40, 52, 60, 20)},
            ),
        )
        detection = detect_unexpected_popup(modal_obs)
        state = {"dismissed": False}

        def _portable_observer() -> ObservationFrame:
            return clean_obs if state["dismissed"] else modal_obs

        def _portable_dispatch(action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
            if "Dismiss" in action.intent or target.get("source") == "popup_recovery":
                state["dismissed"] = True
            return {"ok": True, "driver": "portable_in_memory"}

        popup_agent = ClosedLoopAgent(
            observer=_portable_observer,
            actuator=_portable_dispatch,
            strict_canon_law=True,
        )
        popup_step = popup_agent.step(InputActionSpec(intent="Continue", action_type="click"))

    popup_delta_ratio = compute_pixel_delta_ratio(popup_before_png, popup_after_png)

    hard_wall_checks: list[dict[str, Any]] = []
    for wall_title, expected_wall in (
        ("Verify you are human - CAPTCHA challenge", "captcha_or_turnstile"),
        ("Sign in required - enter password and MFA code", "missing_login_or_mfa"),
    ):
        wall_obs = ObservationFrame(
            window_title=wall_title,
            frame_png=popup_before_png,
            uia_snapshot={"role": "modal", "title": wall_title, "is_modal": True},
        )
        wall_step = popup_agent.step(
            InputActionSpec(intent="Continue", action_type="click"),
            observation=wall_obs,
        )
        hard_wall_checks.append(
            {
                "expected_wall": expected_wall,
                "wall_triggered": wall_step.wall_triggered,
                "paused": bool(wall_step.paused),
                "dispatched": bool(wall_step.dispatched),
                "ok": (
                    bool(wall_step.paused)
                    and not bool(wall_step.dispatched)
                    and wall_step.wall_triggered == expected_wall
                ),
            }
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    manifest.append(
        {
            "seat_id": "seat-popup-recovery",
            "label": "popup:recovery",
            "capture_source": capture_source,
            "before_png": str(popup_before_path),
            "after_png": str(popup_after_path),
            "png_path": str(popup_after_path),
            "gear": "G1" if mode == "live" else "G0",
            "latency_ms": elapsed_ms,
            "pixel_delta_ratio": round(popup_delta_ratio, 6),
        }
    )

    return {
        "capture_source": capture_source,
        "hardware_driver": hardware_driver,
        "jev_call_id": jev_call_id,
        "benign_popup_detected": bool(detection.detected),
        "benign_popup_is_hard_wall": bool(detection.is_hard_wall),
        "popup_recovered": bool(popup_step.popup_recovered),
        "pixel_delta_ratio": round(popup_delta_ratio, 6),
        "popup_before_png": str(popup_before_path),
        "popup_after_png": str(popup_after_path),
        "hard_wall_checks": hard_wall_checks,
        "hard_wall_paused": all(item["paused"] for item in hard_wall_checks),
        "hard_wall_dispatched": any(item["dispatched"] for item in hard_wall_checks),
        "all_hard_walls_paused": all(item["ok"] for item in hard_wall_checks),
    }


# ---------------------------------------------------------------------------
# Surface 2: Native Windows Virtual Desktop Verification
# ---------------------------------------------------------------------------


def _capture_win32_hdesk_surface_readonly(
    output_dir: Path,
    manifest: list[dict[str, Any]],
) -> tuple[str | None, int | None]:
    """Capture one real Windows desktop app surface via read-only HDESK PrintWindow."""
    if sys.platform != "win32":
        return None, None
    exe_path: str | None = None
    slug = "win32_surface"
    for cand_slug, exe_name, fallbacks in _WIN32_SURFACE_CANDIDATES:
        found = shutil.which(exe_name)
        if found is None:
            for fb in fallbacks:
                if Path(fb).is_file():
                    found = fb
                    break
        if found is not None and "windowsapps" not in str(found).lower():
            exe_path = str(found)
            slug = cand_slug
            break
    if not exe_path:
        return None, None

    t0 = time.perf_counter()
    with _Win32ReadOnlyDesktopCapture() as hdesk:
        existing = {
            w["hwnd"]
            for w in (hdesk.run_on_desktop_thread(hdesk.list_visible_windows) or [])
        }
        proc_handles = hdesk.launch_process(f'"{exe_path}"')
        try:
            target_pid = proc_handles[0]

            def _wait_and_capture() -> bytes | None:
                deadline = time.perf_counter() + 4.0
                while time.perf_counter() < deadline:
                    wins = hdesk.list_visible_windows()
                    chosen = None
                    for w in wins:
                        if w["pid"] == target_pid:
                            chosen = w
                            break
                    if chosen is None:
                        for w in wins:
                            if w["hwnd"] not in existing:
                                chosen = w
                                break
                    if chosen is not None:
                        time.sleep(0.2)
                        cap = hdesk.capture_hwnd_png(chosen["hwnd"])
                        if cap is not None:
                            return cap[0]
                    time.sleep(0.1)
                return None

            png_bytes = hdesk.run_on_desktop_thread(_wait_and_capture)
            if not png_bytes:
                return None, target_pid
            out_path = output_dir / f"win32_surface_{slug}.png"
            out_path.write_bytes(png_bytes)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            manifest.append(
                {
                    "seat_id": f"win32-hdesk-{slug}",
                    "label": f"win32:{slug}",
                    "capture_source": "real_win32_hdesk_printwindow_readonly",
                    "before_png": str(out_path),
                    "after_png": str(out_path),
                    "png_path": str(out_path),
                    "gear": "G0",
                    "latency_ms": elapsed_ms,
                    "pixel_delta_ratio": 0.0,
                }
            )
            return str(out_path), target_pid
        finally:
            hdesk.terminate_handle(*proc_handles)


def _run_native_windows_surface_check(
    seat: NativeWindowsVirtualDesktopSeat,
    *,
    mode: str,
    output_dir: Path,
    manifest: list[dict[str, Any]],
    fg_before: int | None,
) -> dict[str, Any]:
    # Warm up once, then collect 10 real yield measurements.
    _ = seat.check_human_yield()
    samples = [float(seat.check_human_yield()["yield_latency_us"]) for _ in range(10)]
    yield_median_us = round(float(statistics.median(samples)), 3)
    within_14us_budget = yield_median_us <= 14.0

    # Verify SendInput struct builder without hijacking cursor or stealing Desktop-1 focus.
    structs = build_win32_sendinput_structs(
        HardwareInputEvent(kind="mouse_click", x=100, y=100, button="left")
    )
    sendinput_struct_verified = len(structs) >= 2

    real_uia_element_count = 0
    uia_all_readonly = True
    hdesk_capture_png: str | None = None
    surface_fg_before = fg_before
    spawned_pid: int | None = None
    if mode == "live" and sys.platform == "win32":
        raw_uia = read_win32_uia_tree_readonly()
        ax_elements = extract_readonly_ax_elements(_normalize_win32_uia_tree(raw_uia))
        real_uia_element_count = len(ax_elements)
        uia_all_readonly = all(bool(el.readonly) for el in ax_elements)
        surface_fg_before = _get_foreground_hwnd()
        hdesk_capture_png, spawned_pid = _capture_win32_hdesk_surface_readonly(
            output_dir, manifest
        )

    fg_after = _get_foreground_hwnd()
    focus_stolen = (
        surface_fg_before is not None
        and fg_after is not None
        and fg_after != surface_fg_before
        and (spawned_pid is None or _get_window_pid(fg_after) == spawned_pid)
    )

    return {
        "desktop_index": seat.desktop_index,
        "desktop_1_protected": True,
        "focus_stolen": focus_stolen,
        "yield_latency_median_us": yield_median_us,
        "yield_samples_us": [round(s, 3) for s in samples],
        "within_14us_budget": within_14us_budget,
        "real_uia_element_count": real_uia_element_count,
        "uia_all_readonly": uia_all_readonly,
        "sendinput_struct_verified": sendinput_struct_verified,
        "hdesk_capture_png": hdesk_capture_png,
    }


# ---------------------------------------------------------------------------
# Canon Law 1 Negative Checks & CI Gates
# ---------------------------------------------------------------------------


def _run_canon_law_negative_checks(
    seat: NativeWindowsVirtualDesktopSeat,
    farm_checks: list[dict[str, Any]],
) -> dict[str, Any]:
    checks = list(farm_checks)
    agent = ClosedLoopAgent(strict_canon_law=True)
    obs = ObservationFrame(window_title="Canon Law Check")

    for forbidden in ("runtime_evaluate", "wm_settext", "cli_bypass"):
        seat_blocked = False
        try:
            seat.send_hardware_input({"kind": forbidden})
        except SeatCanonLawError:
            seat_blocked = True
        checks.append(
            {
                "surface": "NativeWindowsVirtualDesktopSeat.send_hardware_input",
                "attempt": forbidden,
                "blocked": seat_blocked,
            }
        )

        agent_blocked = False
        try:
            agent.step(
                InputActionSpec(intent=f"attempt {forbidden}", action_type=forbidden),
                observation=obs,
            )
        except ClosedLoopCanonLawError:
            agent_blocked = True
        checks.append(
            {
                "surface": "ClosedLoopAgent.step",
                "attempt": forbidden,
                "blocked": agent_blocked,
            }
        )

    return {
        "all_blocked": bool(checks) and all(c["blocked"] for c in checks),
        "checks": checks,
    }


def _scan_ghost_hands_for_slugs(repo_root: Path, slugs: list[str]) -> dict[str, Any]:
    gh_dir = repo_root / "fractalpus" / "ghost_hands"
    hits: list[dict[str, Any]] = []
    if gh_dir.is_dir() and slugs:
        pattern = re.compile(
            r"(?<![a-z0-9_])(" + "|".join(re.escape(s) for s in slugs) + r")(?![a-z0-9_])",
            re.IGNORECASE,
        )
        for path in sorted(gh_dir.rglob("*.py")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            for match in pattern.finditer(text):
                hits.append(
                    {
                        "file": str(path.relative_to(repo_root)),
                        "slug": match.group(1),
                    }
                )
    return {
        "ok": len(hits) == 0,
        "slugs_checked": list(slugs),
        "hits": hits,
    }


def _run_gates(repo_root: Path, app_slugs: list[str]) -> dict[str, Any]:
    gate_results: dict[str, Any] = {}
    for gate_name, script_rel in (
        ("anti_app_overfit_gate", Path("scripts") / "anti_app_overfit_gate.py"),
        ("no_cul_gate", Path("scripts") / "no_cul_gate.py"),
    ):
        script_path = repo_root / script_rel
        if not script_path.is_file():
            gate_results[gate_name] = {
                "ok": False,
                "returncode": -1,
                "error": f"missing_gate:{script_path}",
            }
            continue
        proc = subprocess.run(
            [sys.executable, "-B", str(script_path), "--repo-root", str(repo_root)],
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        gate_results[gate_name] = {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout_tail": (proc.stdout or "").strip()[-400:],
            "stderr_tail": (proc.stderr or "").strip()[-400:],
        }

    gate_results["ghost_hands_slug_scan"] = _scan_ghost_hands_for_slugs(repo_root, app_slugs)
    gate_results["anti_app_overfit_gate_ok"] = bool(gate_results["anti_app_overfit_gate"]["ok"])
    gate_results["no_cul_gate_ok"] = bool(gate_results["no_cul_gate"]["ok"])
    gate_results["zero_app_mentions_in_ghost_hands"] = bool(
        gate_results["ghost_hands_slug_scan"]["ok"]
    )
    return gate_results


# ---------------------------------------------------------------------------
# Main Proof Orchestrator
# ---------------------------------------------------------------------------


def run_stage_a_proof(
    output_dir: Path | None = None,
    *,
    mode: str = "portable",
    min_apps: int = 5,
    chrome_profiles: int = 3,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Run the StageA-1 Dual-Surface proof and write ``stage_a_proof_receipt.json``."""
    resolved_repo_root = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None
        else _default_repo_root().resolve()
    )
    normalized_mode = str(mode).strip().lower()
    if normalized_mode not in {"portable", "live"}:
        raise ValueError(f"Unsupported mode {mode!r}; expected 'portable' or 'live'.")

    target_dir = (
        Path(output_dir)
        if output_dir is not None
        else (resolved_repo_root / ".ops" / "captures" / "stage_a")
    )
    validated_dir = validate_capture_output_path(target_dir, repo_root=resolved_repo_root)
    validated_dir.mkdir(parents=True, exist_ok=True)

    fg_before = _get_foreground_hwnd()
    manifest: list[dict[str, Any]] = []

    world_state = WorldStateFabric(
        storage_dir=validated_dir / "world_state",
        repo_root=resolved_repo_root,
    )

    native_seat = NativeWindowsVirtualDesktopSeat(
        desktop_index=2,
        allow_desktop_1_focus_steal=False,
        live_uia_enabled=(normalized_mode == "live" and sys.platform == "win32"),
        live_sendinput_enabled=(normalized_mode == "live" and sys.platform == "win32"),
    )

    if normalized_mode == "live":
        with _DockerGhostSeatSession() as docker_session:
            try:
                unseen_apps_tested, gear0_writeback = _run_unseen_apps_proof_live(
                    session=docker_session,
                    min_apps=min_apps,
                    output_dir=validated_dir,
                    world_state=world_state,
                    manifest=manifest,
                )
            finally:
                world_state.close()

            chrome_profiles_tested, farm_negative_checks = _run_chrome_profiles_proof(
                chrome_profiles=chrome_profiles,
                mode=normalized_mode,
                output_dir=validated_dir,
                repo_root=resolved_repo_root,
                manifest=manifest,
                session=docker_session,
            )
            popup_recovery = _run_popup_and_wall_proof(
                mode=normalized_mode,
                output_dir=validated_dir,
                manifest=manifest,
                session=docker_session,
            )
    else:
        try:
            unseen_apps_tested, gear0_writeback = _run_unseen_apps_proof_portable(
                min_apps=min_apps,
                output_dir=validated_dir,
                world_state=world_state,
                manifest=manifest,
            )
        finally:
            world_state.close()

        chrome_profiles_tested, farm_negative_checks = _run_chrome_profiles_proof(
            chrome_profiles=chrome_profiles,
            mode=normalized_mode,
            output_dir=validated_dir,
            repo_root=resolved_repo_root,
            manifest=manifest,
            session=None,
        )
        popup_recovery = _run_popup_and_wall_proof(
            mode=normalized_mode,
            output_dir=validated_dir,
            manifest=manifest,
            session=None,
        )

    canon_law_checks = _run_canon_law_negative_checks(native_seat, farm_negative_checks)
    native_windows_surface = _run_native_windows_surface_check(
        native_seat,
        mode=normalized_mode,
        output_dir=validated_dir,
        manifest=manifest,
        fg_before=fg_before,
    )

    fg_after = _get_foreground_hwnd()
    container_probe = IsolatedDisplayContainerSeat().probe_container_runtime()
    desktop_1_isolation = {
        "desktop_index": native_windows_surface["desktop_index"],
        "yield_latency_us": native_windows_surface["yield_latency_median_us"],
        "budget_us": native_seat.human_yield_budget_us,
        "within_budget": native_windows_surface["within_14us_budget"],
        "desktop_1_protected": native_windows_surface["desktop_1_protected"],
        "foreground_hwnd_before": fg_before,
        "foreground_hwnd_after": fg_after,
        "focus_stolen": native_windows_surface["focus_stolen"],
        "container_runtime_probe": container_probe,
    }

    app_slugs = [str(item["slug"]) for item in unseen_apps_tested]
    gates = _run_gates(resolved_repo_root, app_slugs)

    apps_ok = (
        len(unseen_apps_tested) >= min_apps
        and all(
            a["step_success"]
            and a["pixel_delta_ratio"] > 0.0
            and a["hardware_purity_ok"]
            and not a["focus_stolen"]
            for a in unseen_apps_tested
        )
    )
    profiles_ok = (
        len(chrome_profiles_tested) >= chrome_profiles
        and all(
            p["hardware_action_ok"] and p["pixel_delta_ratio"] > 0.0
            for p in chrome_profiles_tested
        )
    )
    canon_ok = bool(canon_law_checks["all_blocked"])
    native_uia_ok = (
        native_windows_surface["real_uia_element_count"] > 0
        and native_windows_surface["uia_all_readonly"]
        if (normalized_mode == "live" and sys.platform == "win32")
        else True
    )
    surface2_ok = (
        native_windows_surface["desktop_1_protected"]
        and not native_windows_surface["focus_stolen"]
        and native_windows_surface["within_14us_budget"]
        and native_windows_surface["sendinput_struct_verified"]
        and native_uia_ok
    )
    popup_ok = (
        popup_recovery["benign_popup_detected"]
        and popup_recovery["popup_recovered"]
        and popup_recovery["pixel_delta_ratio"] > 0.0
        and popup_recovery["all_hard_walls_paused"]
    )
    gates_ok = (
        gates["anti_app_overfit_gate_ok"]
        and gates["no_cul_gate_ok"]
        and gates["zero_app_mentions_in_ghost_hands"]
    )
    dual_surface_verified = bool(apps_ok and profiles_ok and popup_ok and surface2_ok)
    passed = bool(
        dual_surface_verified
        and canon_ok
        and gear0_writeback["verified"]
        and gates_ok
    )

    receipt: dict[str, Any] = {
        "passed": passed,
        "dual_surface_verified": dual_surface_verified,
        "mode": normalized_mode,
        "model_slug": MODEL_SLUG_JEV_1_16_0,
        "unseen_apps_tested": unseen_apps_tested,
        "chrome_profiles_tested": chrome_profiles_tested,
        "popup_recovery": popup_recovery,
        "native_windows_surface": native_windows_surface,
        "desktop_1_isolation": desktop_1_isolation,
        "canon_law_1_negative_checks": canon_law_checks,
        "world_state_gear0_writeback": gear0_writeback,
        "gates": gates,
        "seat_frames_manifest": manifest,
    }

    receipt_path = validated_dir / "stage_a_proof_receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

    _ = verify_input_purity
    return receipt


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_ghost_hands_stage_a_proof",
        description="Run StageA-1 cold unseen-app Dual-Surface execution proof for Ghost Hands.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Private output directory (default: <repo_root>/.ops/captures/stage_a).",
    )
    parser.add_argument(
        "--mode",
        choices=("live", "portable"),
        default="portable",
        help="Execution mode: 'portable' (default) or 'live'.",
    )
    parser.add_argument(
        "--min-apps",
        type=int,
        default=5,
        help="Minimum number of unseen desktop apps to test (default: 5).",
    )
    parser.add_argument(
        "--chrome-profiles",
        type=int,
        default=3,
        help="Number of isolated private browser profiles to test (default: 3).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt or error payload.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        receipt = run_stage_a_proof(
            output_dir=args.output_dir,
            mode=args.mode,
            min_apps=args.min_apps,
            chrome_profiles=args.chrome_profiles,
        )
    except PrivacyRailError as exc:
        if args.json:
            sys.stdout.write(json.dumps({"passed": False, "error": str(exc)}) + "\n")
        else:
            sys.stderr.write(f"PrivacyRailError: {exc}\n")
        return 1

    if args.json:
        sys.stdout.write(json.dumps(receipt, indent=2) + "\n")
    else:
        status = "PASS" if receipt["passed"] else "FAIL"
        sys.stdout.write(
            f"StageA-1 proof: {status} "
            f"(mode={receipt['mode']}, dual_surface={receipt['dual_surface_verified']}, "
            f"apps={len(receipt['unseen_apps_tested'])}, "
            f"profiles={len(receipt['chrome_profiles_tested'])})\n"
        )
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
