"""Live zero-focus-theft proof harness for Ghost Hands.

Runs two real end-to-end proofs without stealing foreground window focus or
moving the user's cursor:

1. **Proof A (Native Desktop)**: Spawns a real Win32 GUI application inside an
   isolated Win32 desktop (``CreateDesktopW``), captures ``native_before.png``
   via ``PrintWindow``, triggers the real ``Export Artifact`` button via Win32
   messages, waits for ``native_export.json`` on disk, captures
   ``native_after.png``, and verifies a non-zero pixel diff plus SHA-256 hash.
2. **Proof B (Real Browser)**: Starts ``DogfoodLoopbackServer``, launches a real
   headless Chromium/Edge binary over loopback CDP, submits the ``/forms`` page
   using real DOM and ``Input.dispatchMouseEvent`` interactions, verifies the
   DOM delta and zero console errors, and captures ``browser_after.png``.

All captures are strictly written under ``.ops/captures/prove_live`` by default
(or a validated directory inside ``.ops/``) so real desktop/browser captures
never leave the git-ignored ``.ops/`` privacy rail.
"""

from __future__ import annotations

import base64
import ctypes
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.app_crucible import (
    PROVENANCE_SYNTHETIC,
    run_universal_app_crucible,
)
from fractalpus.ghost_hands.cdp_channel import find_chromium_executable

# Win32 constants
_GENERIC_ALL = 0x10000000
_STARTF_USESHOWWINDOW = 0x00000001
_SW_SHOWNORMAL = 1
_CREATE_NO_WINDOW = 0x08000000
_PW_RENDERFULLCONTENT = 0x00000002
_DIB_RGB_COLORS = 0
_BI_RGB = 0
_WAIT_TIMEOUT = 0x00000102
_INFINITE = 0xFFFFFFFF

_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_CLOSE = 0x0010
_MK_LBUTTON = 0x0001
_BM_CLICK = 0x00F5

_DEVTOOLS_WS_RE = re.compile(r"DevTools listening on (ws://127\.0\.0\.1:(\d+)\S*)")
_DEFAULT_CAPTURES_REL = Path(".ops") / "captures" / "prove_live"
_OUTCOMES_LOG_REL = Path(".ops") / "ghost_hands_outcomes.jsonl"


# ---------------------------------------------------------------------------
# Path / privacy helpers
# ---------------------------------------------------------------------------

def _resolve_repo_root(repo_root: str | os.PathLike[str] | None = None) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    here = Path(__file__).resolve()
    for candidate in (here.parent.parent.parent, Path.cwd().resolve()):
        if (candidate / ".ops").is_dir() or (candidate / ".git").exists():
            return candidate
    return Path.cwd().resolve()


def _resolve_output_dir(
    repo_root: Path,
    output_dir: str | os.PathLike[str] | None = None,
) -> Path:
    ops_dir = (repo_root / ".ops").resolve()
    if output_dir is None:
        target = (repo_root / _DEFAULT_CAPTURES_REL).resolve()
    else:
        raw = Path(output_dir)
        target = raw.resolve() if raw.is_absolute() else (repo_root / raw).resolve()
        try:
            target.relative_to(ops_dir)
        except ValueError as exc:
            raise ValueError(
                f"Privacy rail violation: output_dir must stay inside {ops_dir}, got {target}"
            ) from exc
    target.mkdir(parents=True, exist_ok=True)
    return target


