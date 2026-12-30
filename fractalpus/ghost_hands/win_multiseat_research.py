"""Windows native multi-session & virtual-display hardware-input R&D matrix.

Empirically evaluates 4 read-only, zero-focus-steal Windows hardware-input avenues:
  1. Virtual Display Driver / IDD (Indirect Display Driver)
  2. Multi-Monitor / Isolated Desktop-2 (HDESK / Virtual Desktop) + 14.2us Human Yield
  3. Windows Sandbox / Multi-Session Input Physics (Win11 Home vs Pro/Enterprise)
  4. Multi-Seat Hypervisor / Isolated Docker+Xorg Fallback Cross-Check

All probes are strictly read-only and non-destructive: zero Desktop-1 focus steal,
zero cursor hijack, and zero OS-modifying driver installations.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import subprocess
import sys
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.hardware_experiments.common import (
    Desktop1InterferenceMonitor,
    detect_gpu_info,
    sign_receipt,
)

CANONICAL_PROVENANCES: frozenset[str] = frozenset(
    {"live_execution", "dry_run", "synthetic_test"}
)
DEFAULT_CAPABILITY_LEDGER_PATH: Path = Path(".ops") / "capability_ledger.jsonl"
DEFAULT_GRAVEYARD_PATH: Path = Path(".ops") / "graveyard.jsonl"
RECEIPT_FILENAME: str = "win_multiseat_research_receipt.json"
EXPERIMENT_ID: str = "win_multiseat_hardware_research_4878"
TARGET_HUMAN_YIELD_US: float = 14.2

_KNOWN_IDD_KEYWORDS: tuple[str, ...] = (
    "parsecvda",
    "parsec virtual display",
    "virtualdisplaydriver",
    "iddsampledriver",
    "mttvdd",
    "indirect display",
    "virtual display",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def classify_windows_edition(
    edition_id: str | None,
    product_name: str | None,
) -> dict[str, Any]:
    """Classify Windows edition into Home vs Pro/Enterprise/Education vs Unknown."""
    ed = (edition_id or "").strip()
    prod = (product_name or "").strip()
    ed_lower = ed.lower()
    prod_lower = prod.lower()

    if (
        ed_lower in {"core", "coresinglelanguage", "corecountryspecific", "coren"}
        or "home" in prod_lower
    ):
        return {
            "edition_id": ed or "unknown",
            "product_name": prod or "unknown",
            "tier": "home",
            "sandbox_supported_by_edition": False,
            "rdp_host_supported": False,
        }

    if (
        any(
            tok in ed_lower
            for tok in ("professional", "enterprise", "education", "server", "pro")
        )
        or any(
            tok in prod_lower
            for tok in ("pro", "enterprise", "education", "server")
        )
    ):
        return {
            "edition_id": ed or "unknown",
            "product_name": prod or "unknown",
            "tier": "pro_or_enterprise",
            "sandbox_supported_by_edition": True,
            "rdp_host_supported": True,
        }

    return {
        "edition_id": ed or "unknown",
        "product_name": prod or "unknown",
        "tier": "unknown",
        "sandbox_supported_by_edition": False,
        "rdp_host_supported": False,
    }


def append_capability_ledger(
    entry: dict[str, Any],
    *,
    provenance: str,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Append a verified capability record with canonical string provenance."""
    if provenance not in CANONICAL_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; must be one of "
            f"{sorted(CANONICAL_PROVENANCES)}."
        )
    target = (
        ledger_path
        if ledger_path is not None
        else DEFAULT_CAPABILITY_LEDGER_PATH
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        **entry,
        "provenance": provenance,
        "timestamp_utc": entry.get("timestamp_utc") or _utc_now_iso(),
    }
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
    return record


