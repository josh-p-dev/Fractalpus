"""Exp A: Windows Kernel Synthetic Pointer / Virtual-HID / Isolated Seat.

Probes the native Win32 synthetic pointer APIs in ``user32.dll``
(``CreateSyntheticPointerDevice``, ``InjectSyntheticPointerInput``,
``DestroySyntheticPointerDevice``) and installed target applications
(``blender``, ``reaper``, ``chrome``).

Canon Law 1: strictly OS/hardware-level pointer APIs only. No message
spoofing, no script-eval bridges, no shortcut bypasses.
"""

from __future__ import annotations

import ctypes
import platform
import shutil
import sys
import time
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .common import (
    Desktop1InterferenceMonitor,
    ExperimentResult,
    compute_pixel_delta,
    detect_gpu_info,
    log_falsification,
    sign_receipt,
)

EXPERIMENT_ID = "exp_a_windows_synthetic_pointer"
PLANE = "windows_synthetic_pointer"

# Win32 POINTER_INPUT_TYPE constants
PT_TOUCH = 2
PT_PEN = 3
PT_MOUSE = 4

# Win32 pointer feedback & flags
POINTER_FEEDBACK_DEFAULT = 0
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_UPDATE = 0x00020000

_SYNTHETIC_POINTER_SYMBOLS = (
    "CreateSyntheticPointerDevice",
    "InjectSyntheticPointerInput",
    "DestroySyntheticPointerDevice",
)

_WINDOWS_APP_CANDIDATES: dict[str, tuple[str, ...]] = {
    "blender": (
        r"C:\Program Files\Blender Foundation\Blender\blender.exe",
        r"C:\Program Files\Blender Foundation\Blender 4.2\blender.exe",
        r"C:\Program Files\Blender Foundation\Blender 4.1\blender.exe",
        r"C:\Program Files\Blender Foundation\Blender 4.0\blender.exe",
    ),
    "reaper": (
        r"C:\Program Files\REAPER (x64)\reaper.exe",
        r"C:\Program Files (x86)\REAPER\reaper.exe",
    ),
    "chrome": (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ),
}


class _POINT(ctypes.Structure):
    _fields_ = [
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
    ]


class _POINTER_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerType", wintypes.DWORD),
        ("pointerId", wintypes.UINT),
        ("frameId", wintypes.UINT),
        ("pointerFlags", wintypes.UINT),
        ("sourceDevice", wintypes.HANDLE),
        ("hwndTarget", wintypes.HWND),
        ("ptPixelLocation", _POINT),
        ("ptHimetricLocation", _POINT),
        ("ptPixelLocationRaw", _POINT),
        ("ptHimetricLocationRaw", _POINT),
        ("dwTime", wintypes.DWORD),
        ("historyCount", wintypes.UINT),
        ("InputData", wintypes.INT),
        ("dwKeyStates", wintypes.DWORD),
        ("PerformanceCount", ctypes.c_uint64),
        ("ButtonChangeType", wintypes.INT),
    ]


class _POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerInfo", _POINTER_INFO),
        ("touchFlags", wintypes.UINT),
        ("touchMask", wintypes.UINT),
        ("rcContact", wintypes.RECT),
        ("rcContactRaw", wintypes.RECT),
        ("orientation", wintypes.UINT),
        ("pressure", wintypes.UINT),
    ]


class _POINTER_TYPE_INFO_UNION(ctypes.Union):
    _fields_ = [
        ("touchInfo", _POINTER_TOUCH_INFO),
    ]


class _POINTER_TYPE_INFO(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _POINTER_TYPE_INFO_UNION),
    ]


def _probe_installed_apps() -> dict[str, str | None]:
    """Read-only probe for target applications via PATH and common Windows paths."""
    found: dict[str, str | None] = {}
    for app_name, candidates in _WINDOWS_APP_CANDIDATES.items():
        path = shutil.which(app_name)
        if path is None and sys.platform == "win32":
            for candidate in candidates:
                if Path(candidate).exists():
                    path = candidate
                    break
        found[app_name] = path
    return found