def _repo_rel(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Focus & cursor snapshot helpers
# ---------------------------------------------------------------------------

class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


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
        ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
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
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _RGBQUAD(ctypes.Structure):
    _fields_ = [
        ("rgbBlue", ctypes.c_ubyte),
        ("rgbGreen", ctypes.c_ubyte),
        ("rgbRed", ctypes.c_ubyte),
        ("rgbReserved", ctypes.c_ubyte),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", _RGBQUAD * 1),
    ]


def _configure_win32_apis() -> tuple[Any, Any, Any]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND

    user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL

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

    enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumDesktopWindows.argtypes = [wintypes.HANDLE, enum_proc_t, wintypes.LPARAM]
    user32.EnumDesktopWindows.restype = wintypes.BOOL

    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL

    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    user32.GetClientRect.restype = wintypes.BOOL

    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL

    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC

    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL

    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = wintypes.LPARAM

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

    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC

    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP

    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ

    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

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

    return user32, kernel32, gdi32


def get_foreground_hwnd() -> int:
    """Return the current Win32 foreground window handle (0 on non-Windows)."""
    if sys.platform != "win32":
        return 0
    try:
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = user32.GetForegroundWindow()
        return int(hwnd or 0)
    except Exception:  # noqa: BLE001 â€” best-effort Win32 probe fallback
        return 0


def get_cursor_pos() -> tuple[int, int]:
    """Return the current Win32 cursor coordinates (``(0, 0)`` on non-Windows)."""
    if sys.platform != "win32":
        return (0, 0)
    try:
        user32 = ctypes.windll.user32
        user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        user32.GetCursorPos.restype = wintypes.BOOL
        pt = _POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:  # noqa: S110, BLE001 â€” best-effort Win32 probe fallback
        pass
    return (0, 0)


# ---------------------------------------------------------------------------
# Proof A: Native Desktop App (pure Win32 GUI on isolated Win32 desktop)
# ---------------------------------------------------------------------------

_NATIVE_CHILD_SCRIPT = r"""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sys

ready_path = Path(sys.argv[1])
export_path = Path(sys.argv[2])
desktop_name = sys.argv[3]

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE = 0x10000000
WS_CHILD = 0x40000000
WS_BORDER = 0x00800000
WS_TABSTOP = 0x00010000
ES_AUTOHSCROLL = 0x0080
BS_PUSHBUTTON = 0x00000000
SS_CENTER = 0x00000001

WM_CREATE = 0x0001
WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_CTLCOLORSTATIC = 0x0138
WM_ERASEBKGND = 0x0014

DT_CENTER = 0x00000001
DT_VCENTER = 0x00000004
DT_SINGLELINE = 0x00000020
TRANSPARENT = 1
FW_BOLD = 700
BTN_EXPORT_ID = 1001


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.UpdateWindow.restype = wintypes.BOOL
user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.BeginPaint.restype = wintypes.HDC
user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.EndPaint.restype = wintypes.BOOL
user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
user32.FillRect.restype = ctypes.c_int
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
user32.DrawTextW.restype = ctypes.c_int
user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
user32.SetWindowTextW.restype = wintypes.BOOL
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
user32.InvalidateRect.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL

gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
gdi32.SetBkMode.restype = ctypes.c_int
gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
gdi32.SetTextColor.restype = wintypes.COLORREF
gdi32.CreateFontW.argtypes = [
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
]
gdi32.CreateFontW.restype = wintypes.HFONT
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL

# COLORREF is 0x00BBGGRR
BRUSH_BLUE = gdi32.CreateSolidBrush(0x00D84E1D)   # #1d4ed8
BRUSH_GREEN = gdi32.CreateSolidBrush(0x003D8015)  # #15803d
WHITE = 0x00FFFFFF
FONT_LARGE = gdi32.CreateFontW(-34, 0, 0, 0, FW_BOLD, 0, 0, 0, 0, 0, 0, 0, 0, "Segoe UI")

state = {
    "exported": False,
    "hwnd": 0,
    "label_hwnd": 0,
    "edit_hwnd": 0,
    "btn_hwnd": 0,
}


def write_export(hwnd):
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(state["edit_hwnd"], buf, 512)
    payload = {
        "status": "EXPORTED OK",
        "text": buf.value,
        "pid": os.getpid(),
        "desktop": desktop_name,
        "hwnd": int(hwnd or 0),
    }
    tmp = export_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, export_path)


def wnd_proc(hwnd, msg, wparam, lparam):
    if msg == WM_PAINT:
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        rc = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rc))
        brush = BRUSH_GREEN if state["exported"] else BRUSH_BLUE
        user32.FillRect(hdc, ctypes.byref(rc), brush)
        text_rc = wintypes.RECT(rc.left + 20, 20, rc.right - 20, 120)
        gdi32.SetBkMode(hdc, TRANSPARENT)
        gdi32.SetTextColor(hdc, WHITE)
        old_font = gdi32.SelectObject(hdc, FONT_LARGE)
        status_text = "EXPORTED OK" if state["exported"] else "READY"
        user32.DrawTextW(hdc, status_text, -1, ctypes.byref(text_rc), DT_CENTER | DT_VCENTER | DT_SINGLELINE)
        gdi32.SelectObject(hdc, old_font)
        user32.EndPaint(hwnd, ctypes.byref(ps))
        return 0
    if msg == WM_ERASEBKGND:
        return 1
    if msg == WM_CTLCOLORSTATIC:
        gdi32.SetBkMode(wparam, TRANSPARENT)
        gdi32.SetTextColor(wparam, WHITE)
        return BRUSH_GREEN if state["exported"] else BRUSH_BLUE
    if msg == WM_COMMAND:
        cmd_id = wparam & 0xFFFF
        if cmd_id == BTN_EXPORT_ID:
            write_export(hwnd)
            state["exported"] = True
            user32.SetWindowTextW(state["label_hwnd"], "EXPORTED OK")
            user32.InvalidateRect(hwnd, None, True)
            user32.UpdateWindow(hwnd)
            return 0
    if msg == WM_CLOSE:
        user32.DestroyWindow(hwnd)
        return 0
    if msg == WM_DESTROY:
        user32.PostQuitMessage(0)
        return 0
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


proc_cb = WNDPROC(wnd_proc)
hinst = kernel32.GetModuleHandleW(None)
class_name = "GhostHandsLiveProofWnd"

wc = WNDCLASSEXW()
wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
wc.lpfnWndProc = proc_cb
wc.hInstance = hinst
wc.lpszClassName = class_name
wc.hbrBackground = BRUSH_BLUE

if not user32.RegisterClassExW(ctypes.byref(wc)):
    sys.exit(2)

hwnd = user32.CreateWindowExW(
    0,
    class_name,
    "Ghost Hands Live Proof",
    WS_OVERLAPPEDWINDOW | WS_VISIBLE,
    80,
    80,
    540,
    340,
    None,
    None,
    hinst,
    None,
)
if not hwnd:
    sys.exit(3)

state["hwnd"] = int(hwnd)
state["label_hwnd"] = int(
    user32.CreateWindowExW(
        0, "STATIC", "READY",
        WS_CHILD | WS_VISIBLE | SS_CENTER,
        40, 125, 440, 30,
        hwnd, None, hinst, None,
    )
)
state["edit_hwnd"] = int(
    user32.CreateWindowExW(
        0, "EDIT", "ghost-hands-native",
        WS_CHILD | WS_VISIBLE | WS_BORDER | WS_TABSTOP | ES_AUTOHSCROLL,
        40, 165, 440, 32,
        hwnd, None, hinst, None,
    )
)
state["btn_hwnd"] = int(
    user32.CreateWindowExW(
        0, "BUTTON", "Export Artifact",
        WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
        170, 215, 180, 42,
        hwnd, ctypes.c_void_p(BTN_EXPORT_ID), hinst, None,
    )
)

user32.ShowWindow(hwnd, 1)
user32.UpdateWindow(hwnd)

ready_payload = {
    "pid": os.getpid(),
    "hwnd": state["hwnd"],
    "label_hwnd": state["label_hwnd"],
    "edit_hwnd": state["edit_hwnd"],
    "btn_hwnd": state["btn_hwnd"],
    "desktop": desktop_name,
}
tmp_ready = ready_path.with_suffix(".tmp")
tmp_ready.write_text(json.dumps(ready_payload, indent=2), encoding="utf-8")
os.replace(tmp_ready, ready_path)

msg = MSG()
while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
    user32.TranslateMessage(ctypes.byref(msg))
    user32.DispatchMessageW(ctypes.byref(msg))

gdi32.DeleteObject(BRUSH_BLUE)
gdi32.DeleteObject(BRUSH_GREEN)
gdi32.DeleteObject(FONT_LARGE)
"""


def _capture_hwnd_png(user32: Any, gdi32: Any, hwnd: int, out_path: Path) -> tuple[int, int]:
    """Capture a window using PrintWindow into a 32-bit DIB and save as RGB PNG."""
    from PIL import Image

    rect = _RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise RuntimeError(f"GetWindowRect failed for hwnd={hwnd}")
    width = max(1, int(rect.right - rect.left))
    height = max(1, int(rect.bottom - rect.top))

    hdc_win = user32.GetWindowDC(hwnd)
    if not hdc_win:
        raise RuntimeError(f"GetWindowDC failed for hwnd={hwnd}")
    hdc_mem = None
    hbm = None
    old_obj = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        if not hdc_mem:
            raise RuntimeError("CreateCompatibleDC failed")
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbm = gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), _DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0)
        if not hbm:
            raise RuntimeError("CreateDIBSection failed")
        old_obj = gdi32.SelectObject(hdc_mem, hbm)

        ok = bool(user32.PrintWindow(hwnd, hdc_mem, _PW_RENDERFULLCONTENT))
        if not ok:
            ok = bool(user32.PrintWindow(hwnd, hdc_mem, 0))
        if not ok:
            raise RuntimeError(f"PrintWindow failed for hwnd={hwnd}")

        buf_size = width * height * 4
        buf = ctypes.create_string_buffer(buf_size)
        rows = gdi32.GetDIBits(hdc_mem, hbm, 0, height, buf, ctypes.byref(bmi), _DIB_RGB_COLORS)
        if rows != height:
            raise RuntimeError(f"GetDIBits returned {rows} rows, expected {height}")

        img = Image.frombuffer("RGBA", (width, height), buf.raw, "raw", "BGRA", 0, 1).convert("RGB")
        img.save(out_path, format="PNG")
        return width, height
    finally:
        if old_obj and hdc_mem:
            gdi32.SelectObject(hdc_mem, old_obj)
        if hbm:
            gdi32.DeleteObject(hbm)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(hwnd, hdc_win)


