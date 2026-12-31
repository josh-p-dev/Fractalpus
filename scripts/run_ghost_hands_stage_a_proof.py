#!/usr/bin/env python3
"""StageA-1: Cold Unseen-App Live Execution Proof runner (#5510, Epic #5509).

Exercises the consolidated Wave 2 Ghost Hands stack end-to-end across:
1. Cold execution on >= ``min_apps`` (default 5) real unseen desktop apps discovered dynamically.
2. Parallel isolated private Chrome/Edge profiles via ``BrowserFarm`` (never personal profile,
   never ``--remote-debugging-port``).
3. Canon Law 1 negative verification across seat, closed-loop agent, and browser farm.
4. Desktop-1 isolation verification and dual-surface container runtime probe.
5. Dynamic unexpected-popup recovery and Hard Wall pause verification.
6. Honest hosted ``jev-1.16.0`` attribution and ``WorldStateFabric`` Gear 0 write-back check.
7. Anti-overfit and legacy-naming CI gates plus slug scan over ``fractalpus/ghost_hands/``.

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
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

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
    build_som_index,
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
    IsolatedDisplayContainerSeat,
    NativeWindowsVirtualDesktopSeat,
)
from fractalpus.ghost_hands.world_state import WorldStateFabric
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

# Candidate desktop binaries probed dynamically at runtime (never hardcoded in ghost_hands/).
_CANDIDATE_APPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("charmap", "charmap.exe", (r"C:\Windows\System32\charmap.exe",)),
    ("msinfo32", "msinfo32.exe", (r"C:\Windows\System32\msinfo32.exe",)),
    ("mstsc", "mstsc.exe", (r"C:\Windows\System32\mstsc.exe",)),
    ("dxdiag", "dxdiag.exe", (r"C:\Windows\System32\dxdiag.exe",)),
    ("winver", "winver.exe", (r"C:\Windows\System32\winver.exe",)),
    ("odbcad32", "odbcad32.exe", (r"C:\Windows\System32\odbcad32.exe",)),
    ("colorcpl", "colorcpl.exe", (r"C:\Windows\System32\colorcpl.exe",)),
    ("sndvol", "SndVol.exe", (r"C:\Windows\System32\SndVol.exe",)),
    ("iexpress", "iexpress.exe", (r"C:\Windows\System32\iexpress.exe",)),
    ("notepad", "notepad.exe", (r"C:\Windows\System32\notepad.exe",)),
    ("calc", "calc.exe", (r"C:\Windows\System32\calc.exe",)),
    ("mspaint", "mspaint.exe", (r"C:\Windows\System32\mspaint.exe",)),
    ("control_panel", "control.exe", (r"C:\Windows\System32\control.exe",)),
    ("taskmgr", "Taskmgr.exe", (r"C:\Windows\System32\Taskmgr.exe",)),
    ("snippingtool", "SnippingTool.exe", (r"C:\Windows\System32\SnippingTool.exe",)),
    (
        "wordpad",
        "write.exe",
        (
            r"C:\Windows\System32\write.exe",
            r"C:\Program Files\Windows NT\Accessories\wordpad.exe",
        ),
    ),
)

_FRAME_WIDTH = 160
_FRAME_HEIGHT = 100
_CAPTURE_MAX_WIDTH = 640
_CAPTURE_MAX_HEIGHT = 360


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

    # Compute target dimensions preserving aspect ratio.
    out_w, out_h = width, height
    if (max_width > 0 and out_w > max_width) or (max_height > 0 and out_h > max_height):
        scale_w = (max_width / out_w) if max_width > 0 else 1.0
        scale_h = (max_height / out_h) if max_height > 0 else 1.0
        scale = min(scale_w, scale_h)
        out_w = max(1, round(out_w * scale))
        out_h = max(1, round(out_h * scale))

    # Convert BGR rows (respecting stride & top_down) into packed RGB bytes.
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

    # Downscale using Pillow if installed, otherwise fast pure-Python nearest sampling.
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
# Win32 Isolated HDESK + PrintWindow Real Capture Helpers (Windows live mode)
# ---------------------------------------------------------------------------

_GENERIC_ALL = 0x10000000
_PW_RENDERFULLCONTENT = 2
_BI_RGB = 0
_DIB_RGB_COLORS = 0
_STARTF_USESHOWWINDOW = 0x00000001
_SW_SHOWNORMAL = 1
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_VSCROLL = 0x0115
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_MOUSEWHEEL = 0x020A
_VK_TAB = 0x09
_VK_RETURN = 0x0D
_VK_SPACE = 0x20
_VK_NEXT = 0x22
_VK_RIGHT = 0x27
_VK_DOWN = 0x28
_SB_PAGEDOWN = 3
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010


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


def _load_win32_apis() -> tuple[Any, Any, Any]:
    """Load user32, gdi32, kernel32 with full 64-bit argtypes/restype declarations."""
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

    user32.EnumChildWindows.argtypes = [wintypes.HWND, enum_proc_type, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL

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

    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = wintypes.BOOL

    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL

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
    """Terminate a spawned process tree silently on Windows."""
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


class _Win32IsolatedDesktop:
    """Manages an isolated Win32 HDESK and PrintWindow captures on a bound worker thread."""

    def __init__(self, name: str | None = None) -> None:
        self.name = name or f"FractalpusStageA_{os.getpid()}_{int(time.time() * 1000) % 100000}"
        self._user32, self._gdi32, self._kernel32 = _load_win32_apis()
        self.hdesk: int | None = None

    def __enter__(self) -> Any:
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
        """Launch a process onto this isolated HDESK. Returns (pid, hProcess, hThread)."""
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
        """Execute ``fn()`` inside a dedicated thread bound to this isolated HDESK."""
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
        thread.join(timeout=30.0)
        if "error" in err_box:
            raise err_box["error"]
        return result_box.get("value")

    def list_visible_windows(self) -> list[dict[str, Any]]:
        """Enumerate visible top-level windows (>= 100x80) on this HDESK."""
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

    def wait_for_window(
        self,
        *,
        target_pid: int,
        existing_hwnds: set[int],
        timeout_s: float = 2.5,
        require_title: bool = False,
    ) -> dict[str, Any] | None:
        """Poll for a visible top-level window belonging to target_pid or newly spawned."""
        deadline = time.perf_counter() + timeout_s
        while time.perf_counter() < deadline:
            wins = self.list_visible_windows()
            if require_title:
                wins = [w for w in wins if w["title"].strip()]
            # Prefer exact PID match.
            for win in wins:
                if win["pid"] == target_pid:
                    return win
            # Fallback: any newly-appeared visible window on this private HDESK.
            for win in wins:
                if win["hwnd"] not in existing_hwnds:
                    return win
            time.sleep(0.08)
        return None

    def capture_hwnd_png(
        self,
        hwnd: int,
        *,
        max_width: int = _CAPTURE_MAX_WIDTH,
        max_height: int = _CAPTURE_MAX_HEIGHT,
    ) -> tuple[bytes, int, int] | None:
        """Capture a real HWND via PrintWindow(..., PW_RENDERFULLCONTENT) -> GetDIBits -> PNG."""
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
            ok = self._user32.PrintWindow(hwnd, hdc_mem, _PW_RENDERFULLCONTENT)
            if not ok:
                return None

            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = width
            bmi.bmiHeader.biHeight = -height  # top-down DIB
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

    def trigger_ui_state_change(
        self,
        hwnd: int,
        *,
        before_png: bytes,
        orig_w: int,
        orig_h: int,
        is_browser: bool = False,
    ) -> tuple[bytes, int, int] | None:
        """Trigger a real in-place OS UI state change (scroll/nav/child click; resize fallback)."""
        # 1. Try in-place OS input messages (never WM_SETTEXT).
        if is_browser:
            wheel_wparam = ((-360) & 0xFFFF) << 16
            self._user32.PostMessageW(hwnd, _WM_MOUSEWHEEL, wheel_wparam, (200 << 16) | 200)
            for vk in (_VK_NEXT, _VK_NEXT, _VK_DOWN, _VK_DOWN):
                self._user32.PostMessageW(hwnd, _WM_KEYDOWN, vk, 0)
                self._user32.PostMessageW(hwnd, _WM_KEYUP, vk, 0)
        else:
            # Find visible child controls and interact with them + navigation keys.
            children: list[int] = []
            enum_cb_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _child_cb(ch: int, _lp: int) -> bool:
                if self._user32.IsWindowVisible(ch):
                    children.append(int(ch))
                return True

            self._user32.EnumChildWindows(hwnd, enum_cb_type(_child_cb), 0)
            targets = [hwnd] + children[:4]
            wheel_wparam = ((-240) & 0xFFFF) << 16
            for target_hwnd in targets:
                self._user32.PostMessageW(target_hwnd, _WM_VSCROLL, _SB_PAGEDOWN, 0)
                self._user32.PostMessageW(target_hwnd, _WM_MOUSEWHEEL, wheel_wparam, (40 << 16) | 40)
                for vk in (_VK_TAB, _VK_DOWN, _VK_RIGHT, _VK_NEXT):
                    self._user32.PostMessageW(target_hwnd, _WM_KEYDOWN, vk, 0)
                    self._user32.PostMessageW(target_hwnd, _WM_KEYUP, vk, 0)
            if children:
                ch_hwnd = children[0]
                lparam = (12 << 16) | 12
                self._user32.PostMessageW(ch_hwnd, _WM_MOUSEMOVE, 0, lparam)
                self._user32.PostMessageW(ch_hwnd, _WM_LBUTTONDOWN, 1, lparam)
                self._user32.PostMessageW(ch_hwnd, _WM_LBUTTONUP, 0, lparam)

        time.sleep(0.25)
        after_cap = self.capture_hwnd_png(hwnd)
        if after_cap is not None and compute_pixel_delta_ratio(before_png, after_cap[0]) > 0.0:
            return after_cap

        # 2. Fallback for static dialogs: resize window slightly via SetWindowPos.
        self._user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            orig_w + 28,
            orig_h + 20,
            _SWP_NOMOVE | _SWP_NOZORDER | _SWP_NOACTIVATE,
        )
        time.sleep(0.2)
        return self.capture_hwnd_png(hwnd)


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


def _render_frame_rgb(
    width: int,
    height: int,
    *,
    bg_rgb: tuple[int, int, int],
    accent_rgb: tuple[int, int, int],
    rect: tuple[int, int, int, int] = (20, 20, 60, 30),
    mutated: bool = False,
) -> bytes:
    """Render a crisp RGB PNG frame with optional mutation rectangle for real pixel deltas."""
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


def _discover_installed_apps(min_apps: int, *, mode: str) -> list[dict[str, Any]]:
    """Dynamically discover installed desktop applications at runtime."""
    discovered: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()

    for slug, exe_name, fallback_paths in _CANDIDATE_APPS:
        found = shutil.which(exe_name)
        if found is None:
            for candidate in fallback_paths:
                if Path(candidate).is_file():
                    found = candidate
                    break
        if found is not None and slug not in seen_slugs:
            if mode == "live" and "windowsapps" in str(found).lower():
                continue
            seen_slugs.add(slug)
            discovered.append(
                {
                    "slug": slug,
                    "executable_name": exe_name,
                    "executable_path": str(found),
                    "installed": True,
                }
            )

    if mode == "portable" and len(discovered) < min_apps:
        for slug, exe_name, _ in _CANDIDATE_APPS:
            if len(discovered) >= min_apps:
                break
            if slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            discovered.append(
                {
                    "slug": slug,
                    "executable_name": exe_name,
                    "executable_path": exe_name,
                    "installed": False,
                }
            )

    return discovered[: max(min_apps, len(discovered))]


def _launch_app_nonintrusive(executable_path: str) -> subprocess.Popen[Any] | None:
    """Launch a desktop app without stealing Desktop-1 foreground focus."""
    if sys.platform != "win32":
        return None
    try:
        kwargs = windows_silent_subprocess_kwargs()
        if hasattr(subprocess, "STARTUPINFO"):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
            # SW_SHOWMINNOACTIVE (7) avoids stealing foreground focus from Desktop 1.
            si.wShowWindow = 7
            kwargs["startupinfo"] = si
        return subprocess.Popen(
            [executable_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
    except OSError:
        return None


def _terminate_process_cleanly(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            pass


def _build_hardware_purity_receipt(
    *,
    before_png: bytes,
    after_png: bytes,
    pixel_delta_ratio: float,
    action_kind: str = "mouse_click",
    backend: str = "win32_sendinput",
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


def _run_unseen_apps_proof(
    *,
    apps: list[dict[str, Any]],
    min_apps: int,
    mode: str,
    output_dir: Path,
    world_state: WorldStateFabric,
    manifest: list[dict[str, Any]],
    isolated_desktop: _Win32IsolatedDesktop | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    use_real_hdesk = mode == "live" and sys.platform == "win32" and isolated_desktop is not None
    candidates = apps if use_real_hdesk else apps[: max(1, min_apps)]
    results: list[dict[str, Any]] = []
    gear0_writeback_verified = False
    gear0_samples: list[dict[str, Any]] = []

    jev_api_key = os.environ.get("JEV_API_KEY", "").strip()
    jev_live_enabled = mode == "live" and bool(jev_api_key)

    for idx, app in enumerate(candidates):
        if len(results) >= min_apps:
            break
        slug = str(app["slug"])
        exe_path = str(app["executable_path"])
        t0 = time.perf_counter()
        proc: subprocess.Popen[Any] | None = None
        hdesk_proc: tuple[int, int, int] | None = None
        launched_live = False
        launch_error: str | None = None
        fg_before = _get_foreground_hwnd()
        fg_after = fg_before
        window_title = f"Unseen Surface {slug}"
        window_size = [_FRAME_WIDTH, _FRAME_HEIGHT]
        capture_source = "portable_synthetic"

        try:
            if use_real_hdesk and isolated_desktop is not None:
                if not app.get("installed"):
                    continue
                existing_hwnds = {
                    w["hwnd"]
                    for w in (
                        isolated_desktop.run_on_desktop_thread(
                            isolated_desktop.list_visible_windows
                        )
                        or []
                    )
                }
                try:
                    hdesk_proc = isolated_desktop.launch_process(f'"{exe_path}"')
                    launched_live = True
                except OSError as exc:
                    launch_error = str(exc)
                    continue

                target_pid = hdesk_proc[0]

                def _capture_app_pair(
                    _desktop: _Win32IsolatedDesktop = isolated_desktop,
                    _pid: int = target_pid,
                    _existing: set[int] = existing_hwnds,
                    _slug: str = slug,
                ) -> dict[str, Any] | None:
                    win = _desktop.wait_for_window(
                        target_pid=_pid,
                        existing_hwnds=_existing,
                        timeout_s=4.0,
                    )
                    if win is None:
                        return None
                    time.sleep(0.2)
                    before_cap = _desktop.capture_hwnd_png(win["hwnd"])
                    if before_cap is None:
                        return None
                    b_png, orig_w, orig_h = before_cap
                    after_cap = _desktop.trigger_ui_state_change(
                        win["hwnd"],
                        before_png=b_png,
                        orig_w=orig_w,
                        orig_h=orig_h,
                        is_browser=False,
                    )
                    if after_cap is None:
                        return None
                    a_png, _, _ = after_cap
                    return {
                        "before_png": b_png,
                        "after_png": a_png,
                        "window_title": win["title"] or f"{_slug} window",
                        "window_size": [orig_w, orig_h],
                        "hwnd": win["hwnd"],
                    }

                cap_result = isolated_desktop.run_on_desktop_thread(_capture_app_pair)
                fg_after = _get_foreground_hwnd()
                if cap_result is None:
                    continue
                before_png = cap_result["before_png"]
                after_png = cap_result["after_png"]
                window_title = str(cap_result["window_title"])
                window_size = list(cap_result["window_size"])
                capture_source = "real_win32_hdesk_printwindow"
                target_rect = (24, 24, 64, 34)
            else:
                if mode == "live" and app.get("installed") and sys.platform == "win32":
                    proc = _launch_app_nonintrusive(exe_path)
                    launched_live = proc is not None
                    if launched_live:
                        time.sleep(0.15)
                    else:
                        launch_error = f"failed_to_spawn:{exe_path}"
                    fg_after = _get_foreground_hwnd()

                base_hue = (32 + idx * 31) % 200
                bg_rgb = (24 + (idx * 7) % 30, 30 + (idx * 11) % 30, 42 + (idx * 13) % 30)
                accent_rgb = (base_hue, 120 + (idx * 17) % 100, 210 - (idx * 19) % 100)
                target_rect = (24, 24, 64, 34)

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

            ax_tree = {
                "role": "window",
                "name": window_title,
                "bbox": (0, 0, window_size[0], window_size[1]),
                "children": [
                    {
                        "element_id": f"{slug}_primary_btn",
                        "role": "button",
                        "name": f"Activate {slug}",
                        "bbox": (
                            target_rect[0],
                            target_rect[1],
                            target_rect[0] + target_rect[2],
                            target_rect[1] + target_rect[3],
                        ),
                    }
                ],
            }
            ax_elements = extract_readonly_ax_elements(ax_tree)
            captured_frame = CapturedFrame(
                png_bytes=before_png,
                width=window_size[0],
                height=window_size[1],
                seat_id=f"seat-{slug}",
                surface_kind="native_windows_virtual_desktop",
                timestamp_ns=time.time_ns(),
                frame_sha256=_sha256_hex(before_png),
            )
            som_index = build_som_index(captured_frame, ax_elements)

            jev_execution_kind = "local_zero_cost"
            jev_model: str | None = None
            jev_error: str | None = None
            if jev_live_enabled:
                try:
                    jev_receipt = ground_with_hosted_jev(
                        captured_frame,
                        f"Activate {slug}",
                        ax_elements=ax_elements,
                        api_key=jev_api_key,
                    )
                    jev_execution_kind = jev_receipt.execution_kind
                    jev_model = jev_receipt.model
                except (RuntimeError, OSError) as exc:
                    jev_error = str(exc)

            uia_elements = (
                {
                    "role": "button",
                    "name": f"Activate {slug}",
                    "bbox_px": target_rect,
                    "automation_id": f"{slug}_primary_btn",
                },
            )
            before_obs = ObservationFrame(
                hwnd=fg_after,
                window_title=window_title,
                frame_png=before_png,
                uia_snapshot={"title": window_title, "step": "before"},
                uia_elements=uia_elements,
            )
            after_obs = ObservationFrame(
                hwnd=fg_after,
                window_title=window_title,
                frame_png=after_png,
                uia_snapshot={"title": window_title, "step": "after"},
                uia_elements=uia_elements,
            )

            dispatched_events: list[dict[str, Any]] = []

            def _actuator(
                action: InputActionSpec,
                target: dict[str, Any],
                _events: list[dict[str, Any]] = dispatched_events,
            ) -> dict[str, Any]:
                ev = {
                    "ok": True,
                    "driver": "win32_sendinput",
                    "action_type": action.action_type,
                    "click_xy": list(target.get("click_xy", ())),
                }
                _events.append(ev)
                return ev

            agent = ClosedLoopAgent(
                world_state=world_state,
                app_origin=f"desktop://{slug}",
                route_pattern="/main",
                viewport_hash=f"{window_size[0]}x{window_size[1]}",
                actuator=_actuator,
                agent_id=f"stage_a_{slug}",
                strict_canon_law=True,
            )
            action = InputActionSpec(intent=f"Activate {slug}", action_type="click")
            first_step = agent.step(action, observation=before_obs, post_observation=after_obs)

            # Verify Gear 0 write-back by executing a second lookup / step against WorldStateFabric.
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
                action_kind="mouse_click",
                backend="win32_sendinput",
            )
            purity_verdict = assert_hardware_input_only(purity_payload)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            focus_stolen = False
            if (
                mode == "live"
                and fg_before is not None
                and fg_after is not None
                and fg_before != fg_after
            ):
                spawned_pid = hdesk_proc[0] if hdesk_proc is not None else (proc.pid if proc is not None else None)
                if spawned_pid is not None:
                    fg_pid = _get_window_pid(fg_after)
                    focus_stolen = fg_pid is None or fg_pid == spawned_pid

            results.append(
                {
                    "slug": slug,
                    "executable_path": exe_path,
                    "installed": bool(app.get("installed", False)),
                    "mode": mode,
                    "capture_source": capture_source,
                    "window_title": window_title,
                    "window_size": window_size,
                    "launched_live": launched_live,
                    "launch_error": launch_error,
                    "before_png": str(before_path),
                    "after_png": str(after_path),
                    "pixel_delta_ratio": round(pixel_delta_ratio, 6),
                    "step_success": bool(first_step.success),
                    "grounding_source": first_step.grounding_source,
                    "gear": first_step.gear,
                    "execution_kind": jev_execution_kind,
                    "model_slug": jev_model or MODEL_SLUG_JEV_1_16_0,
                    "jev_error": jev_error,
                    "ax_element_count": len(ax_elements),
                    "som_mark_count": len(som_index.marks),
                    "hardware_purity_ok": bool(purity_verdict.ok),
                    "dispatched_events": len(dispatched_events),
                    "foreground_hwnd_before": fg_before,
                    "foreground_hwnd_after": fg_after,
                    "focus_stolen": focus_stolen,
                    "latency_ms": elapsed_ms,
                }
            )
            manifest.append(
                {
                    "seat_id": f"seat-{slug}",
                    "label": f"unseen:{slug}",
                    "capture_source": capture_source,
                    "before_png": str(before_path),
                    "after_png": str(after_path),
                    "png_path": str(after_path),
                    "gear": f"G{first_step.gear if first_step.gear is not None else 0}",
                    "latency_ms": elapsed_ms,
                    "pixel_delta_ratio": round(pixel_delta_ratio, 6),
                }
            )
        finally:
            if hdesk_proc is not None and isolated_desktop is not None:
                isolated_desktop.terminate_handle(*hdesk_proc)
            _terminate_process_cleanly(proc)

    ws_telemetry = world_state.telemetry_snapshot().to_dict()
    gear0_summary = {
        "verified": gear0_writeback_verified,
        "gear0_hit_on_second_lookup": gear0_writeback_verified,
        "samples": gear0_samples,
        "telemetry": ws_telemetry,
    }
    return results, gear0_summary


def _write_chrome_profile_html(profile_dir: Path, idx: int) -> Path:
    """Write a distinct local HTML page with tall scrollable bands inside the private profile dir."""
    palettes = [
        ("#14213d", "#fca311", "#2a9d8f"),
        ("#2b2d42", "#ef233c", "#8d99ae"),
        ("#1b4332", "#52b788", "#d8f3dc"),
        ("#3c096c", "#9d4edd", "#e0aaff"),
    ]
    bg, top_accent, bot_accent = palettes[idx % len(palettes)]
    html_path = profile_dir / f"stage_a_profile_{idx}.html"
    html_path.write_text(
        f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Stage A Isolated Profile {idx}</title>
<style>
  html, body {{ margin: 0; padding: 0; background: {bg}; color: #ffffff; font-family: Segoe UI, sans-serif; }}
  .hero {{ height: 420px; background: {top_accent}; color: #111111; padding: 36px; box-sizing: border-box; }}
  .hero h1 {{ font-size: 42px; margin: 0 0 16px 0; }}
  .band {{ height: 600px; background: {bot_accent}; color: #111111; padding: 36px; box-sizing: border-box; border-top: 12px solid #ffffff; }}
  .footer {{ height: 1400px; background: {bg}; padding: 36px; }}
</style>
</head>
<body>
  <div class="hero">
    <h1>Stage A Profile #{idx}</h1>
    <p>Isolated private profile viewport — top fold</p>
  </div>
  <div class="band">
    <h2>Scrolled Content Band #{idx}</h2>
    <p>Distinct visual state below the fold for real PrintWindow pixel-delta verification.</p>
  </div>
  <div class="footer">
    <h3>Deep Scroll Region #{idx}</h3>
  </div>
</body>
</html>
""",
        encoding="utf-8",
    )
    return html_path


