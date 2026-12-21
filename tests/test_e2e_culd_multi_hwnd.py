"""End-to-end combined live benchmark: Python ``CuldClient`` -> ``culd.exe`` -> Win32 multi-HWND ``PostMessageW``.

Exercises the real TCP loopback protocol in ``crates/fractalpus-cul/src/bin/culd.rs``
alongside concurrent Win32 message-only windows (``HWND_MESSAGE``), scaling across
``(1, 2, 4, 8)`` windows.

Measures:
- Aggregate throughput (Hz)
- Per-operation round-trip + ``PostMessageW`` latency (``p50_us``, ``p95_us``, ``p99_us``)
- Message drops (``posted != received``)
- ``cursor_stolen`` (``GetCursorPos`` changed during benchmark)
- ``foreground_stolen`` (``GetForegroundWindow`` changed during benchmark)

On non-Windows hosts or when ``culd.exe`` is not built, the live Win32 test
gracefully skips while the mock loopback test still validates the harness math
and ``CuldClient`` protocol flow.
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
WINDOW_SCALES = (1, 2, 4, 8)
DEFAULT_OPS_PER_WINDOW = 200

# Win32 constants
WM_DESTROY = 0x0002
WM_QUIT = 0x0012
WM_APP = 0x8000
WM_BENCH = WM_APP + 0x100
WM_BENCH_DONE = WM_APP + 0x101
HWND_MESSAGE = -3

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
    surfaces: Dict[int, Tuple[int, int]] = {}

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
                    parts = cmd.split()
                    sid = int(parts[1])
                    x = int(parts[2])
                    y = int(parts[3])
                    with lock:
                        rev += 1
                        surfaces[sid] = (x, y)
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
    """Configure ctypes signatures for user32/kernel32 message-only windows."""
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
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

    return user32, kernel32, POINT, WNDCLASSW, MSG


def _run_mock_scale_round(port: int, windows: int, ops_per_window: int) -> Dict[str, Any]:
    """Validate concurrent multi-client ``CuldClient`` scaling without Win32."""
    barrier = threading.Barrier(windows)
    all_samples: List[int] = []
    samples_lock = threading.Lock()
    received_counts = [0] * windows

    def worker(idx: int) -> None:
        local_samples: List[int] = []
        with CuldClient("127.0.0.1", port, timeout=5.0) as client:
            client.send_command(f"UPSERT_SURFACE {idx + 1} {idx * 100} 0 128 128 true")
            barrier.wait()
            for step in range(ops_per_window):
                t0 = time.perf_counter_ns()
                reply = client.send_command(
                    f"UPSERT_SURFACE {idx + 1} {idx * 100 + (step % 32)} 0 128 128 true"
                )
                assert reply.startswith("OK rev=")
                local_samples.append(time.perf_counter_ns() - t0)
                received_counts[idx] += 1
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
    drops = total_ops - sum(received_counts)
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


def _run_win32_culd_scale_round(
    port: int,
    windows: int,
    ops_per_window: int,
) -> Dict[str, Any]:
    """Run N concurrent Win32 message-only windows driven by ``CuldClient`` -> ``culd.exe``."""
    user32, kernel32, POINT, WNDCLASSW, MSG = _setup_win32()
    hinstance = kernel32.GetModuleHandleW(None)
    class_name = f"FractalpusCulE2E_{windows}_{time.time_ns()}"

    received_counts = [0] * windows
    done_events = [threading.Event() for _ in range(windows)]
    ready_events = [threading.Event() for _ in range(windows)]
    hwnds: List[int] = [0] * windows
    hwnd_to_idx: Dict[int, int] = {}

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

    def wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_BENCH:
            idx = hwnd_to_idx.get(hwnd)
            if idx is not None:
                received_counts[idx] += 1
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
        hwnd = user32.CreateWindowExW(
            0,
            class_name,
            f"cul-e2e-{idx}",
            0,
            0,
            0,
            0,
            0,
            wintypes.HWND(HWND_MESSAGE),
            None,
            hinstance,
            None,
        )
        if not hwnd:
            ready_events[idx].set()
            return
        hwnds[idx] = int(hwnd)
        hwnd_to_idx[int(hwnd)] = idx
        ready_events[idx].set()

        msg = MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    pump_threads = [threading.Thread(target=pump_thread, args=(i,), daemon=True) for i in range(windows)]
    for t in pump_threads:
        t.start()
    for ev in ready_events:
        assert ev.wait(timeout=5.0), "timed out waiting for HWND creation"
    assert all(h != 0 for h in hwnds), f"failed to create all {windows} HWNDs"

    pt_before = POINT()
    user32.GetCursorPos(ctypes.byref(pt_before))
    fg_before = user32.GetForegroundWindow()

    barrier = threading.Barrier(windows)
    all_samples: List[int] = []
    samples_lock = threading.Lock()
    posted_counts = [0] * windows

    try:
        def worker(idx: int) -> None:
            hwnd = wintypes.HWND(hwnds[idx])
            local_samples: List[int] = []
            with CuldClient("127.0.0.1", port, timeout=5.0) as client:
                client.send_command(f"UPSERT_SURFACE {idx + 1} {idx * 100} 0 128 128 true")
                barrier.wait()
                for step in range(ops_per_window):
                    t0 = time.perf_counter_ns()
                    reply = client.send_command(
                        f"UPSERT_SURFACE {idx + 1} {idx * 100 + (step % 32)} 0 128 128 true"
                    )
                    assert reply.startswith("OK rev=")
                    ok = user32.PostMessageW(hwnd, WM_BENCH, step, idx)
                    if ok:
                        posted_counts[idx] += 1
                    local_samples.append(time.perf_counter_ns() - t0)
                user32.PostMessageW(hwnd, WM_BENCH_DONE, 0, 0)
            with samples_lock:
                all_samples.extend(local_samples)

        t_start = time.perf_counter_ns()
        workers = [threading.Thread(target=worker, args=(i,)) for i in range(windows)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=30.0)
            assert not w.is_alive()
        for ev in done_events:
            assert ev.wait(timeout=10.0), "timed out waiting for WM_BENCH_DONE"
        total_ns = time.perf_counter_ns() - t_start

        pt_after = POINT()
        user32.GetCursorPos(ctypes.byref(pt_after))
        fg_after = user32.GetForegroundWindow()

        all_samples.sort()
        total_ops = windows * ops_per_window
        total_secs = total_ns / 1e9
        drops = (total_ops - sum(posted_counts)) + (sum(posted_counts) - sum(received_counts))
        return {
            "windows": windows,
            "iters": total_ops,
            "posted": sum(posted_counts),
            "received": sum(received_counts),
            "total_ms": total_secs * 1000.0,
            "hz": total_ops / total_secs if total_secs > 0.0 else 0.0,
            "p50_us": percentile_us(all_samples, 0.50),
            "p95_us": percentile_us(all_samples, 0.95),
            "p99_us": percentile_us(all_samples, 0.99),
            "drops": drops,
            "cursor_stolen": (pt_before.x != pt_after.x) or (pt_before.y != pt_after.y),
            "foreground_stolen": fg_before != fg_after,
        }
    finally:
        for h in hwnds:
            if h:
                user32.DestroyWindow(wintypes.HWND(h))
        for t in pump_threads:
            t.join(timeout=2.0)
        user32.UnregisterClassW(class_name, hinstance)


def test_e2e_culd_multi_hwnd_mock_harness() -> None:
    """Validate concurrent multi-client scaling and percentile/drop math via mock loopback."""
    port, stop, thread = _spawn_mock_culd()
    try:
        for windows in (1, 2, 4):
            stats = _run_mock_scale_round(port, windows=windows, ops_per_window=50)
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


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 PostMessageW requires Windows")
def test_e2e_culd_multi_hwnd_live() -> None:
    """Run live Python ``CuldClient`` -> ``culd.exe`` -> Win32 multi-HWND ``PostMessageW`` scaling."""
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
            stats = _run_win32_culd_scale_round(
                port=port,
                windows=windows,
                ops_per_window=DEFAULT_OPS_PER_WINDOW,
            )
            print(
                f"e2e_multi_hwnd windows={stats['windows']} iters={stats['iters']} "
                f"posted={stats['posted']} received={stats['received']} "
                f"total_ms={stats['total_ms']:.2f} hz={stats['hz']:.0f} "
                f"p50_us={stats['p50_us']:.2f} p95_us={stats['p95_us']:.2f} "
                f"p99_us={stats['p99_us']:.2f} drops={stats['drops']} "
                f"cursor_stolen={stats['cursor_stolen']} "
                f"foreground_stolen={stats['foreground_stolen']}"
            )
            assert stats["drops"] == 0
            assert stats["cursor_stolen"] is False
            assert stats["foreground_stolen"] is False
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
