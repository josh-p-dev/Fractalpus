"""Tier 2 Win32 0-Popup Canary.

Verifies that Fractalpus hook bursts and CLI subprocesses do not spawn visible
console windows (cmd/powershell/Windows Terminal/mintty/PseudoConsole) on Windows.

On Windows (or when ``enum_windows_fn`` is injected for unit tests), runs a live
``EnumWindows`` + Toolhelp32 descendant-PID soak loop. On POSIX without an
injected enumerator, runs an honest static AST check over ``fractalpus/`` and
``hooks/`` for silent subprocess flags.
"""

from __future__ import annotations

import argparse
import ast
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

CONSOLE_WINDOW_CLASSES: tuple[str, ...] = (
    "ConsoleWindowClass",
    "CASCADIA_HOSTING_WINDOW_CLASS",
    "PseudoConsoleWindow",
    "mintty",
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _is_windows() -> bool:
    """Return True on Windows (isolated helper so tests can monkeypatch safely)."""
    return os.name == "nt"


def _query_process_image_name(pid: int) -> str:
    """Return executable path for ``pid`` using QueryFullProcessImageNameW."""
    if os.name != "nt" or pid <= 0:
        return ""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf_len = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def enum_visible_windows() -> list[dict[str, Any]]:
    """Enumerate top-level visible windows via Win32 ``EnumWindows``."""
    if os.name != "nt":
        return []

    user32 = ctypes.windll.user32
    windows: list[dict[str, Any]] = []
    class_buf = ctypes.create_unicode_buffer(256)

    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @enum_proc_type
    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetClassNameW(hwnd, class_buf, len(class_buf))
        class_name = class_buf.value[:length] if length > 0 else ""
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pid_val = int(pid.value)
        image_name = _query_process_image_name(pid_val) if class_name in CONSOLE_WINDOW_CLASSES else ""
        windows.append(
            {
                "hwnd": int(hwnd),
                "pid": pid_val,
                "class_name": class_name,
                "visible": True,
                "image_name": image_name,
            }
        )
        return True

    user32.EnumWindows(_callback, 0)
    return windows


def get_descendant_pids(root_pid: int) -> set[int]:
    """Return ``{root_pid}`` plus all transitive child PIDs using Toolhelp32."""
    descendants: set[int] = {int(root_pid)}
    if os.name != "nt":
        return descendants

    kernel32 = ctypes.windll.kernel32
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        return descendants

    children_by_parent: dict[int, list[int]] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            pid = int(entry.th32ProcessID)
            ppid = int(entry.th32ParentProcessID)
            children_by_parent.setdefault(ppid, []).append(pid)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)

    stack = [int(root_pid)]
    while stack:
        current = stack.pop()
        for child in children_by_parent.get(current, ()):
            if child not in descendants:
                descendants.add(child)
                stack.append(child)
    return descendants


def detect_console_popups(
    baseline_hwnds: set[int],
    current_windows: list[dict[str, Any]],
    descendant_pids: set[int],
) -> list[dict[str, Any]]:
    """Return newly visible console windows owned by any PID in ``descendant_pids``."""
    popups: list[dict[str, Any]] = []
    for win in current_windows:
        hwnd = int(win.get("hwnd", 0))
        pid = int(win.get("pid", 0))
        class_name = str(win.get("class_name", ""))
        visible = bool(win.get("visible", False))
        if (
            visible
            and hwnd not in baseline_hwnds
            and class_name in CONSOLE_WINDOW_CLASSES
            and pid in descendant_pids
        ):
            popups.append(
                {
                    "hwnd": hwnd,
                    "pid": pid,
                    "class_name": class_name,
                    "image_name": str(win.get("image_name", "")),
                    **({"cmdline": str(win["cmdline"])} if "cmdline" in win else {}),
                }
            )
    return popups