def _compute_image_diff(before_path: Path, after_path: Path) -> tuple[int, float, int]:
    """Return ``(pixel_diff_count, pixel_diff_ratio, total_pixels)``."""
    from PIL import Image, ImageChops

    with Image.open(before_path) as img_a, Image.open(after_path) as img_b:
        rgb_a = img_a.convert("RGB")
        rgb_b = img_b.convert("RGB")
        if rgb_a.size != rgb_b.size:
            rgb_b = rgb_b.resize(rgb_a.size)
        diff = ImageChops.difference(rgb_a, rgb_b)
        diff_bytes = diff.tobytes()
        total_pixels = rgb_a.width * rgb_a.height
        changed = sum(
            1
            for idx in range(0, len(diff_bytes), 3)
            if diff_bytes[idx] or diff_bytes[idx + 1] or diff_bytes[idx + 2]
        )
        ratio = (changed / total_pixels) if total_pixels > 0 else 0.0
        return changed, ratio, total_pixels


def _is_non_blank_image(path: Path) -> bool:
    from PIL import Image

    with Image.open(path) as img:
        extrema = img.convert("RGB").getextrema()
        return any(lo != hi for lo, hi in extrema)


def _find_window_on_desktop(user32: Any, hdesk: int, target_pid: int, title_substr: str) -> int:
    found_hwnds: list[int] = []
    enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) != target_pid:
            return True
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if title_substr in buf.value:
                found_hwnds.append(int(hwnd))
                return False
        return True

    user32.EnumDesktopWindows(hdesk, enum_proc_t(_cb), 0)
    return found_hwnds[0] if found_hwnds else 0


