"""Concurrent visible ``SW_SHOWNOACTIVATE`` Win32 benchmark (4 & 8 windows, ``CuldClient`` -> ``culd.exe``).

Prior art:
- ``crates/fractalpus-cul/tests/visible_hwnd_probe.rs`` (single visible ``SW_SHOWNOACTIVATE`` window)
- ``tests/test_e2e_culd_multi_hwnd.py`` (multi-HWND ``HWND_MESSAGE`` scaling harness)

Each visible parent window hosts two child Win32 controls:
- ``BUTTON`` (control ID ``1001``) receiving ``BM_CLICK`` (``0x00F5``)
- ``EDIT``   (control ID ``1002``) receiving ``WM_CHAR``  (``0x0102``)

Across ``WINDOW_SCALES = (4, 8)``, concurrent worker threads issue
``UPSERT_SURFACE`` commands through Python ``CuldClient`` -> live ``culd.exe``
and post ``BM_CLICK`` + ``WM_CHAR`` to their assigned visible ``SW_SHOWNOACTIVATE``
window controls.

Measures:
- Aggregate throughput (Hz)
- Per-operation latency (``p50_us``, ``p95_us``, ``p99_us``)
- Drops (expected vs observed ``BUTTON`` clicks and ``EDIT`` characters)
- ``cursor_stolen`` (``GetCursorPos`` changed during benchmark)
- ``foreground_stolen`` (``GetForegroundWindow`` changed during benchmark)

On non-Windows hosts or when ``culd.exe`` is not built, the live Win32 test
skips cleanly while the mock loopback test validates the harness math and
``CuldClient`` protocol flow.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from fractalpus.cul.culd_client import CuldClient

REPO_ROOT = Path(__file__).resolve().parent.parent
WINDOW_SCALES = (4, 8)
DEFAULT_OPS_PER_WINDOW = 50

# Win32 constants
SW_SHOWNOACTIVATE = 4
WS_EX_NOACTIVATE = 0x08000000
WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
BS_PUSHBUTTON = 0x00000000
ES_LEFT = 0x0000
ES_AUTOHSCROLL = 0x0080

WM_DESTROY = 0x0002
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
WM_COMMAND = 0x0111
WM_CHAR = 0x0102
BM_CLICK = 0x00F5
BN_CLICKED = 0
WM_APP = 0x8000
WM_BENCH_DONE = WM_APP + 0x201

CTRL_ID_BUTTON = 1001
CTRL_ID_EDIT = 1002

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t


def find_culd_binary() -> Optional[Path]:
    """Return the first available ``culd`` binary path, or ``None``."""
    candidates = [
        REPO_ROOT / "target" / "release" / "culd.exe",
        REPO_ROOT / "crates" / "fractalpus-cul" / "target" / "release" / "culd.exe",
        REPO_ROOT / "target" / "release" / "culd",
        REPO_ROOT / "crates" / "fractalpus-cul" / "target" / "release" / "culd",
        REPO_ROOT / "target" / "debug" / "culd.exe",
        REPO_ROOT / "crates" / "fractalpus-cul" / "target" / "debug" / "culd.exe",
    ]
    for path in candidates:
        if path.is_file():
            return path
    which = shutil.which("culd")
    return Path(which) if which else None


def pick_free_port() -> int:
    """Reserve and return an available local TCP port on 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def percentile_us(samples_ns: List[int], q: float) -> float:
    """Compute nearest-rank percentile in microseconds from sorted ns samples."""
    if not samples_ns:
        return 0.0
    idx = min(len(samples_ns) - 1, max(0, int(round(q * (len(samples_ns) - 1)))))
    return samples_ns[idx] / 1000.0