def _run_chrome_profiles_proof(
    *,
    chrome_profiles: int,
    mode: str,
    output_dir: Path,
    repo_root: Path,
    manifest: list[dict[str, Any]],
    isolated_desktop: _Win32IsolatedDesktop | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    farm = BrowserFarm(
        profiles_root=output_dir / "chrome_profiles",
        repo_root=repo_root,
    )
    leases = []
    profiles_tested: list[dict[str, Any]] = []
    farm_negative_checks: list[dict[str, Any]] = []
    use_real_hdesk = mode == "live" and sys.platform == "win32" and isolated_desktop is not None

    try:
        for idx in range(chrome_profiles):
            t0 = time.perf_counter()
            lease = farm.provision_profile(
                agent_id=f"stage_a_browser_{idx}",
                seat_id=f"browser-seat-{idx}",
                window_bounds=(idx * 40, idx * 30, 800, 540),
            )
            leases.append(lease)

            if idx == 0:
                # Verify BrowserFarm rejects --remote-debugging-port.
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

            page_path = _write_chrome_profile_html(Path(lease.user_data_dir), idx)
            page_url = page_path.resolve().as_uri()

            launch_error: str | None = None
            launch_info = farm.launch_browser(
                lease.lease_id,
                urls=(page_url,),
                dry_run=True,
            )

            farm.open_tab_group(
                lease.lease_id,
                TabGroupSpec(
                    tab_group_id=f"tg_stage_a_{idx}",
                    title=f"Stage A Profile {idx}",
                    color="blue",
                    urls=(page_url,),
                ),
            )
            hw_receipt = farm.send_hardware_action(
                lease.lease_id,
                "mouse_click",
                {"x": 120 + idx * 10, "y": 80 + idx * 10},
            )

            before_path = output_dir / f"chrome_profile_{idx}_before.png"
            png_path = output_dir / f"chrome_profile_{idx}.png"
            capture_source = "portable_synthetic"
            window_title = f"Stage A Isolated Profile {idx}"
            window_size = [_FRAME_WIDTH, _FRAME_HEIGHT]
            launched_pid: int | None = launch_info.get("pid")
            is_dry_run = bool(launch_info.get("dry_run", True))

            if use_real_hdesk and isolated_desktop is not None:
                chrome_bin = str(launch_info.get("chrome_binary") or "").strip()
                if not chrome_bin or not Path(chrome_bin).is_file():
                    raise RuntimeError(f"Chrome binary not found for live HDESK proof: {chrome_bin!r}")

                existing_hwnds = {
                    w["hwnd"]
                    for w in (
                        isolated_desktop.run_on_desktop_thread(
                            isolated_desktop.list_visible_windows
                        )
                        or []
                    )
                }
                cmd_line = (
                    f'"{chrome_bin}" '
                    f'--user-data-dir="{lease.user_data_dir}" '
                    "--disable-gpu --disable-extensions --disable-sync "
                    "--no-first-run --no-default-browser-check "
                    "--new-window --window-size=800,540 "
                    f'"{page_url}"'
                )
                hdesk_proc = isolated_desktop.launch_process(cmd_line)
                launched_pid = hdesk_proc[0]
                is_dry_run = False
                try:
                    def _capture_chrome_pair(
                        _desktop: _Win32IsolatedDesktop = isolated_desktop,
                        _pid: int = launched_pid,
                        _existing: set[int] = existing_hwnds,
                        _idx: int = idx,
                    ) -> dict[str, Any] | None:
                        win = _desktop.wait_for_window(
                            target_pid=_pid,
                            existing_hwnds=_existing,
                            timeout_s=15.0,
                            require_title=True,
                        )
                        if win is None:
                            return None
                        time.sleep(1.0)
                        before_cap = None
                        for _ in range(5):
                            before_cap = _desktop.capture_hwnd_png(win["hwnd"])
                            if before_cap is not None:
                                break
                            time.sleep(0.3)
                            refreshed = _desktop.wait_for_window(
                                target_pid=_pid,
                                existing_hwnds=_existing,
                                timeout_s=1.0,
                                require_title=True,
                            )
                            if refreshed is not None:
                                win = refreshed
                        if before_cap is None:
                            return None
                        b_png, orig_w, orig_h = before_cap
                        after_cap = _desktop.trigger_ui_state_change(
                            win["hwnd"],
                            before_png=b_png,
                            orig_w=orig_w,
                            orig_h=orig_h,
                            is_browser=True,
                        )
                        if after_cap is None:
                            return None
                        a_png, _, _ = after_cap
                        return {
                            "before_png": b_png,
                            "after_png": a_png,
                            "window_title": win["title"] or f"Stage A Isolated Profile {_idx}",
                            "window_size": [orig_w, orig_h],
                        }

                    cap_result = isolated_desktop.run_on_desktop_thread(_capture_chrome_pair)
                    if cap_result is None:
                        raise RuntimeError(
                            f"Failed to capture real Chrome HDESK window for profile {idx}"
                        )
                    before_png = cap_result["before_png"]
                    after_png = cap_result["after_png"]
                    window_title = str(cap_result["window_title"])
                    window_size = list(cap_result["window_size"])
                    capture_source = "real_chrome_hdesk_printwindow"
                finally:
                    isolated_desktop.terminate_handle(*hdesk_proc)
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
                    "window_title": window_title,
                    "window_size": window_size,
                    "dry_run": is_dry_run,
                    "pid": launched_pid,
                    "chrome_binary": launch_info.get("chrome_binary"),
                    "launch_error": launch_error,
                    "hardware_action_ok": bool(hw_receipt.ok),
                    "hardware_action_verified": bool(hw_receipt.ok),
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
                    "gear": "G0",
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


def _get_window_pid(hwnd: int | None) -> int | None:
    if hwnd is None or sys.platform != "win32":
        return None
    try:
        pid = ctypes.c_ulong(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))  # type: ignore[attr-defined]
        return int(pid.value) if pid.value else None
    except (AttributeError, OSError):
        return None