def run_native_desktop_proof(
    output_dir: Path,
    repo_root: Path,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """Run Proof A: real Win32 GUI app on an isolated desktop with zero focus/cursor theft."""
    before_hwnd = get_foreground_hwnd()
    before_cursor = get_cursor_pos()
    hdesk_name = f"GhostHandsProve_{uuid.uuid4().hex[:10]}"
    before_png = output_dir / "native_before.png"
    after_png = output_dir / "native_after.png"
    export_json = output_dir / "native_export.json"
    ready_json = output_dir / "_native_ready.json"

    result: dict[str, Any] = {
        "passed": False,
        "artifact_path": _repo_rel(export_json, repo_root),
        "artifact_sha256": "",
        "pixel_diff_ratio": 0.0,
        "pixel_diff_count": 0,
        "before_hwnd": before_hwnd,
        "after_hwnd": before_hwnd,
        "before_cursor": list(before_cursor),
        "after_cursor": list(before_cursor),
        "focus_stolen": False,
        "cursor_stolen": False,
        "hdesk_name": hdesk_name,
        "captures": {
            "before": _repo_rel(before_png, repo_root),
            "after": _repo_rel(after_png, repo_root),
        },
    }

    if sys.platform != "win32":
        result["error"] = "Native isolated desktop proof requires Windows"
        return result

    for stale in (export_json, ready_json, before_png, after_png):
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass

    user32, kernel32, gdi32 = _configure_win32_apis()
    hdesk = None
    pi = _PROCESS_INFORMATION()
    child_started = False

    try:
        hdesk = user32.CreateDesktopW(hdesk_name, None, None, 0, _GENERIC_ALL, None)
        if not hdesk:
            err = ctypes.get_last_error()
            raise RuntimeError(f"CreateDesktopW failed (winerror={err})")

        cmd_parts = [
            sys.executable,
            "-c",
            _NATIVE_CHILD_SCRIPT,
            str(ready_json),
            str(export_json),
            hdesk_name,
        ]
        cmd_line = subprocess.list2cmdline(cmd_parts)
        cmd_buf = ctypes.create_unicode_buffer(cmd_line)

        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.lpDesktop = hdesk_name
        si.dwFlags = _STARTF_USESHOWWINDOW
        si.wShowWindow = _SW_SHOWNORMAL

        created = kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            False,
            _CREATE_NO_WINDOW,
            None,
            str(repo_root),
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not created:
            err = ctypes.get_last_error()
            raise RuntimeError(f"CreateProcessW failed on isolated desktop (winerror={err})")
        child_started = True
        child_pid = int(pi.dwProcessId)

        worker_outcome: dict[str, Any] = {"error": None}

        def _desktop_thread() -> None:
            try:
                if not user32.SetThreadDesktop(hdesk):
                    err = ctypes.get_last_error()
                    raise RuntimeError(f"SetThreadDesktop failed (winerror={err})")

                deadline = time.monotonic() + timeout_sec
                ready_data: dict[str, Any] | None = None
                while time.monotonic() < deadline:
                    if ready_json.is_file():
                        try:
                            ready_data = json.loads(ready_json.read_text(encoding="utf-8"))
                            break
                        except (OSError, json.JSONDecodeError):
                            pass
                    time.sleep(0.05)
                if not ready_data:
                    raise TimeoutError("Native child app did not signal readiness")

                hwnd = _find_window_on_desktop(user32, hdesk, child_pid, "Ghost Hands Live Proof")
                if not hwnd:
                    hwnd = int(ready_data.get("hwnd") or 0)
                btn_hwnd = int(ready_data.get("btn_hwnd") or 0)
                if not hwnd or not btn_hwnd:
                    raise RuntimeError(f"Missing native handles: hwnd={hwnd}, btn_hwnd={btn_hwnd}")

                time.sleep(0.15)
                _capture_hwnd_png(user32, gdi32, hwnd, before_png)

                # Trigger the real button via Win32 click messages (and BM_CLICK fallback)
                btn_rect = _RECT()
                if user32.GetClientRect(btn_hwnd, ctypes.byref(btn_rect)):
                    cx = max(1, (btn_rect.right - btn_rect.left) // 2)
                    cy = max(1, (btn_rect.bottom - btn_rect.top) // 2)
                    lparam = (cy << 16) | (cx & 0xFFFF)
                    user32.PostMessageW(btn_hwnd, _WM_LBUTTONDOWN, _MK_LBUTTON, lparam)
                    user32.PostMessageW(btn_hwnd, _WM_LBUTTONUP, 0, lparam)
                else:
                    user32.SendMessageW(btn_hwnd, _BM_CLICK, 0, 0)

                export_deadline = time.monotonic() + min(10.0, timeout_sec)
                while time.monotonic() < export_deadline:
                    if export_json.is_file() and export_json.stat().st_size > 0:
                        break
                    time.sleep(0.05)

                if not (export_json.is_file() and export_json.stat().st_size > 0):
                    # Secondary direct BM_CLICK attempt on button control
                    user32.SendMessageW(btn_hwnd, _BM_CLICK, 0, 0)
                    retry_deadline = time.monotonic() + 5.0
                    while time.monotonic() < retry_deadline:
                        if export_json.is_file() and export_json.stat().st_size > 0:
                            break
                        time.sleep(0.05)

                if not (export_json.is_file() and export_json.stat().st_size > 0):
                    raise TimeoutError("Native child app did not write native_export.json")

                time.sleep(0.2)
                _capture_hwnd_png(user32, gdi32, hwnd, after_png)
                user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            except Exception as exc:  # noqa: BLE001 â€” marshal worker thread failure back to caller
                worker_outcome["error"] = f"{type(exc).__name__}: {exc}"

        thread = threading.Thread(target=_desktop_thread, name="ghost-hands-native-proof", daemon=True)
        thread.start()
        thread.join(timeout=timeout_sec + 5.0)
        if thread.is_alive():
            raise TimeoutError("Isolated desktop worker thread timed out")
        if worker_outcome["error"]:
            raise RuntimeError(worker_outcome["error"])

        if not before_png.is_file() or not after_png.is_file():
            raise RuntimeError("Missing native proof PNG captures")
        if not _is_non_blank_image(before_png) or not _is_non_blank_image(after_png):
            raise RuntimeError("One or more native proof captures are blank")

        diff_count, diff_ratio, _total_pixels = _compute_image_diff(before_png, after_png)
        artifact_sha256 = _sha256_file(export_json)

        result["artifact_sha256"] = artifact_sha256
        result["pixel_diff_count"] = diff_count
        result["pixel_diff_ratio"] = round(diff_ratio, 6)
        result["passed"] = bool(diff_count > 0 and artifact_sha256)
    except Exception as exc:  # noqa: BLE001 â€” capture live proof failure into structured receipt
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            ready_json.unlink(missing_ok=True)
        except OSError:
            pass
        if child_started and pi.hProcess:
            wait_res = kernel32.WaitForSingleObject(pi.hProcess, 1500)
            if wait_res == _WAIT_TIMEOUT:
                kernel32.TerminateProcess(pi.hProcess, 1)
                kernel32.WaitForSingleObject(pi.hProcess, 5000)
        if pi.hThread:
            kernel32.CloseHandle(pi.hThread)
        if pi.hProcess:
            kernel32.CloseHandle(pi.hProcess)
        if hdesk:
            user32.CloseDesktop(hdesk)

    after_hwnd = get_foreground_hwnd()
    after_cursor = get_cursor_pos()
    focus_stolen = before_hwnd != after_hwnd
    cursor_stolen = before_cursor != after_cursor
    result["after_hwnd"] = after_hwnd
    result["after_cursor"] = list(after_cursor)
    result["focus_stolen"] = focus_stolen
    result["cursor_stolen"] = cursor_stolen
    if focus_stolen or cursor_stolen:
        result["passed"] = False
    return result


# ---------------------------------------------------------------------------
# Proof B: Real Browser Proof (headless Chromium/Edge over loopback CDP)
# ---------------------------------------------------------------------------

class _LoopbackCDPSession:
    """Minimal synchronous CDP client backed by ``websocket-client``."""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        import websocket  # type: ignore[import-not-found]

        self._ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
        self._next_id = 0
        self.console_errors: list[str] = []

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:  # noqa: S110, BLE001 â€” best-effort websocket teardown
            pass

    def _record_event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            args = params.get("args") or []
            rendered = " ".join(str(a.get("value", a.get("description", ""))) for a in args if isinstance(a, dict))
            self.console_errors.append(rendered or "console.error")
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = details.get("text") or "Uncaught exception"
            self.console_errors.append(str(text))

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        self._next_id += 1
        cmd_id = self._next_id
        payload: dict[str, Any] = {"id": cmd_id, "method": method}
        if params:
            payload["params"] = params
        self._ws.settimeout(timeout)
        self._ws.send(json.dumps(payload))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = self._ws.recv()
            msg = json.loads(raw)
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == cmd_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result") or {}
            if "method" in msg:
                self._record_event(msg)
        raise TimeoutError(f"Timed out waiting for CDP response to {method}")

    def evaluate(self, expression: str, timeout: float = 15.0) -> Any:
        res = self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            raise RuntimeError(f"JS evaluation failed: {res['exceptionDetails']}")
        val_obj = res.get("result") or {}
        return val_obj.get("value")


def _http_get_json(url: str, timeout: float = 2.0) -> Any:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wait_for_cdp_page_ws(
    port: int,
    timeout_sec: float = 15.0,
) -> str:
    deadline = time.monotonic() + timeout_sec
    last_err = ""
    while time.monotonic() < deadline:
        try:
            targets = _http_get_json(f"http://127.0.0.1:{port}/json/list", timeout=2.0)
            if isinstance(targets, list):
                for target in targets:
                    if isinstance(target, dict) and target.get("type") == "page":
                        ws_url = target.get("webSocketDebuggerUrl")
                        if ws_url:
                            return str(ws_url)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_err = str(exc)
        time.sleep(0.05)
    raise TimeoutError(f"CDP page target not exposed on port {port} within {timeout_sec}s ({last_err})")


def run_browser_proof(
    output_dir: Path,
    repo_root: Path,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    """Run Proof B: real headless browser over loopback CDP with zero focus/cursor theft."""
    before_hwnd = get_foreground_hwnd()
    before_cursor = get_cursor_pos()
    browser_png = output_dir / "browser_after.png"

    result: dict[str, Any] = {
        "passed": False,
        "url": "",
        "browser_binary": "",
        "dom_before": "",
        "dom_after": "",
        "dom_delta_verified": False,
        "console_error_count": 0,
        "console_errors": [],
        "focus_stolen": False,
        "cursor_stolen": False,
        "before_hwnd": before_hwnd,
        "after_hwnd": before_hwnd,
        "captures": {
            "after": _repo_rel(browser_png, repo_root),
        },
    }

    try:
        browser_png.unlink(missing_ok=True)
    except OSError:
        pass

    browser_bin = find_chromium_executable()
    if not browser_bin:
        result["error"] = "No Chromium/Chrome/Edge executable found on this host"
        return result
    result["browser_binary"] = browser_bin

    server: Any = None
    raise RuntimeError("dogfood_loopback_server removed in W1-1 Exorcism")
    user_data_dir = Path(tempfile.mkdtemp(prefix="ghost_hands_prove_"))
    proc: subprocess.Popen[str] | None = None
    cdp: _LoopbackCDPSession | None = None
    stderr_lines: list[str] = []
    stderr_lock = threading.Lock()

    try:
        server.start()
        target_url = f"{server.base_url}/forms"
        result["url"] = target_url

        launch_args = [
            browser_bin,
            "--headless=new",
            "--remote-debugging-port=0",
            f"--user-data-dir={user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-features=CalculateNativeWinOcclusion",
            "--disable-gpu",
            "--window-size=1280,720",
            "about:blank",
        ]
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        proc = subprocess.Popen(launch_args, **popen_kwargs, creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0))

        def _drain_stderr() -> None:
            if proc is None or proc.stderr is None:
                return
            for line in iter(proc.stderr.readline, ""):
                with stderr_lock:
                    stderr_lines.append(line)

        threading.Thread(target=_drain_stderr, name="ghost-hands-browser-stderr", daemon=True).start()

        port: int | None = None
        active_port_file = user_data_dir / "DevToolsActivePort"
        port_deadline = time.monotonic() + timeout_sec
        while time.monotonic() < port_deadline:
            if proc.poll() is not None:
                with stderr_lock:
                    tail = "".join(stderr_lines[-20:]).strip()
                raise RuntimeError(f"Browser exited early (code={proc.returncode}): {tail}")
            if active_port_file.is_file():
                try:
                    first_line = active_port_file.read_text(encoding="utf-8").splitlines()[0].strip()
                    if first_line.isdigit():
                        port = int(first_line)
                        break
                except (OSError, IndexError, ValueError):
                    pass
            with stderr_lock:
                for line in stderr_lines:
                    match = _DEVTOOLS_WS_RE.search(line)
                    if match:
                        port = int(match.group(2))
                        break
            if port is not None:
                break
            time.sleep(0.05)

        if port is None:
            with stderr_lock:
                tail = "".join(stderr_lines[-20:]).strip()
            detail = f": {tail}" if tail else ""
            raise TimeoutError(f"Browser did not expose DevTools debugging port{detail}")

        page_ws_url = _wait_for_cdp_page_ws(port, timeout_sec=min(15.0, timeout_sec))
        cdp = _LoopbackCDPSession(page_ws_url, timeout=min(15.0, timeout_sec))
        cdp.send("Runtime.enable")
        cdp.send("Page.enable")
        cdp.send("Page.navigate", {"url": target_url})

        nav_deadline = time.monotonic() + min(15.0, timeout_sec)
        while time.monotonic() < nav_deadline:
            ready = cdp.evaluate(
                "document.readyState === 'complete' && Boolean(document.getElementById('form-result'))"
            )
            if ready:
                break
            time.sleep(0.05)

        dom_before = str(cdp.evaluate("document.getElementById('form-result').textContent || ''") or "")
        result["dom_before"] = dom_before

        # Fill controls and click checkbox + submit via real CDP mouse dispatch
        cdp.evaluate(
            """(() => {
                const input = document.getElementById('dogfood-input');
                input.value = 'ghost-hands-live';
                input.dispatchEvent(new Event('input', { bubbles: true }));
                input.dispatchEvent(new Event('change', { bubbles: true }));
                const sel = document.getElementById('dogfood-select');
                sel.value = 'beta';
                sel.dispatchEvent(new Event('change', { bubbles: true }));
                return true;
            })()"""
        )

        for elem_id in ("dogfood-check", "dogfood-submit"):
            rect = cdp.evaluate(
                f"""(() => {{
                    const el = document.getElementById({json.dumps(elem_id)});
                    if (!el) return null;
                    el.scrollIntoView({{ block: 'center', inline: 'center' }});
                    const r = el.getBoundingClientRect();
                    return {{ x: r.left + r.width / 2, y: r.top + r.height / 2 }};
                }})()"""
            )
            if not isinstance(rect, dict):
                raise TypeError(f"Could not locate #{elem_id} bounding rect")
            x = float(rect["x"])
            y = float(rect["y"])
            cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
            cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})

        submit_deadline = time.monotonic() + min(10.0, timeout_sec)
        while time.monotonic() < submit_deadline:
            submitted = cdp.evaluate(
                "document.getElementById('form-result').dataset.submitted === 'true'"
            )
            if submitted:
                break
            time.sleep(0.05)

        dom_after = str(cdp.evaluate("document.getElementById('form-result').textContent || ''") or "")
        result["dom_after"] = dom_after
        dom_delta_verified = (dom_before != dom_after) and ("ghost-hands-live" in dom_after)
        result["dom_delta_verified"] = dom_delta_verified

        shot = cdp.send("Page.captureScreenshot", {"format": "png"})
        png_b64 = shot.get("data")
        if not png_b64:
            raise RuntimeError("CDP Page.captureScreenshot returned empty data")
        browser_png.write_bytes(base64.b64decode(png_b64))

        console_errors = list(cdp.console_errors)
        result["console_errors"] = console_errors
        result["console_error_count"] = len(console_errors)
        result["passed"] = bool(
            dom_delta_verified
            and len(console_errors) == 0
            and browser_png.is_file()
            and browser_png.stat().st_size > 0
        )
    except Exception as exc:  # noqa: BLE001 â€” capture live proof failure into structured receipt
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3.0)
            except OSError:
                pass
        if proc is not None and proc.stderr is not None:
            try:
                proc.stderr.close()
            except OSError:
                pass
        shutil.rmtree(user_data_dir, ignore_errors=True)
        server.stop()

    after_hwnd = get_foreground_hwnd()
    after_cursor = get_cursor_pos()
    focus_stolen = before_hwnd != after_hwnd
    cursor_stolen = before_cursor != after_cursor
    result["after_hwnd"] = after_hwnd
    result["focus_stolen"] = focus_stolen
    result["cursor_stolen"] = cursor_stolen
    if focus_stolen or cursor_stolen:
        result["passed"] = False
    return result