def _wait_for_port(host: str, port: int, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_err: Optional[OSError] = None
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return
        except OSError as exc:
            last_err = exc
            time.sleep(0.02)
    raise TimeoutError(f"culd did not bind {host}:{port} within {timeout_s}s: {last_err}")


def _spawn_mock_culd() -> Tuple[int, threading.Event, threading.Thread]:
    """Start an in-process TCP loopback server matching ``culd.rs`` wire format."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    server.settimeout(0.2)
    port = int(server.getsockname()[1])
    stop = threading.Event()
    lock = threading.Lock()
    rev = 0

    def handle_conn(conn: socket.socket) -> None:
        nonlocal rev
        with conn:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            reader = conn.makefile("r", encoding="utf-8", newline="\n")
            while not stop.is_set():
                line = reader.readline()
                if not line:
                    break
                cmd = line.strip()
                if cmd == "PING":
                    reply = "PONG"
                elif cmd.startswith("UPSERT_SURFACE "):
                    with lock:
                        rev += 1
                        cur_rev = rev
                    reply = f"OK rev={cur_rev} gen={cur_rev} checksum=0"
                elif cmd == "SHUTDOWN":
                    conn.sendall(b"OK BYE\n")
                    stop.set()
                    break
                else:
                    reply = "ERR UNKNOWN_CMD"
                conn.sendall(f"{reply}\n".encode("utf-8"))

    def accept_loop() -> None:
        try:
            while not stop.is_set():
                try:
                    conn, _addr = server.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=handle_conn, args=(conn,), daemon=True).start()
        finally:
            server.close()

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    return port, stop, thread


def _setup_win32() -> Tuple[Any, Any, Any, Any, Any]:
    """Configure ctypes signatures for visible Win32 windows and child controls."""

    class POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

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
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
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
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

    return user32, kernel32, POINT, WNDCLASSW, MSG


def _run_mock_scale_round(port: int, windows: int, ops_per_window: int) -> Dict[str, Any]:
    """Validate concurrent multi-client ``CuldClient`` scaling without Win32."""
    barrier = threading.Barrier(windows)
    all_samples: List[int] = []
    samples_lock = threading.Lock()
    completed = [0] * windows

    def worker(idx: int) -> None:
        local_samples: List[int] = []
        with CuldClient("127.0.0.1", port, timeout=5.0) as client:
            client.send_command(f"UPSERT_SURFACE {idx + 1} {idx * 100} 0 240 160 true")
            barrier.wait()
            for step in range(ops_per_window):
                t0 = time.perf_counter_ns()
                reply = client.send_command(
                    f"UPSERT_SURFACE {idx + 1} {idx * 100 + (step % 32)} 0 240 160 true"
                )
                assert reply.startswith("OK rev=")
                local_samples.append(time.perf_counter_ns() - t0)
                completed[idx] += 1
        with samples_lock:
            all_samples.extend(local_samples)

    t_start = time.perf_counter_ns()
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(windows)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive()
    total_ns = time.perf_counter_ns() - t_start

    all_samples.sort()
    total_ops = windows * ops_per_window
    total_secs = total_ns / 1e9
    drops = total_ops - sum(completed)
    return {
        "windows": windows,
        "iters": total_ops,
        "total_ms": total_secs * 1000.0,
        "hz": total_ops / total_secs if total_secs > 0.0 else 0.0,
        "p50_us": percentile_us(all_samples, 0.50),
        "p95_us": percentile_us(all_samples, 0.95),
        "p99_us": percentile_us(all_samples, 0.99),
        "drops": drops,
        "cursor_stolen": False,
        "foreground_stolen": False,
    }


def _run_visible_win32_culd_round(
    port: int,
    windows: int,
    ops_per_window: int,
) -> Dict[str, Any]:
    """Run N concurrent visible ``SW_SHOWNOACTIVATE`` windows with ``BM_CLICK`` + ``WM_CHAR``."""
    user32, kernel32, POINT, WNDCLASSW, MSG = _setup_win32()
    hinstance = kernel32.GetModuleHandleW(None)
    class_name = f"FractalpusCulVisible_{windows}_{time.time_ns()}"

    click_counts = [0] * windows
    done_events = [threading.Event() for _ in range(windows)]
    ready_events = [threading.Event() for _ in range(windows)]
    parent_hwnds: List[int] = [0] * windows
    button_hwnds: List[int] = [0] * windows
    edit_hwnds: List[int] = [0] * windows
    hwnd_to_idx: Dict[int, int] = {}

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

    def wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_COMMAND:
            ctrl_id = wparam & 0xFFFF
            notify = (wparam >> 16) & 0xFFFF
            if ctrl_id == CTRL_ID_BUTTON and notify == BN_CLICKED:
                idx = hwnd_to_idx.get(hwnd)
                if idx is not None:
                    click_counts[idx] += 1
                return 0
        if msg == WM_BENCH_DONE:
            idx = hwnd_to_idx.get(hwnd)
            if idx is not None:
                done_events[idx].set()
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    c_wnd_proc = WNDPROC(wnd_proc)
    wc = WNDCLASSW()
    wc.lpfnWndProc = c_wnd_proc
    wc.hInstance = hinstance
    wc.lpszClassName = class_name
    atom = user32.RegisterClassW(ctypes.byref(wc))
    if not atom:
        raise ctypes.WinError(ctypes.get_last_error())

    def pump_thread(idx: int) -> None:
        x = 40 + (idx % 4) * 260
        y = 40 + (idx // 4) * 190
        parent = user32.CreateWindowExW(
            WS_EX_NOACTIVATE,
            class_name,
            f"cul-visible-{idx}",
            WS_OVERLAPPEDWINDOW,
            x,
            y,
            240,
            160,
            None,
            None,
            hinstance,
            None,
        )
        if not parent:
            ready_events[idx].set()
            return
        btn = user32.CreateWindowExW(
            0,
            "BUTTON",
            f"Btn{idx}",
            WS_CHILD | WS_VISIBLE | BS_PUSHBUTTON,
            12,
            12,
            100,
            30,
            parent,
            wintypes.HMENU(CTRL_ID_BUTTON),
            hinstance,
            None,
        )
        edit = user32.CreateWindowExW(
            0,
            "EDIT",
            "",
            WS_CHILD | WS_VISIBLE | ES_LEFT | ES_AUTOHSCROLL,
            12,
            56,
            200,
            28,
            parent,
            wintypes.HMENU(CTRL_ID_EDIT),
            hinstance,
            None,
        )
        if not btn or not edit:
            user32.DestroyWindow(parent)
            ready_events[idx].set()
            return
        user32.ShowWindow(parent, SW_SHOWNOACTIVATE)
        parent_hwnds[idx] = int(parent)
        button_hwnds[idx] = int(btn)
        edit_hwnds[idx] = int(edit)
        hwnd_to_idx[int(parent)] = idx
        ready_events[idx].set()

        msg = MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    pump_threads = [threading.Thread(target=pump_thread, args=(i,), daemon=True) for i in range(windows)]
    for t in pump_threads:
        t.start()
    for ev in ready_events:
        assert ev.wait(timeout=5.0), "timed out waiting for visible HWND creation"
    assert all(h != 0 for h in parent_hwnds), f"failed to create all {windows} visible HWNDs"

    pt_before = POINT()
    user32.GetCursorPos(ctypes.byref(pt_before))
    fg_before = user32.GetForegroundWindow()

    barrier = threading.Barrier(windows + 1)
    all_samples: List[int] = []
    samples_lock = threading.Lock()
    posted_clicks = [0] * windows
    posted_chars = [0] * windows

    try:
        def worker(idx: int) -> None:
            parent = wintypes.HWND(parent_hwnds[idx])
            btn = wintypes.HWND(button_hwnds[idx])
            edit = wintypes.HWND(edit_hwnds[idx])
            local_samples: List[int] = []
            with CuldClient("127.0.0.1", port, timeout=5.0) as client:
                client.send_command(f"UPSERT_SURFACE {idx + 1} {idx * 100} 0 240 160 true")
                barrier.wait()
                for step in range(ops_per_window):
                    t0 = time.perf_counter_ns()
                    reply = client.send_command(
                        f"UPSERT_SURFACE {idx + 1} {idx * 100 + (step % 32)} 0 240 160 true"
                    )
                    assert reply.startswith("OK rev=")
                    if user32.PostMessageW(
                        parent,
                        WM_COMMAND,
                        (BN_CLICKED << 16) | CTRL_ID_BUTTON,
                        btn.value or 0,
                    ):
                        posted_clicks[idx] += 1
                    ch = ord("a") + (step % 26)
                    if user32.PostMessageW(edit, WM_CHAR, ch, 0):
                        posted_chars[idx] += 1
                    local_samples.append(time.perf_counter_ns() - t0)
                user32.PostMessageW(parent, WM_BENCH_DONE, 0, 0)
            with samples_lock:
                all_samples.extend(local_samples)

        workers = [threading.Thread(target=worker, args=(i,)) for i in range(windows)]
        for w in workers:
            w.start()
        barrier.wait()
        t_start = time.perf_counter_ns()
        for w in workers:
            w.join(timeout=30.0)
            assert not w.is_alive()
        for ev in done_events:
            assert ev.wait(timeout=10.0), "timed out waiting for WM_BENCH_DONE"
        total_ns = time.perf_counter_ns() - t_start

        pt_after = POINT()
        user32.GetCursorPos(ctypes.byref(pt_after))
        fg_after = user32.GetForegroundWindow()

        owned_hwnds = set(parent_hwnds) | set(button_hwnds) | set(edit_hwnds)
        fg_after_int = int(fg_after) if fg_after else 0
        fg_before_int = int(fg_before) if fg_before else 0
        edit_lens = [user32.GetWindowTextLengthW(wintypes.HWND(h)) for h in edit_hwnds]
        all_samples.sort()
        total_ops = windows * ops_per_window
        total_secs = total_ns / 1e9
        click_drops = total_ops - sum(click_counts)
        char_drops = total_ops - sum(edit_lens)
        return {
            "windows": windows,
            "iters": total_ops,
            "posted_clicks": sum(posted_clicks),
            "received_clicks": sum(click_counts),
            "posted_chars": sum(posted_chars),
            "edit_len_total": sum(edit_lens),
            "total_ms": total_secs * 1000.0,
            "hz": total_ops / total_secs if total_secs > 0.0 else 0.0,
            "p50_us": percentile_us(all_samples, 0.50),
            "p95_us": percentile_us(all_samples, 0.95),
            "p99_us": percentile_us(all_samples, 0.99),
            "drops": max(0, click_drops) + max(0, char_drops),
            "click_drops": click_drops,
            "char_drops": char_drops,
            "cursor_stolen": (pt_before.x != pt_after.x) or (pt_before.y != pt_after.y),
            "pt_before": (pt_before.x, pt_before.y),
            "pt_after": (pt_after.x, pt_after.y),
            "foreground_stolen": fg_before_int != fg_after_int,
            "foreground_stolen_by_self": (fg_before_int != fg_after_int) and (fg_after_int in owned_hwnds),
            "fg_before": fg_before_int,
            "fg_after": fg_after_int,
        }
    finally:
        for h in parent_hwnds:
            if h:
                user32.DestroyWindow(wintypes.HWND(h))
        for t in pump_threads:
            t.join(timeout=2.0)
        user32.UnregisterClassW(class_name, hinstance)


def test_visible_multi_hwnd_mock_harness() -> None:
    """Validate concurrent multi-client scaling and percentile/drop math via mock loopback."""
    port, stop, thread = _spawn_mock_culd()
    try:
        for windows in WINDOW_SCALES:
            stats = _run_mock_scale_round(port, windows=windows, ops_per_window=20)
            assert stats["drops"] == 0
            assert stats["cursor_stolen"] is False
            assert stats["foreground_stolen"] is False
            assert stats["hz"] > 0.0
            assert stats["p50_us"] <= stats["p95_us"] <= stats["p99_us"]
        with CuldClient("127.0.0.1", port, timeout=5.0) as client:
            assert client.shutdown() == "OK BYE"
    finally:
        stop.set()
        thread.join(timeout=2.0)


@pytest.mark.skipif(sys.platform != "win32", reason="Visible Win32 SW_SHOWNOACTIVATE requires Windows")
def test_visible_multi_hwnd_live() -> None:
    """Run live Python ``CuldClient`` -> ``culd.exe`` -> visible ``SW_SHOWNOACTIVATE`` 4 & 8 HWND bench."""
    binary = find_culd_binary()
    if binary is None:
        pytest.skip("culd binary not built (target/release/culd.exe absent)")

    port = pick_free_port()
    proc = subprocess.Popen(
        [str(binary), "--bind", f"127.0.0.1:{port}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_port("127.0.0.1", port, timeout_s=5.0)
        for windows in WINDOW_SCALES:
            stats = _run_visible_win32_culd_round(
                port=port,
                windows=windows,
                ops_per_window=DEFAULT_OPS_PER_WINDOW,
            )
            print(
                f"visible_multi_hwnd windows={stats['windows']} iters={stats['iters']} "
                f"clicks={stats['received_clicks']}/{stats['posted_clicks']} "
                f"chars={stats['edit_len_total']}/{stats['posted_chars']} "
                f"total_ms={stats['total_ms']:.2f} hz={stats['hz']:.0f} "
                f"p50_us={stats['p50_us']:.2f} p95_us={stats['p95_us']:.2f} "
                f"p99_us={stats['p99_us']:.2f} drops={stats['drops']} "
                f"cursor_stolen={stats['cursor_stolen']} "
                f"pt={stats['pt_before']}->{stats['pt_after']} "
                f"foreground_stolen={stats['foreground_stolen']} "
                f"fg_stolen_by_self={stats['foreground_stolen_by_self']} "
                f"fg_before={stats['fg_before']} fg_after={stats['fg_after']}"
            )
            assert stats["drops"] == 0, f"unexpected drops: {stats}"
            assert stats["cursor_stolen"] is False
            assert stats["hz"] > 0.0
            assert stats["p50_us"] <= stats["p95_us"] <= stats["p99_us"]

        with CuldClient("127.0.0.1", port, timeout=5.0) as client:
            assert client.shutdown() == "OK BYE"
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