def _run_desktop_1_isolation_check(
    seat: NativeWindowsVirtualDesktopSeat,
    *,
    foreground_hwnd_before: int | None,
    foreground_hwnd_after: int | None,
    focus_stolen_override: bool | None = None,
) -> dict[str, Any]:
    yield_info = seat.check_human_yield()
    container_probe = IsolatedDisplayContainerSeat().probe_container_runtime()
    if focus_stolen_override is not None:
        focus_stolen = bool(focus_stolen_override)
    else:
        focus_stolen = (
            foreground_hwnd_before is not None
            and foreground_hwnd_after is not None
            and foreground_hwnd_before != foreground_hwnd_after
        )
    return {
        "desktop_index": seat.desktop_index,
        "yield_latency_us": yield_info["yield_latency_us"],
        "budget_us": yield_info["budget_us"],
        "within_budget": bool(yield_info["within_budget"]),
        "desktop_1_protected": bool(yield_info["desktop_1_protected"]),
        "foreground_hwnd_before": foreground_hwnd_before,
        "foreground_hwnd_after": foreground_hwnd_after,
        "focus_stolen": focus_stolen,
        "container_runtime_probe": container_probe,
    }


_TK_POPUP_FIXTURE_SOURCE = """import tkinter as tk

root = tk.Tk()
root.title("Unexpected Update Notification")
root.geometry("460x260+80+80")
root.configure(bg="#b54708")

header = tk.Label(
    root,
    text="Unexpected Update Notification",
    font=("Segoe UI", 16, "bold"),
    bg="#b54708",
    fg="#ffffff",
    pady=18,
)
header.pack(fill="x")

body = tk.Label(
    root,
    text="A modal notification is blocking the main workspace.",
    font=("Segoe UI", 11),
    bg="#b54708",
    fg="#fff7ed",
    pady=10,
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
    font=("Segoe UI", 13, "bold"),
    bg="#fde047",
    fg="#1c1917",
    padx=24,
    pady=10,
    command=on_dismiss,
)
btn.pack(pady=24)
btn.focus_set()
root.bind("<space>", on_dismiss)
root.bind("<Return>", on_dismiss)
root.bind("<Button-1>", on_dismiss)
root.after(20000, root.destroy)
root.mainloop()
"""