def _run_silent_workload(repo_root: Path, stop_event: threading.Event, stats: dict[str, Any]) -> None:
    """Exercise silent CLI and hook subprocess bursts until ``stop_event`` is set."""
    commands: list[list[str]] = [
        [sys.executable, "-B", "-m", "fractalpus.cli", "--help"],
    ]
    hook_script = repo_root / "hooks" / "fractalpus_hook_dispatcher.py"
    if hook_script.is_file():
        commands.append([sys.executable, "-B", str(hook_script), "--help"])

    iterations = 0
    errors: list[str] = []
    while not stop_event.is_set():
        cmd = commands[iterations % len(commands)]
        try:
            subprocess.run(
                cmd,
                cwd=str(repo_root),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=10,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
            iterations += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{cmd}: {exc}")
            break
        if stop_event.wait(0.1):
            break

    stats["workload_runs"] = iterations
    stats["workload_errors"] = errors


def _posix_static_check(repo_root: Path) -> dict[str, Any]:
    """Static AST check verifying subprocess.run/Popen calls pass silent flags."""
    violations: list[dict[str, Any]] = []
    files_scanned = 0
    for subdir in ("fractalpus", "hooks"):
        base = repo_root / subdir
        if not base.is_dir():
            continue
        for py_file in sorted(base.rglob("*.py")):
            files_scanned += 1
            try:
                source = py_file.read_text(encoding="utf-8")
                tree = ast.parse(source, filename=str(py_file))
            except (OSError, SyntaxError):
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if not (
                    isinstance(func, ast.Attribute)
                    and func.attr in {"run", "Popen"}
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "subprocess"
                ):
                    continue
                kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
                has_star_kwargs = any(kw.arg is None for kw in node.keywords)
                has_creationflags = "creationflags" in kw_names
                has_silent_helper = False
                if has_star_kwargs:
                    segment = ast.get_source_segment(source, node) or ""
                    has_silent_helper = "windows_silent_subprocess_kwargs" in segment
                if not (has_creationflags or has_silent_helper):
                    rel = py_file.relative_to(repo_root).as_posix()
                    violations.append({"file": rel, "line": node.lineno, "call": f"subprocess.{func.attr}"})

    return {
        "ok": len(violations) == 0,
        "verification_mode": "posix_static_check",
        "files_scanned": files_scanned,
        "violations": violations,
        "popups": [],
        "popup_count": 0,
    }


def run_win32_popup_canary(
    repo_root: Path | str | None = None,
    *,
    duration_s: float = 15.0,
    sample_interval_s: float = 0.05,
    enum_windows_fn: Callable[[], list[dict[str, Any]]] | None = None,
    get_descendant_pids_fn: Callable[[int], set[int]] | None = None,
    run_workload: bool = True,
) -> dict[str, Any]:
    """Run the Tier 2 Win32 0-Popup Canary soak or POSIX static fallback."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    if not _is_windows() and enum_windows_fn is None:
        return _posix_static_check(root)

    enum_fn = enum_windows_fn if enum_windows_fn is not None else enum_visible_windows
    pid_fn = get_descendant_pids_fn if get_descendant_pids_fn is not None else get_descendant_pids

    baseline_windows = enum_fn()
    baseline_hwnds = {int(w.get("hwnd", 0)) for w in baseline_windows}

    stop_event = threading.Event()
    workload_stats: dict[str, Any] = {"workload_runs": 0, "workload_errors": []}
    worker: threading.Thread | None = None
    if run_workload:
        worker = threading.Thread(
            target=_run_silent_workload,
            args=(root, stop_event, workload_stats),
            daemon=True,
        )
        worker.start()

    seen_hwnds: set[int] = set()
    popups: list[dict[str, Any]] = []
    samples = 0
    root_pid = os.getpid()
    started = time.monotonic()
    deadline = started + max(0.0, float(duration_s))

    try:
        while True:
            samples += 1
            current_windows = enum_fn()
            descendant_pids = pid_fn(root_pid)
            detected = detect_console_popups(baseline_hwnds, current_windows, descendant_pids)
            for popup in detected:
                hwnd = int(popup["hwnd"])
                if hwnd not in seen_hwnds:
                    seen_hwnds.add(hwnd)
                    popups.append(popup)
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.0, float(sample_interval_s)))
    finally:
        stop_event.set()
        if worker is not None:
            worker.join(timeout=5.0)

    elapsed_s = round(time.monotonic() - started, 3)
    return {
        "ok": len(popups) == 0,
        "verification_mode": "win32_live_enum_windows",
        "duration_s": float(duration_s),
        "elapsed_s": elapsed_s,
        "sample_interval_s": float(sample_interval_s),
        "samples": samples,
        "baseline_hwnd_count": len(baseline_hwnds),
        "popups": popups,
        "popup_count": len(popups),
        "workload_runs": workload_stats["workload_runs"],
        "workload_errors": workload_stats["workload_errors"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tier 2 Win32 0-Popup Canary")
    parser.add_argument("--duration", type=float, default=15.0, help="Soak duration in seconds (default: 15.0)")
    parser.add_argument("--repo", type=str, default=None, help="Repository root path")
    parser.add_argument("--json", action="store_true", help="Print JSON report to stdout")
    args = parser.parse_args(argv)

    result = run_win32_popup_canary(repo_root=args.repo, duration_s=args.duration)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "PASS" if result["ok"] else "FAIL"
        print(
            f"[win32_popup_canary] {status} mode={result['verification_mode']} "
            f"popups={result['popup_count']}"
        )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