# ---------------------------------------------------------------------------
# Outcome logging & entry point
# ---------------------------------------------------------------------------

def _append_outcome_log(repo_root: Path, record: dict[str, Any]) -> Path:
    outcomes_path = repo_root / _OUTCOMES_LOG_REL
    outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    with outcomes_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    return outcomes_path


def run_prove_live(
    output_dir: str | os.PathLike[str] | None = None,
    timeout_sec: float = 60.0,
    repo_root: str | os.PathLike[str] | None = None,
    *,
    crucible: bool = False,
    crucible_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute live Ghost Hands proofs (or the Universal App Crucible) and append a receipt.

    When ``crucible=True``, invokes :func:`run_universal_app_crucible` and
    returns its structured JSON receipt (failing closed if native CLI or
    display server is unavailable). Otherwise runs both the native desktop
    proof and real browser proof, returning ``verification_status="LIVE_VERIFIED"``
    only when both pass with zero focus theft and zero cursor theft.
    """
    started = time.monotonic()
    root = _resolve_repo_root(repo_root)

    if crucible:
        kwargs = dict(crucible_kwargs or {})
        has_custom_hooks = any(
            kwargs.get(k) is not None
            for k in (
                "action_dispatcher",
                "surface_observer",
                "cli_resolver",
                "display_probe",
                "focus_probe",
                "cursor_probe",
            )
        )
        # run_universal_app_crucible verifies the real native CLI binary, opens the
        # isolated-desktop native backend when no custom hooks are injected, and
        # fails closed with UNAVAILABLE whenever any required native capability is absent.
        receipt = run_universal_app_crucible(
            repo_root=root,
            output_dir=output_dir,
            **kwargs,
        )
        outcome_record = {
            "command": "prove-live --crucible",
            "backend": "ghost_hands_app_crucible",
            "task_success": bool(receipt.get("ok")),
            "verification_status": str(receipt.get("verification_status", "FAILED")),
            "execution_provenance": str(
                receipt.get("execution_provenance", PROVENANCE_SYNTHETIC if has_custom_hooks else "unknown")
            ),
            "action_latency_ms": float(receipt.get("duration_ms", 0.0)),
            "focus_stolen": bool(receipt.get("focus_stolen", False)),
            "cursor_stolen": bool(receipt.get("cursor_stolen", False)),
            "cursor_displacement_px": receipt.get("cursor_displacement_px", 0),
            "timestamp_utc": str(receipt.get("timestamp_utc") or _utc_now_iso()),
        }
        outcomes_path = _append_outcome_log(root, outcome_record)
        receipt["crucible"] = True
        receipt["outcomes_log"] = _repo_rel(outcomes_path, root)
        return receipt

    captures_dir = _resolve_output_dir(root, output_dir)
    per_proof_timeout = max(5.0, float(timeout_sec) / 2.0)

    native_proof = run_native_desktop_proof(captures_dir, root, timeout_sec=per_proof_timeout)
    browser_proof = run_browser_proof(captures_dir, root, timeout_sec=per_proof_timeout)

    focus_stolen = bool(native_proof.get("focus_stolen") or browser_proof.get("focus_stolen"))
    cursor_stolen = bool(native_proof.get("cursor_stolen") or browser_proof.get("cursor_stolen"))
    passed = bool(
        native_proof.get("passed")
        and browser_proof.get("passed")
        and not focus_stolen
        and not cursor_stolen
    )
    verification_status = "LIVE_VERIFIED" if passed else "FAILED"
    duration_ms = round((time.monotonic() - started) * 1000.0, 2)
    timestamp_utc = _utc_now_iso()

    outcome_record = {
        "command": "prove-live",
        "backend": "ghost_hands_live",
        "task_success": passed,
        "verification_status": verification_status,
        "action_latency_ms": duration_ms,
        "focus_stolen": focus_stolen,
        "cursor_stolen": cursor_stolen,
        "timestamp_utc": timestamp_utc,
    }
    outcomes_path = _append_outcome_log(root, outcome_record)

    return {
        "verification_status": verification_status,
        "ok": passed,
        "focus_stolen": focus_stolen,
        "cursor_stolen": cursor_stolen,
        "native_proof": native_proof,
        "browser_proof": browser_proof,
        "captures_dir": _repo_rel(captures_dir, root),
        "outcomes_log": _repo_rel(outcomes_path, root),
        "timestamp_utc": timestamp_utc,
        "duration_ms": duration_ms,
    }


prove_live = run_prove_live


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m fractalpus.ghost_hands.prove_live``."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="prove-live",
        description="Run live Ghost Hands verification proofs or the Universal App Crucible.",
    )
    parser.add_argument(
        "--crucible",
        action="store_true",
        help="Run the Universal Desktop App Live Crucible instead of legacy proofs.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON receipt.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Optional capture directory inside .ops/captures/.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="Per-proof timeout in seconds (default: 60.0).",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository root path (default: '.').",
    )
    args = parser.parse_args(argv)
    receipt = run_prove_live(
        output_dir=args.output_dir,
        timeout_sec=args.timeout,
        repo_root=args.repo,
        crucible=bool(args.crucible),
    )
    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(f"verification_status: {receipt.get('verification_status', 'FAILED')}")
        print(f"ok: {receipt.get('ok', False)}")
        if receipt.get("reason"):
            print(f"reason: {receipt['reason']}")
    return 0 if receipt.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "get_cursor_pos",
    "get_foreground_hwnd",
    "main",
    "prove_live",
    "run_browser_proof",
    "run_native_desktop_proof",
    "run_prove_live",
    "run_universal_app_crucible",
]
