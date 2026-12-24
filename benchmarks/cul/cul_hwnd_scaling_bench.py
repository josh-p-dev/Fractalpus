#!/usr/bin/env python3
"""Multi-window concurrent Win32 PostMessageW scaling benchmark.

Pure-Python ctypes harness (zero external dependencies) that spawns N owned
hidden/off-screen Win32 windows (default: 1, 2, 4, 8), each with its own
message-pump thread, and concurrently posts custom WM_APP messages via
PostMessageW while verifying zero cursor or foreground stealing.

Usage:
    python benchmarks/cul/cul_hwnd_scaling_bench.py
    python benchmarks/cul/cul_hwnd_scaling_bench.py --windows 1,2,4,8 --messages-per-window 10000 --output scaling.json
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import datetime as _dt
import json
import os
import platform
import sys
import threading
import time
from typing import Any

# Win32 constants
WM_DESTROY = 0x0002
WM_QUIT = 0x0012
WM_APP = 0x8000
WM_BENCH = WM_APP + 0x100
WM_BENCH_DONE = WM_APP + 0x101
WS_OVERLAPPEDWINDOW = 0x00CF0000
HWND_MESSAGE = wintypes.HWND(-3)

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", WPARAM),
        ("lParam", LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
    ]


def _setup_win32():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT

    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM

    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL

    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND

    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL

    user32.GetMessageW.argtypes = [
        ctypes.POINTER(MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetMessageW.restype = wintypes.BOOL

    user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL

    user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
    user32.DispatchMessageW.restype = LRESULT

    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL

    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None

    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    return user32, kernel32


def _get_cursor_pos(user32) -> tuple[int, int] | None:
    pt = POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        return (int(pt.x), int(pt.y))
    return None


def _get_foreground_hwnd(user32) -> int:
    hwnd = user32.GetForegroundWindow()
    return int(hwnd) if hwnd else 0


class WindowWorker:
    """Owns a single hidden message-only HWND and its Win32 message-pump thread."""

    def __init__(self, idx: int, user32, hinstance, class_name: str, expected: int):
        self.idx = idx
        self.user32 = user32
        self.hinstance = hinstance
        self.class_name = class_name
        self.expected = expected

        self.hwnd: int = 0
        self.received: int = 0
        self.posted: int = 0
        self.post_errors: int = 0
        self.post_elapsed_s: float = 0.0
        self.drain_elapsed_s: float = 0.0
        self.ready = threading.Event()
        self.done = threading.Event()
        self.error: str | None = None

        self._pump_thread = threading.Thread(
            target=self._run_pump, name=f"cul-hwnd-pump-{idx}", daemon=True
        )

    def start(self) -> None:
        self._pump_thread.start()
        if not self.ready.wait(timeout=10.0):
            raise RuntimeError(f"Window {self.idx} pump failed to become ready")
        if self.error:
            raise RuntimeError(f"Window {self.idx} error: {self.error}")

    def _run_pump(self) -> None:
        try:
            hwnd = self.user32.CreateWindowExW(
                0,
                self.class_name,
                f"cul-bench-{self.idx}",
                0,
                0,
                0,
                0,
                0,
                HWND_MESSAGE,
                None,
                self.hinstance,
                None,
            )
            if not hwnd:
                err = ctypes.get_last_error()
                self.error = f"CreateWindowExW failed (err={err})"
                self.ready.set()
                return

            self.hwnd = int(hwnd)
            # Register self for WndProc dispatch
            _WINDOW_REGISTRY[self.hwnd] = self
            self.ready.set()

            msg = MSG()
            get_msg = self.user32.GetMessageW
            dispatch = self.user32.DispatchMessageW
            msg_ptr = ctypes.byref(msg)
            while True:
                ret = get_msg(msg_ptr, hwnd, 0, 0)
                if ret <= 0:
                    break
                dispatch(msg_ptr)
        except Exception as exc:  # pragma: no cover - defensive
            self.error = repr(exc)
            self.ready.set()
        finally:
            if self.hwnd:
                _WINDOW_REGISTRY.pop(self.hwnd, None)
            self.done.set()

    def stop(self) -> None:
        if self.hwnd:
            self.user32.PostMessageW(wintypes.HWND(self.hwnd), WM_QUIT, 0, 0)
        self._pump_thread.join(timeout=5.0)
        if self.hwnd:
            self.user32.DestroyWindow(wintypes.HWND(self.hwnd))
            self.hwnd = 0


_WINDOW_REGISTRY: dict[int, WindowWorker] = {}


def _make_wndproc(user32):
    def _wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_BENCH:
            worker = _WINDOW_REGISTRY.get(int(hwnd) if hwnd else 0)
            if worker is not None:
                worker.received += 1
            return 0
        if msg == WM_BENCH_DONE:
            worker = _WINDOW_REGISTRY.get(int(hwnd) if hwnd else 0)
            if worker is not None:
                worker.done.set()
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    return WNDPROC(_wndproc)


def run_tier(
    user32,
    hinstance,
    class_name: str,
    window_count: int,
    messages_per_window: int,
    baseline_khz: float,
) -> dict[str, Any]:
    cursor_before = _get_cursor_pos(user32)
    fg_before = _get_foreground_hwnd(user32)

    workers = [
        WindowWorker(i, user32, hinstance, class_name, messages_per_window)
        for i in range(window_count)
    ]
    for w in workers:
        w.start()

    barrier = threading.Barrier(window_count + 1)
    post_msg = user32.PostMessageW

    def _producer(w: WindowWorker) -> None:
        hwnd = wintypes.HWND(w.hwnd)
        posted = 0
        errors = 0
        barrier.wait()
        t0 = time.perf_counter()
        for seq in range(messages_per_window):
            if post_msg(hwnd, WM_BENCH, seq, w.idx):
                posted += 1
            else:
                errors += 1
        # Sentinel to mark end of queue for this window
        post_msg(hwnd, WM_BENCH_DONE, 0, 0)
        w.post_elapsed_s = time.perf_counter() - t0
        w.posted = posted
        w.post_errors = errors

    producers = [
        threading.Thread(target=_producer, args=(w,), name=f"cul-producer-{i}", daemon=True)
        for i, w in enumerate(workers)
    ]
    for p in producers:
        p.start()

    barrier.wait()
    t_start = time.perf_counter()

    for p in producers:
        p.join(timeout=60.0)
    for w in workers:
        if not w.done.wait(timeout=60.0):
            raise TimeoutError(f"Window {w.idx} did not drain WM_BENCH_DONE within 60s")
        w.drain_elapsed_s = time.perf_counter() - t_start

    total_elapsed_s = time.perf_counter() - t_start

    cursor_after = _get_cursor_pos(user32)
    fg_after = _get_foreground_hwnd(user32)

    for w in workers:
        w.stop()

    total_posted = sum(w.posted for w in workers)
    total_received = sum(w.received for w in workers)
    total_errors = sum(w.post_errors for w in workers)
    dropped = total_posted - total_received
    drop_rate = (dropped / total_posted) if total_posted else 0.0

    total_hz = total_received / total_elapsed_s if total_elapsed_s > 0 else 0.0
    total_khz = total_hz / 1000.0
    per_window_khz = total_khz / window_count if window_count > 0 else 0.0

    cursor_stolen = (
        cursor_before is not None and cursor_after is not None and cursor_before != cursor_after
    )
    fg_stolen = fg_before != fg_after

    return {
        "windows": window_count,
        "messages_per_window": messages_per_window,
        "messages_posted": total_posted,
        "messages_received": total_received,
        "post_errors": total_errors,
        "dropped": dropped,
        "drop_rate": round(drop_rate, 6),
        "elapsed_s": round(total_elapsed_s, 6),
        "total_hz": round(total_hz, 2),
        "total_khz": round(total_khz, 3),
        "per_window_khz": round(per_window_khz, 3),
        "exceeded_baseline_26_9_khz": total_khz > baseline_khz,
        "cursor_before": list(cursor_before) if cursor_before is not None else None,
        "cursor_after": list(cursor_after) if cursor_after is not None else None,
        "cursor_stolen": cursor_stolen,
        "foreground_before": fg_before,
        "foreground_after": fg_after,
        "foreground_stolen": fg_stolen,
        "per_window": [
            {
                "idx": w.idx,
                "posted": w.posted,
                "received": w.received,
                "post_errors": w.post_errors,
                "post_elapsed_s": round(w.post_elapsed_s, 6),
                "drain_elapsed_s": round(w.drain_elapsed_s, 6),
            }
            for w in workers
        ],
    }


def main(argv: list[str] | None = None) -> int:
    if sys.platform != "win32":
        print(json.dumps({"error": "cul_hwnd_scaling_bench.py requires Windows (win32)"}))
        return 1

    parser = argparse.ArgumentParser(description="Multi-window PostMessageW scaling benchmark")
    parser.add_argument(
        "--windows",
        default="1,2,4,8",
        help="Comma-separated list of window counts to test (default: 1,2,4,8)",
    )
    parser.add_argument(
        "--messages-per-window",
        type=int,
        default=5000,
        help="Number of WM_BENCH messages posted to each window (default: 5000)",
    )
    parser.add_argument(
        "--baseline-khz",
        type=float,
        default=26.9,
        help="Target baseline throughput in kHz to compare against (default: 26.9)",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Optional path to write JSON output",
    )
    args = parser.parse_args(argv)

    counts = [int(x.strip()) for x in args.windows.split(",") if x.strip()]
    user32, kernel32 = _setup_win32()
    hinstance = kernel32.GetModuleHandleW(None)
    class_name = f"FractalpusCulHwndBench_{os.getpid()}"
    wndproc = _make_wndproc(user32)

    wc = WNDCLASSW()
    wc.lpfnWndProc = wndproc
    wc.hInstance = hinstance
    wc.lpszClassName = class_name

    atom = user32.RegisterClassW(ctypes.byref(wc))
    if not atom:
        raise RuntimeError(f"RegisterClassW failed (err={ctypes.get_last_error()})")

    try:
        tiers = []
        for n in counts:
            res = run_tier(
                user32=user32,
                hinstance=hinstance,
                class_name=class_name,
                window_count=n,
                messages_per_window=args.messages_per_window,
                baseline_khz=args.baseline_khz,
            )
            tiers.append(res)
    finally:
        user32.UnregisterClassW(class_name, hinstance)

    payload = {
        "benchmark": "cul_hwnd_scaling_postmessagew",
        "timestamp_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "baseline_khz": args.baseline_khz,
        "messages_per_window": args.messages_per_window,
        "tiers": tiers,
    }

    text = json.dumps(payload, indent=2)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