def append_graveyard_falsification(
    *,
    experiment_id: str,
    avenue: str,
    host_os: str,
    edition: str,
    error_code: str,
    reason: str,
    graveyard_path: Path | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a structured falsification entry to graveyard.jsonl."""
    target = (
        graveyard_path
        if graveyard_path is not None
        else DEFAULT_GRAVEYARD_PATH
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    entry: dict[str, Any] = {
        "experiment_id": experiment_id,
        "avenue": avenue,
        "host_os": host_os,
        "edition": edition,
        "error_code": error_code,
        "reason": reason,
        "timestamp_utc": _utc_now_iso(),
        "falsified": True,
        "detail": detail or {},
    }
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
    return entry


class _DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("DeviceName", wintypes.WCHAR * 32),
        ("DeviceString", wintypes.WCHAR * 128),
        ("StateFlags", wintypes.DWORD),
        ("DeviceID", wintypes.WCHAR * 128),
        ("DeviceKey", wintypes.WCHAR * 128),
    ]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


def _read_win_display_adapters() -> list[dict[str, Any]]:
    """Read-only enumeration of Windows display adapters via EnumDisplayDevicesW."""
    adapters: list[dict[str, Any]] = []
    if sys.platform != "win32":
        return adapters
    try:
        user32 = ctypes.windll.user32
        idx = 0
        while idx < 64:
            dev = _DISPLAY_DEVICEW()
            dev.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
            ok = user32.EnumDisplayDevicesW(None, idx, ctypes.byref(dev), 0)
            if not ok:
                break
            adapters.append(
                {
                    "device_name": dev.DeviceName,
                    "device_string": dev.DeviceString,
                    "state_flags": int(dev.StateFlags),
                    "active": bool(dev.StateFlags & 0x1),
                    "primary": bool(dev.StateFlags & 0x4),
                }
            )
            idx += 1
    except (OSError, AttributeError, ValueError, TypeError):
        return adapters
    return adapters


def _read_win_idd_registry_drivers() -> list[str]:
    """Read-only scan of Windows Display class registry subkeys for IDD drivers."""
    found: list[str] = []
    if sys.platform != "win32":
        return found
    try:
        import winreg

        class_key_path = (
            r"SYSTEM\CurrentControlSet\Control\Class"
            r"\{4d36e968-e325-11ce-bfc1-08002be10318}"
        )
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, class_key_path) as base_key:
            sub_idx = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(base_key, sub_idx)
                except OSError:
                    break
                sub_idx += 1
                if not sub_name.isdigit():
                    continue
                try:
                    with winreg.OpenKey(base_key, sub_name) as sub_key:
                        desc, _ = winreg.QueryValueEx(sub_key, "DriverDesc")
                        desc_str = str(desc)
                        if any(kw in desc_str.lower() for kw in _KNOWN_IDD_KEYWORDS):
                            found.append(desc_str)
                except OSError:
                    continue
    except (ImportError, OSError):
        return found
    return found


def probe_avenue_1_virtual_display(*, live: bool = True) -> dict[str, Any]:
    """Avenue 1: Virtual Display Driver / IDD (Indirect Display Driver) probe."""
    avenue = "avenue_1_virtual_display_idd"
    if not live:
        return {
            "avenue": avenue,
            "mode": "dry",
            "status": "dry_verified",
            "idd_drivers_detected": [],
            "display_adapters": [],
            "virtual_monitor_ready": False,
            "capabilities": [
                {
                    "capability": "win_multiseat.avenue_1.dry_probe",
                    "avenue": avenue,
                    "status": "verified",
                }
            ],
            "falsifications": [],
        }

    if sys.platform != "win32":
        return {
            "avenue": avenue,
            "mode": "live",
            "status": "falsified",
            "idd_drivers_detected": [],
            "display_adapters": [],
            "virtual_monitor_ready": False,
            "capabilities": [],
            "falsifications": [
                {
                    "avenue": avenue,
                    "error_code": "NON_WINDOWS_HOST",
                    "reason": f"Windows IDD probe requires win32 host (got {sys.platform}).",
                }
            ],
        }

    adapters = _read_win_display_adapters()
    idd_drivers = _read_win_idd_registry_drivers()
    for adapter in adapters:
        desc = str(adapter.get("device_string", "")).lower()
        if (
            any(kw in desc for kw in _KNOWN_IDD_KEYWORDS)
            and adapter["device_string"] not in idd_drivers
        ):
            idd_drivers.append(str(adapter["device_string"]))

    capabilities: list[dict[str, Any]] = [
        {
            "capability": "win_multiseat.avenue_1.display_adapter_enumeration",
            "avenue": avenue,
            "adapter_count": len(adapters),
            "active_adapter_count": sum(1 for a in adapters if a.get("active")),
        }
    ]
    falsifications: list[dict[str, Any]] = []
    if idd_drivers:
        capabilities.append(
            {
                "capability": "win_multiseat.avenue_1.idd_driver_present",
                "avenue": avenue,
                "idd_drivers": idd_drivers,
            }
        )
        status = "available"
    else:
        falsifications.append(
            {
                "avenue": avenue,
                "error_code": "IDD_DRIVER_NOT_INSTALLED",
                "reason": (
                    "No Indirect Display Driver (ParsecVDA / VirtualDisplayDriver / "
                    "IddSampleDriver / MttVDD) detected in Display class registry or adapters."
                ),
            }
        )
        status = "falsified"

    return {
        "avenue": avenue,
        "mode": "live",
        "status": status,
        "idd_drivers_detected": idd_drivers,
        "display_adapters": adapters,
        "virtual_monitor_ready": bool(idd_drivers),
        "capabilities": capabilities,
        "falsifications": falsifications,
    }


def _measure_win_human_yield_us() -> tuple[float, int | None]:
    """Measure read-only GetLastInputInfo + QPC latency in microseconds."""
    if sys.platform != "win32":
        return (0.0, None)
    try:
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        freq = ctypes.c_int64()
        t0 = ctypes.c_int64()
        t1 = ctypes.c_int64()
        if not kernel32.QueryPerformanceFrequency(ctypes.byref(freq)) or freq.value <= 0:
            return (0.0, None)
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        kernel32.QueryPerformanceCounter(ctypes.byref(t0))
        ok = user32.GetLastInputInfo(ctypes.byref(lii))
        kernel32.QueryPerformanceCounter(ctypes.byref(t1))
        elapsed_us = ((t1.value - t0.value) * 1_000_000.0) / float(freq.value)
        return (round(elapsed_us, 3), int(lii.dwTime) if ok else None)
    except (OSError, AttributeError, ValueError, TypeError):
        return (0.0, None)


def _read_current_desktop_name() -> str:
    """Read-only query of current thread HDESK name via GetUserObjectInformationW."""
    if sys.platform != "win32":
        return "non_windows"
    try:
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        tid = kernel32.GetCurrentThreadId()
        hdesk = user32.GetThreadDesktop(tid)
        if not hdesk:
            return "unknown"
        uoi_name = 2
        buf = ctypes.create_unicode_buffer(128)
        needed = wintypes.DWORD(0)
        ok = user32.GetUserObjectInformationW(
            hdesk,
            uoi_name,
            buf,
            ctypes.sizeof(buf),
            ctypes.byref(needed),
        )
        return buf.value if ok and buf.value else "Default"
    except (OSError, AttributeError, ValueError, TypeError):
        return "unknown"


def probe_avenue_2_isolated_desktop_human_yield(*, live: bool = True) -> dict[str, Any]:
    """Avenue 2: Multi-Monitor / Isolated Desktop-2 (HDESK) + 14.2us Human Yield."""
    avenue = "avenue_2_isolated_desktop_human_yield"
    if not live:
        return {
            "avenue": avenue,
            "mode": "dry",
            "status": "dry_verified",
            "desktop_name": "dry_default",
            "monitor_count": 1,
            "human_yield_us": 0.0,
            "target_yield_us": TARGET_HUMAN_YIELD_US,
            "within_yield_budget": True,
            "desktop1_focus_steal_count": 0,
            "capabilities": [
                {
                    "capability": "win_multiseat.avenue_2.dry_probe",
                    "avenue": avenue,
                    "status": "verified",
                }
            ],
            "falsifications": [],
        }

    if sys.platform != "win32":
        return {
            "avenue": avenue,
            "mode": "live",
            "status": "falsified",
            "desktop_name": "non_windows",
            "monitor_count": 0,
            "human_yield_us": 0.0,
            "target_yield_us": TARGET_HUMAN_YIELD_US,
            "within_yield_budget": False,
            "desktop1_focus_steal_count": 0,
            "capabilities": [],
            "falsifications": [
                {
                    "avenue": avenue,
                    "error_code": "NON_WINDOWS_HOST",
                    "reason": f"HDESK / GetLastInputInfo probe requires win32 host (got {sys.platform}).",
                }
            ],
        }

    with Desktop1InterferenceMonitor() as monitor:
        desktop_name = _read_current_desktop_name()
        try:
            sm_cmonitors = 80
            monitor_count = int(ctypes.windll.user32.GetSystemMetrics(sm_cmonitors))
        except (OSError, AttributeError, ValueError, TypeError):
            monitor_count = 1
        human_yield_us, last_input_tick = _measure_win_human_yield_us()
        monitor.sample()

    steal_count = int(monitor.interference_count)
    within_budget = human_yield_us <= TARGET_HUMAN_YIELD_US
    capabilities: list[dict[str, Any]] = []
    falsifications: list[dict[str, Any]] = []

    if steal_count == 0:
        capabilities.append(
            {
                "capability": "win_multiseat.avenue_2.human_yield_probe",
                "avenue": avenue,
                "human_yield_us": human_yield_us,
                "target_yield_us": TARGET_HUMAN_YIELD_US,
                "within_yield_budget": within_budget,
                "desktop_name": desktop_name,
                "last_input_tick": last_input_tick,
                "desktop1_focus_steal_count": steal_count,
            }
        )

    if monitor_count < 2:
        falsifications.append(
            {
                "avenue": avenue,
                "error_code": "SINGLE_PHYSICAL_MONITOR",
                "reason": (
                    f"Host reports {monitor_count} physical monitor(s); "
                    "dedicated multi-monitor isolation requires >= 2 monitors or an IDD."
                ),
            }
        )

    status = "available" if (monitor_count >= 2 and steal_count == 0) else "partial"
    return {
        "avenue": avenue,
        "mode": "live",
        "status": status,
        "desktop_name": desktop_name,
        "monitor_count": monitor_count,
        "human_yield_us": human_yield_us,
        "target_yield_us": TARGET_HUMAN_YIELD_US,
        "within_yield_budget": within_budget,
        "desktop1_focus_steal_count": steal_count,
        "capabilities": capabilities,
        "falsifications": falsifications,
    }


def _read_win_edition_and_ts_registry() -> dict[str, Any]:
    """Read-only inspection of Windows edition, Sandbox binary, and Terminal Server keys."""
    info: dict[str, Any] = {
        "product_name": None,
        "edition_id": None,
        "current_build": None,
        "windows_sandbox_exe_present": False,
        "single_session_per_user": None,
        "deny_ts_connections": None,
    }
    if sys.platform != "win32":
        return info

    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    info["windows_sandbox_exe_present"] = (
        system_root / "System32" / "WindowsSandbox.exe"
    ).exists()

    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
        ) as key:
            for reg_name, out_key in (
                ("ProductName", "product_name"),
                ("EditionID", "edition_id"),
                ("CurrentBuildNumber", "current_build"),
            ):
                try:
                    val, _ = winreg.QueryValueEx(key, reg_name)
                    info[out_key] = str(val)
                except OSError:
                    pass

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Terminal Server",
        ) as ts_key:
            for reg_name, out_key in (
                ("fSingleSessionPerUser", "single_session_per_user"),
                ("fDenyTSConnections", "deny_ts_connections"),
            ):
                try:
                    val, _ = winreg.QueryValueEx(ts_key, reg_name)
                    info[out_key] = int(val)
                except OSError:
                    pass
    except (ImportError, OSError):
        pass

    return info


def probe_avenue_3_sandbox_multisession(*, live: bool = True) -> dict[str, Any]:
    """Avenue 3: Windows Sandbox / Multi-Session Input Physics (Home vs Pro)."""
    avenue = "avenue_3_sandbox_multisession"
    if not live:
        return {
            "avenue": avenue,
            "mode": "dry",
            "status": "dry_verified",
            "edition_classification": classify_windows_edition("Core", "Windows 11 Home"),
            "windows_sandbox_exe_present": False,
            "single_session_per_user": 1,
            "deny_ts_connections": 1,
            "capabilities": [
                {
                    "capability": "win_multiseat.avenue_3.dry_probe",
                    "avenue": avenue,
                    "status": "verified",
                }
            ],
            "falsifications": [],
        }

    if sys.platform != "win32":
        return {
            "avenue": avenue,
            "mode": "live",
            "status": "falsified",
            "edition_classification": classify_windows_edition(None, None),
            "windows_sandbox_exe_present": False,
            "single_session_per_user": None,
            "deny_ts_connections": None,
            "capabilities": [],
            "falsifications": [
                {
                    "avenue": avenue,
                    "error_code": "NON_WINDOWS_HOST",
                    "reason": f"Windows Sandbox/RDP probe requires win32 host (got {sys.platform}).",
                }
            ],
        }

    reg = _read_win_edition_and_ts_registry()
    classification = classify_windows_edition(reg["edition_id"], reg["product_name"])
    capabilities: list[dict[str, Any]] = [
        {
            "capability": "win_multiseat.avenue_3.edition_probe",
            "avenue": avenue,
            "edition_id": classification["edition_id"],
            "tier": classification["tier"],
            "current_build": reg["current_build"],
        }
    ]
    falsifications: list[dict[str, Any]] = []

    if classification["tier"] == "home":
        falsifications.append(
            {
                "avenue": avenue,
                "error_code": "WIN11_HOME_NO_SANDBOX",
                "reason": (
                    f"EditionID={classification['edition_id']!r} ({classification['product_name']!r}) "
                    "does not include Windows Sandbox (requires Pro/Enterprise/Education)."
                ),
            }
        )
        falsifications.append(
            {
                "avenue": avenue,
                "error_code": "WIN11_HOME_NO_RDP_HOST",
                "reason": (
                    f"EditionID={classification['edition_id']!r} does not support "
                    "Remote Desktop Host / multi-session Terminal Services."
                ),
            }
        )
        status = "falsified"
    elif reg["windows_sandbox_exe_present"]:
        capabilities.append(
            {
                "capability": "win_multiseat.avenue_3.windows_sandbox_available",
                "avenue": avenue,
                "edition_id": classification["edition_id"],
            }
        )
        status = "available"
    else:
        falsifications.append(
            {
                "avenue": avenue,
                "error_code": "WINDOWS_SANDBOX_FEATURE_DISABLED",
                "reason": "Edition supports Windows Sandbox, but WindowsSandbox.exe is not enabled.",
            }
        )
        status = "partial"

    return {
        "avenue": avenue,
        "mode": "live",
        "status": status,
        "edition_classification": classification,
        "current_build": reg["current_build"],
        "windows_sandbox_exe_present": reg["windows_sandbox_exe_present"],
        "single_session_per_user": reg["single_session_per_user"],
        "deny_ts_connections": reg["deny_ts_connections"],
        "capabilities": capabilities,
        "falsifications": falsifications,
    }


def _run_probe_cmd(cmd: list[str], timeout_seconds: float = 3.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        first_line = out.splitlines()[0].strip() if out else ""
        return (proc.returncode == 0, first_line)
    except (OSError, subprocess.SubprocessError) as exc:
        return (False, f"{type(exc).__name__}: {exc}")


def probe_avenue_4_hypervisor_docker_fallback(*, live: bool = True) -> dict[str, Any]:
    """Avenue 4: Multi-Seat Hypervisor / Isolated Docker+Xorg Fallback Cross-Check."""
    avenue = "avenue_4_hypervisor_docker_fallback"
    if not live:
        return {
            "avenue": avenue,
            "mode": "dry",
            "status": "dry_verified",
            "docker_available": False,
            "docker_version": "",
            "wsl2_available": False,
            "gpu_available": False,
            "gpu_name": "none",
            "capabilities": [
                {
                    "capability": "win_multiseat.avenue_4.dry_probe",
                    "avenue": avenue,
                    "status": "verified",
                }
            ],
            "falsifications": [],
        }

    docker_ok, docker_ver = _run_probe_cmd(["docker", "--version"])
    if sys.platform == "win32":
        wsl_ok, wsl_info = _run_probe_cmd(["wsl", "--status"])
    else:
        wsl_ok, wsl_info = (False, "non_windows_host")
    gpu_ok, gpu_name = detect_gpu_info(timeout_seconds=3.0)

    capabilities: list[dict[str, Any]] = []
    falsifications: list[dict[str, Any]] = []

    if docker_ok:
        capabilities.append(
            {
                "capability": "win_multiseat.avenue_4.docker_substrate",
                "avenue": avenue,
                "docker_version": docker_ver,
            }
        )
    else:
        falsifications.append(
            {
                "avenue": avenue,
                "error_code": "DOCKER_UNAVAILABLE",
                "reason": f"Docker CLI unavailable: {docker_ver or 'not found'}.",
            }
        )

    if sys.platform == "win32":
        if wsl_ok:
            capabilities.append(
                {
                    "capability": "win_multiseat.avenue_4.wsl2_substrate",
                    "avenue": avenue,
                    "wsl_status": wsl_info,
                }
            )
        else:
            falsifications.append(
                {
                    "avenue": avenue,
                    "error_code": "WSL2_UNAVAILABLE",
                    "reason": f"WSL2 status probe failed: {wsl_info or 'not installed'}.",
                }
            )

    if gpu_ok:
        capabilities.append(
            {
                "capability": "win_multiseat.avenue_4.gpu_detected",
                "avenue": avenue,
                "gpu_name": gpu_name,
            }
        )

    status = "available" if (docker_ok or wsl_ok) else "falsified"
    return {
        "avenue": avenue,
        "mode": "live",
        "status": status,
        "docker_available": docker_ok,
        "docker_version": docker_ver,
        "wsl2_available": wsl_ok,
        "wsl_info": wsl_info,
        "gpu_available": gpu_ok,
        "gpu_name": gpu_name,
        "capabilities": capabilities,
        "falsifications": falsifications,
    }


def _build_recommended_strategy(
    avenues: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    av1 = avenues["avenue_1_virtual_display_idd"]
    av3 = avenues["avenue_3_sandbox_multisession"]
    av4 = avenues["avenue_4_hypervisor_docker_fallback"]
    edition_tier = av3.get("edition_classification", {}).get("tier", "unknown")

    if av4.get("docker_available"):
        home_primary = "avenue_4_docker_xorg_isolated_container"
    elif av1.get("virtual_monitor_ready"):
        home_primary = "avenue_1_virtual_display_idd"
    else:
        home_primary = "avenue_2_human_yield_preemption_until_idd_or_docker"

    return {
        "win11_home": [
            "avenue_4_docker_xorg_isolated_container",
            "avenue_1_virtual_display_idd",
            "avenue_2_human_yield_preemption",
        ],
        "win11_pro_enterprise": [
            "avenue_3_windows_sandbox_or_multisession",
            "avenue_4_docker_xorg_isolated_container",
            "avenue_1_virtual_display_idd",
        ],
        "current_host_tier": edition_tier,
        "current_host_recommended": (
            "avenue_3_windows_sandbox_or_multisession"
            if edition_tier == "pro_or_enterprise" and av3.get("status") == "available"
            else home_primary
        ),
    }


def run_win_multiseat_research(
    *,
    live: bool = True,
    output_dir: Path | None = None,
    capability_ledger_path: Path | None = None,
    graveyard_path: Path | None = None,
    provenance: str | None = None,
) -> dict[str, Any]:
    """Execute the 4-avenue Windows multi-seat R&D matrix and emit a signed receipt."""
    effective_provenance = (
        provenance
        if provenance is not None
        else ("live_execution" if live else "dry_run")
    )
    if effective_provenance not in CANONICAL_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {effective_provenance!r}; must be one of "
            f"{sorted(CANONICAL_PROVENANCES)}."
        )

    host_os = platform.platform()

    with Desktop1InterferenceMonitor() as outer_monitor:
        av1 = probe_avenue_1_virtual_display(live=live)
        av2 = probe_avenue_2_isolated_desktop_human_yield(live=live)
        av3 = probe_avenue_3_sandbox_multisession(live=live)
        av4 = probe_avenue_4_hypervisor_docker_fallback(live=live)
        outer_monitor.sample()

    avenues = {
        "avenue_1_virtual_display_idd": av1,
        "avenue_2_isolated_desktop_human_yield": av2,
        "avenue_3_sandbox_multisession": av3,
        "avenue_4_hypervisor_docker_fallback": av4,
    }
    edition_label = str(
        av3.get("edition_classification", {}).get("edition_id", "unknown")
    )

    verified_capabilities: list[dict[str, Any]] = []
    falsifications: list[dict[str, Any]] = []

    for av_data in avenues.values():
        for cap in av_data.get("capabilities", []):
            recorded_cap = append_capability_ledger(
                {
                    "experiment_id": EXPERIMENT_ID,
                    "host_os": host_os,
                    **cap,
                },
                provenance=effective_provenance,
                ledger_path=capability_ledger_path,
            )
            verified_capabilities.append(recorded_cap)
        for fals in av_data.get("falsifications", []):
            recorded_fals = append_graveyard_falsification(
                experiment_id=EXPERIMENT_ID,
                avenue=str(fals.get("avenue", av_data.get("avenue", "unknown"))),
                host_os=host_os,
                edition=edition_label,
                error_code=str(fals.get("error_code", "UNKNOWN_ERROR")),
                reason=str(fals.get("reason", "")),
                graveyard_path=graveyard_path,
            )
            falsifications.append(recorded_fals)

    desktop1_focus_steal_count = max(
        int(outer_monitor.interference_count),
        int(av2.get("desktop1_focus_steal_count", 0)),
    )

    payload: dict[str, Any] = {
        "experiment_id": EXPERIMENT_ID,
        "mode": "live" if live else "dry",
        "provenance": effective_provenance,
        "host_os": host_os,
        "platform": sys.platform,
        "timestamp_utc": _utc_now_iso(),
        "desktop1_focus_steal_count": desktop1_focus_steal_count,
        "avenues": avenues,
        "verified_capabilities": verified_capabilities,
        "falsifications": falsifications,
        "recommended_windows_strategy": _build_recommended_strategy(avenues),
    }
    payload["receipt_sha256"] = sign_receipt(payload)

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = output_dir / RECEIPT_FILENAME
        receipt_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )

    return payload