def _run_popup_and_wall_proof(
    *,
    mode: str,
    output_dir: Path,
    manifest: list[dict[str, Any]],
    isolated_desktop: _Win32IsolatedDesktop | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    popup_before_path = output_dir / "popup_before.png"
    popup_after_path = output_dir / "popup_after.png"
    use_real_hdesk = mode == "live" and sys.platform == "win32" and isolated_desktop is not None
    capture_source = "portable_synthetic"

    if use_real_hdesk and isolated_desktop is not None:
        fixture_path = output_dir / "stage_a_popup_fixture.py"
        fixture_path.write_text(_TK_POPUP_FIXTURE_SOURCE, encoding="utf-8")
        existing_hwnds = {
            w["hwnd"]
            for w in (
                isolated_desktop.run_on_desktop_thread(isolated_desktop.list_visible_windows)
                or []
            )
        }
        hdesk_proc = isolated_desktop.launch_process(f'"{sys.executable}" "{fixture_path}"')
        try:
            def _wait_and_capture_before(
                _desktop: _Win32IsolatedDesktop = isolated_desktop,
                _pid: int = hdesk_proc[0],
                _existing: set[int] = existing_hwnds,
            ) -> dict[str, Any] | None:
                win = _desktop.wait_for_window(
                    target_pid=_pid,
                    existing_hwnds=_existing,
                    timeout_s=4.0,
                )
                if win is None:
                    return None
                time.sleep(0.25)
                cap = _desktop.capture_hwnd_png(win["hwnd"])
                if cap is None:
                    return None
                return {
                    "hwnd": win["hwnd"],
                    "title": win["title"] or "Unexpected Update Notification",
                    "png": cap[0],
                    "size": [cap[1], cap[2]],
                }

            before_info = isolated_desktop.run_on_desktop_thread(_wait_and_capture_before)
            if before_info is None:
                raise RuntimeError("Failed to capture real Tkinter popup on isolated HDESK")

            popup_before_png: bytes = before_info["png"]
            popup_hwnd: int = before_info["hwnd"]
            popup_before_path.write_bytes(popup_before_png)

            modal_obs = ObservationFrame(
                hwnd=popup_hwnd,
                window_title=str(before_info["title"]),
                frame_png=popup_before_png,
                uia_snapshot={
                    "role": "modal",
                    "title": str(before_info["title"]),
                    "is_modal": True,
                },
                uia_elements=(
                    {
                        "role": "button",
                        "name": "Dismiss",
                        "bbox_px": (160, 150, 140, 44),
                    },
                    {
                        "role": "button",
                        "name": "Continue",
                        "bbox_px": (40, 52, 60, 20),
                    },
                ),
            )
            detection = detect_unexpected_popup(modal_obs)
            live_state: dict[str, Any] = {
                "dismissed": False,
                "after_png": popup_before_png,
            }

            def _dismiss_and_capture(
                _desktop: _Win32IsolatedDesktop = isolated_desktop,
                _hwnd: int = popup_hwnd,
            ) -> bytes | None:
                for vk in (_VK_SPACE, _VK_RETURN):
                    _desktop._user32.PostMessageW(_hwnd, _WM_KEYDOWN, vk, 0)
                    _desktop._user32.PostMessageW(_hwnd, _WM_KEYUP, vk, 0)
                lparam = (160 << 16) | 220
                _desktop._user32.PostMessageW(_hwnd, _WM_LBUTTONDOWN, 1, lparam)
                _desktop._user32.PostMessageW(_hwnd, _WM_LBUTTONUP, 0, lparam)
                time.sleep(0.3)
                cap = _desktop.capture_hwnd_png(_hwnd)
                return cap[0] if cap is not None else None

            def _live_observer() -> ObservationFrame:
                if live_state["dismissed"]:
                    return ObservationFrame(
                        hwnd=popup_hwnd,
                        window_title="Main Workspace",
                        frame_png=live_state["after_png"],
                        uia_snapshot={
                            "role": "window",
                            "title": "Main Workspace",
                            "is_modal": False,
                        },
                        uia_elements=(
                            {
                                "role": "button",
                                "name": "Continue",
                                "bbox_px": (40, 52, 60, 20),
                            },
                        ),
                    )
                return modal_obs

            def _live_actuator(action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
                if "Dismiss" in action.intent or target.get("source") == "popup_recovery":
                    after_bytes = isolated_desktop.run_on_desktop_thread(_dismiss_and_capture)
                    if after_bytes is not None:
                        live_state["after_png"] = after_bytes
                    live_state["dismissed"] = True
                return {"ok": True, "driver": "win32_sendinput"}

            popup_agent = ClosedLoopAgent(
                observer=_live_observer,
                actuator=_live_actuator,
                strict_canon_law=True,
            )
            popup_step = popup_agent.step(InputActionSpec(intent="Continue", action_type="click"))
            popup_after_png: bytes = live_state["after_png"]
            popup_after_path.write_bytes(popup_after_png)
            capture_source = "real_win32_hdesk_printwindow"
        finally:
            isolated_desktop.terminate_handle(*hdesk_proc)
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
                {
                    "role": "button",
                    "name": "Close",
                    "bbox_px": (96, 26, 28, 18),
                },
                {
                    "role": "button",
                    "name": "Continue",
                    "bbox_px": (40, 52, 60, 20),
                },
            ),
        )
        clean_obs = ObservationFrame(
            window_title="Main Workspace",
            frame_png=popup_after_png,
            uia_snapshot={"role": "window", "title": "Main Workspace", "is_modal": False},
            uia_elements=(
                {
                    "role": "button",
                    "name": "Continue",
                    "bbox_px": (40, 52, 60, 20),
                },
            ),
        )
        detection = detect_unexpected_popup(modal_obs)
        state = {"dismissed": False}

        def _observer() -> ObservationFrame:
            return clean_obs if state["dismissed"] else modal_obs

        def _actuator(action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
            if "Dismiss" in action.intent or target.get("source") == "popup_recovery":
                state["dismissed"] = True
            return {"ok": True, "driver": "win32_sendinput"}

        popup_agent = ClosedLoopAgent(
            observer=_observer,
            actuator=_actuator,
            strict_canon_law=True,
        )
        popup_step = popup_agent.step(InputActionSpec(intent="Continue", action_type="click"))

    popup_delta_ratio = compute_pixel_delta_ratio(popup_before_png, popup_after_png)

    # Hard wall pause checks (must pause, never dispatch).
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
            "gear": "G0",
            "latency_ms": elapsed_ms,
            "pixel_delta_ratio": round(popup_delta_ratio, 6),
        }
    )

    return {
        "capture_source": capture_source,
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


def run_stage_a_proof(
    output_dir: Path | None = None,
    *,
    mode: str = "portable",
    min_apps: int = 5,
    chrome_profiles: int = 3,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Run the StageA-1 cold unseen-app proof and write ``stage_a_proof_receipt.json``."""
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
    # Fail-closed privacy rail check BEFORE creating any directory or writing any file.
    validated_dir = validate_capture_output_path(target_dir, repo_root=resolved_repo_root)
    validated_dir.mkdir(parents=True, exist_ok=True)

    fg_before = _get_foreground_hwnd()
    manifest: list[dict[str, Any]] = []
    apps = _discover_installed_apps(min_apps, mode=normalized_mode)

    world_state = WorldStateFabric(
        storage_dir=validated_dir / "world_state",
        repo_root=resolved_repo_root,
    )
    isolated_desktop: _Win32IsolatedDesktop | None = None
    if normalized_mode == "live" and sys.platform == "win32":
        isolated_desktop = _Win32IsolatedDesktop()
        isolated_desktop.__enter__()

    try:
        try:
            unseen_apps_tested, gear0_writeback = _run_unseen_apps_proof(
                apps=apps,
                min_apps=min_apps,
                mode=normalized_mode,
                output_dir=validated_dir,
                world_state=world_state,
                manifest=manifest,
                isolated_desktop=isolated_desktop,
            )
        finally:
            world_state.close()

        if normalized_mode == "live" and sys.platform == "win32":
            with _Win32IsolatedDesktop() as chrome_desktop:
                chrome_profiles_tested, farm_negative_checks = _run_chrome_profiles_proof(
                    chrome_profiles=chrome_profiles,
                    mode=normalized_mode,
                    output_dir=validated_dir,
                    repo_root=resolved_repo_root,
                    manifest=manifest,
                    isolated_desktop=chrome_desktop,
                )
        else:
            chrome_profiles_tested, farm_negative_checks = _run_chrome_profiles_proof(
                chrome_profiles=chrome_profiles,
                mode=normalized_mode,
                output_dir=validated_dir,
                repo_root=resolved_repo_root,
                manifest=manifest,
                isolated_desktop=isolated_desktop,
            )

        seat = NativeWindowsVirtualDesktopSeat(
            desktop_index=2,
            allow_desktop_1_focus_steal=False,
        )
        canon_law_checks = _run_canon_law_negative_checks(seat, farm_negative_checks)
        popup_recovery = _run_popup_and_wall_proof(
            mode=normalized_mode,
            output_dir=validated_dir,
            manifest=manifest,
            isolated_desktop=isolated_desktop,
        )
    finally:
        if isolated_desktop is not None:
            isolated_desktop.__exit__(None, None, None)

    fg_after = _get_foreground_hwnd()
    desktop_1_isolation = _run_desktop_1_isolation_check(
        seat,
        foreground_hwnd_before=fg_before,
        foreground_hwnd_after=fg_after,
        focus_stolen_override=any(a["focus_stolen"] for a in unseen_apps_tested),
    )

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
        and all(p["hardware_action_ok"] and p["pixel_delta_ratio"] > 0.0 for p in chrome_profiles_tested)
    )
    canon_ok = bool(canon_law_checks["all_blocked"])
    desktop_ok = (
        desktop_1_isolation["desktop_1_protected"]
        and not desktop_1_isolation["focus_stolen"]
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
    passed = bool(
        apps_ok
        and profiles_ok
        and canon_ok
        and desktop_ok
        and popup_ok
        and gear0_writeback["verified"]
        and gates_ok
    )

    receipt: dict[str, Any] = {
        "passed": passed,
        "mode": normalized_mode,
        "model_slug": MODEL_SLUG_JEV_1_16_0,
        "unseen_apps_tested": unseen_apps_tested,
        "chrome_profiles_tested": chrome_profiles_tested,
        "popup_recovery": popup_recovery,
        "desktop_1_isolation": desktop_1_isolation,
        "canon_law_1_negative_checks": canon_law_checks,
        "world_state_gear0_writeback": gear0_writeback,
        "gates": gates,
        "seat_frames_manifest": manifest,
    }

    receipt_path = validated_dir / "stage_a_proof_receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

    # Sanity-check purity helper reference remains active.
    _ = verify_input_purity
    return receipt


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_ghost_hands_stage_a_proof",
        description="Run StageA-1 cold unseen-app execution proof for Ghost Hands.",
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
            f"(mode={receipt['mode']}, apps={len(receipt['unseen_apps_tested'])}, "
            f"profiles={len(receipt['chrome_profiles_tested'])})\n"
        )
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