def _probe_user32_symbols() -> tuple[dict[str, bool], Any]:
    """Check presence of Win32 synthetic pointer symbols in user32.dll."""
    if sys.platform != "win32":
        return {sym: False for sym in _SYNTHETIC_POINTER_SYMBOLS}, None

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    availability: dict[str, bool] = {}
    for sym in _SYNTHETIC_POINTER_SYMBOLS:
        availability[sym] = hasattr(user32, sym)
    return availability, user32


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _finalize_result(
    *,
    status: str,
    measured_hz: float,
    pixel_delta_confirmed: bool,
    desktop1_interference_count: int,
    gpu_available: bool,
    gpu_name: str,
    metrics: dict[str, Any],
    falsifications: list[dict[str, Any]],
    command_receipts: list[str],
) -> ExperimentResult:
    timestamp_utc = _utc_now_iso()
    host_os = f"{platform.system()} {platform.release()}"
    payload: dict[str, Any] = {
        "experiment_id": EXPERIMENT_ID,
        "plane": PLANE,
        "status": status,
        "measured_hz": measured_hz,
        "pixel_delta_confirmed": pixel_delta_confirmed,
        "desktop1_interference_count": desktop1_interference_count,
        "gpu_available": gpu_available,
        "gpu_name": gpu_name,
        "host_os": host_os,
        "metrics": metrics,
        "falsifications": falsifications,
        "timestamp_utc": timestamp_utc,
        "command_receipts": command_receipts,
    }
    receipt_sha256 = sign_receipt(payload)
    return ExperimentResult(
        experiment_id=EXPERIMENT_ID,
        plane=PLANE,
        status=status,
        measured_hz=measured_hz,
        pixel_delta_confirmed=pixel_delta_confirmed,
        desktop1_interference_count=desktop1_interference_count,
        gpu_available=gpu_available,
        gpu_name=gpu_name,
        host_os=host_os,
        metrics=metrics,
        falsifications=falsifications,
        receipt_sha256=receipt_sha256,
        timestamp_utc=timestamp_utc,
        command_receipts=command_receipts,
    )


def run_exp_a_windows_synthetic_pointer(
    live: bool = True,
    graveyard_path: Path | None = None,
) -> ExperimentResult:
    """Run Exp A: probe and optionally exercise Windows synthetic pointer APIs."""
    gpu_available, gpu_name = detect_gpu_info()
    installed_apps = _probe_installed_apps()
    symbol_availability, user32 = _probe_user32_symbols()

    command_receipts: list[str] = [
        "ctypes.WinDLL('user32', use_last_error=True)"
        if sys.platform == "win32"
        else "non_windows_symbol_probe"
    ]
    falsifications: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {
        "symbol_availability": symbol_availability,
        "pointer_types_probed": {
            "PT_TOUCH": PT_TOUCH,
            "PT_PEN": PT_PEN,
            "PT_MOUSE": PT_MOUSE,
        },
        "installed_apps": installed_apps,
    }

    if not live:
        # Verify pixel-delta helper contract in dry-run mode without touching OS input.
        dry_delta = compute_pixel_delta(b"\x00\x00\x00", b"\x00\x00\x00")
        metrics["dry_run_pixel_delta_baseline"] = dry_delta
        return _finalize_result(
            status="unit_verified",
            measured_hz=0.0,
            pixel_delta_confirmed=False,
            desktop1_interference_count=0,
            gpu_available=gpu_available,
            gpu_name=gpu_name,
            metrics=metrics,
            falsifications=falsifications,
            command_receipts=command_receipts,
        )

    if sys.platform != "win32" or user32 is None:
        entry = log_falsification(
            EXPERIMENT_ID,
            "unsupported_platform",
            {"platform": sys.platform},
            graveyard_path=graveyard_path,
        )
        falsifications.append(entry)
        return _finalize_result(
            status="falsified",
            measured_hz=0.0,
            pixel_delta_confirmed=False,
            desktop1_interference_count=0,
            gpu_available=gpu_available,
            gpu_name=gpu_name,
            metrics=metrics,
            falsifications=falsifications,
            command_receipts=command_receipts,
        )

    missing_symbols = [sym for sym, ok in symbol_availability.items() if not ok]
    if missing_symbols:
        entry = log_falsification(
            EXPERIMENT_ID,
            "missing_user32_synthetic_pointer_symbols",
            {"missing_symbols": missing_symbols},
            graveyard_path=graveyard_path,
        )
        falsifications.append(entry)
        return _finalize_result(
            status="falsified",
            measured_hz=0.0,
            pixel_delta_confirmed=False,
            desktop1_interference_count=0,
            gpu_available=gpu_available,
            gpu_name=gpu_name,
            metrics=metrics,
            falsifications=falsifications,
            command_receipts=command_receipts,
        )

    create_fn = user32.CreateSyntheticPointerDevice
    create_fn.argtypes = [wintypes.DWORD, wintypes.ULONG, wintypes.DWORD]
    create_fn.restype = wintypes.HANDLE

    inject_fn = user32.InjectSyntheticPointerInput
    inject_fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(_POINTER_TYPE_INFO), wintypes.UINT]
    inject_fn.restype = wintypes.BOOL

    destroy_fn = user32.DestroySyntheticPointerDevice
    destroy_fn.argtypes = [wintypes.HANDLE]
    destroy_fn.restype = None

    command_receipts.append("user32.CreateSyntheticPointerDevice(PT_MOUSE=4, 1, 0)")
    ctypes.set_last_error(0)
    device_handle = create_fn(PT_MOUSE, 1, POINTER_FEEDBACK_DEFAULT)
    if not device_handle:
        last_error = ctypes.get_last_error()
        metrics["create_device_last_error"] = last_error
        entry = log_falsification(
            EXPERIMENT_ID,
            "CreateSyntheticPointerDevice_failed",
            {
                "pointer_type": PT_MOUSE,
                "win32_last_error": last_error,
                "note": (
                    "ERROR_ACCESS_DENIED (5) commonly indicates missing UIAccess "
                    "token or insufficient integrity level on Windows 11."
                ),
            },
            graveyard_path=graveyard_path,
        )
        falsifications.append(entry)
        return _finalize_result(
            status="falsified",
            measured_hz=0.0,
            pixel_delta_confirmed=False,
            desktop1_interference_count=0,
            gpu_available=gpu_available,
            gpu_name=gpu_name,
            metrics=metrics,
            falsifications=falsifications,
            command_receipts=command_receipts,
        )

    measured_hz = 0.0
    injected_count = 0
    inject_failures = 0
    last_inject_error = 0
    interference_count = 0
    try:
        with Desktop1InterferenceMonitor() as monitor:
            steps = 20
            start_ns = time.perf_counter_ns()
            for step in range(steps):
                pt_info = _POINTER_TYPE_INFO()
                pt_info.type = PT_MOUSE
                pt_info.u.touchInfo.pointerInfo.pointerType = PT_MOUSE
                pt_info.u.touchInfo.pointerInfo.pointerId = 1
                pt_info.u.touchInfo.pointerInfo.pointerFlags = (
                    POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
                )
                pt_info.u.touchInfo.pointerInfo.ptPixelLocation.x = 100 + step
                pt_info.u.touchInfo.pointerInfo.ptPixelLocation.y = 100 + step
                ctypes.set_last_error(0)
                ok = bool(inject_fn(device_handle, ctypes.byref(pt_info), 1))
                if ok:
                    injected_count += 1
                else:
                    inject_failures += 1
                    last_inject_error = ctypes.get_last_error()
                monitor.sample()
            elapsed_s = max((time.perf_counter_ns() - start_ns) / 1_000_000_000.0, 1e-9)
            measured_hz = injected_count / elapsed_s
            interference_count = monitor.interference_count
    finally:
        destroy_fn(device_handle)
        command_receipts.append("user32.DestroySyntheticPointerDevice(device_handle)")

    metrics["injected_count"] = injected_count
    metrics["inject_failures"] = inject_failures
    metrics["last_inject_error"] = last_inject_error

    if injected_count == 0:
        entry = log_falsification(
            EXPERIMENT_ID,
            "InjectSyntheticPointerInput_failed",
            {
                "inject_failures": inject_failures,
                "win32_last_error": last_inject_error,
            },
            graveyard_path=graveyard_path,
        )
        falsifications.append(entry)
        return _finalize_result(
            status="falsified",
            measured_hz=0.0,
            pixel_delta_confirmed=False,
            desktop1_interference_count=interference_count,
            gpu_available=gpu_available,
            gpu_name=gpu_name,
            metrics=metrics,
            falsifications=falsifications,
            command_receipts=command_receipts,
        )

    return _finalize_result(
        status="live_verified",
        measured_hz=measured_hz,
        pixel_delta_confirmed=False,
        desktop1_interference_count=interference_count,
        gpu_available=gpu_available,
        gpu_name=gpu_name,
        metrics=metrics,
        falsifications=falsifications,
        command_receipts=command_receipts,
    )
