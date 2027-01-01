"""Isolated browser farm with hardware-only actuation and live headroom probing."""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Self

from fractalpus.ghost_hands.browser_farm_canon_verifier import (
    BrowserFarmAction,
    BrowserFarmCanonReceipt,
    verify_browser_farm_canon_compliance,
)
from fractalpus.ghost_hands.readiness_probe import probe_cpu_load
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    import psutil as _psutil
except ImportError:  # pragma: no cover - optional dependency
    _psutil = None


class CanonLawViolationError(PermissionError):
    """Raised when a caller attempts a forbidden browser/DOM/shortcut bypass."""


class BrowserFarmError(RuntimeError):
    """Raised on browser farm lifecycle, isolation, or configuration errors."""


ALLOWED_HARDWARE_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_double_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_combo",
        "type_text",
        "focus_isolated_window",
    }
)

FORBIDDEN_HOLLOWING_ACTIONS: frozenset[str] = frozenset(
    {
        "runtime.evaluate",
        "page.addscripttoevaluateonnewdocument",
        "cdp_js_inject",
        "cdp_evaluate",
        "js_inject",
        "dom_mutate",
        "urllib_download",
        "curl_download",
        "requests_download",
        "http_download",
        "wm_settext",
        "postmessage_text",
        "bpy_exec",
        "cli_bypass",
    }
)

FORBIDDEN_PAYLOAD_MARKERS: tuple[str, ...] = (
    "runtime.evaluate",
    "page.addscripttoevaluateonnewdocument",
    "wm_settext",
    "cdp_js_inject",
    "cdp_evaluate",
    "js_inject",
    "dom_mutate",
    "postmessage_text",
    "bpy_exec",
    "cli_bypass",
)

FORBIDDEN_LAUNCH_FLAGS: tuple[str, ...] = (
    "--remote-debugging-port",
    "--remote-debugging-pipe",
)

_PERSONAL_PROFILE_MARKERS: tuple[str, ...] = (
    "appdata/local/google/chrome/user data",
    "appdata/local/chromium/user data",
    "appdata/local/microsoft/edge/user data",
    "appdata/local/bravesoftware/brave-browser/user data",
    ".config/google-chrome",
    ".config/chromium",
    ".config/microsoft-edge",
    ".config/bravesoftware/brave-browser",
    "library/application support/google/chrome",
    "library/application support/chromium",
    "library/application support/microsoft edge",
)

_DEFAULT_WINDOW_BOUNDS: tuple[int, int, int, int] = (0, 0, 1280, 720)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_slug(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip()).strip("_")
    return cleaned or "agent"


def _is_valid_numeric_pid(pid: Any) -> bool:
    return not isinstance(pid, bool) and isinstance(pid, int) and pid > 0


def _is_pid_alive(pid: int) -> bool:
    """Pure-stdlib exact numeric PID liveness check (no broad process scans)."""
    if not _is_valid_numeric_pid(pid):
        return False
    if sys.platform == "win32":
        process_query_limited_info = 0x1000
        still_active = 259
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(process_query_limited_info, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok) and exit_code.value == still_active
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, AttributeError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _terminate_numeric_pid(pid: int) -> bool:
    """Terminate a single exact numeric PID safely (never broad process kills)."""
    if not _is_valid_numeric_pid(pid):
        return False
    if sys.platform == "win32":
        process_terminate = 0x0001
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(process_terminate, False, pid)
            if not handle:
                return False
            try:
                return bool(kernel32.TerminateProcess(handle, 1))
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, AttributeError):
            return False
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


@dataclass
class BrowserProfileLease:
    """Isolated browser profile lease owned by a single agent."""

    lease_id: str
    agent_id: str
    user_data_dir: str
    tab_group_id: str
    seat_id: str
    window_bounds: tuple[int, int, int, int]
    created_at_utc: str
    active: bool = True
    pid: int | None = None
    chrome_binary: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "agent_id": self.agent_id,
            "user_data_dir": self.user_data_dir,
            "tab_group_id": self.tab_group_id,
            "seat_id": self.seat_id,
            "window_bounds": list(self.window_bounds),
            "created_at_utc": self.created_at_utc,
            "active": self.active,
            "pid": self.pid,
            "chrome_binary": self.chrome_binary,
        }


@dataclass(frozen=True)
class TabGroupSpec:
    """Specification for an isolated tab group within a browser lease."""

    tab_group_id: str
    title: str
    color: str = "blue"
    urls: tuple[str, ...] = ()
    isolated_window: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "tab_group_id": self.tab_group_id,
            "title": self.title,
            "color": self.color,
            "urls": list(self.urls),
            "isolated_window": self.isolated_window,
        }


@dataclass(frozen=True)
class HeadroomSnapshot:
    """Live OS memory and CPU headroom snapshot for dynamic browser sizing."""

    free_ram_mb: float
    total_ram_mb: float
    cpu_count: int
    cpu_load_pct: float
    per_browser_ram_mb: float
    recommended_concurrency: int
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "free_ram_mb": self.free_ram_mb,
            "total_ram_mb": self.total_ram_mb,
            "cpu_count": self.cpu_count,
            "cpu_load_pct": self.cpu_load_pct,
            "per_browser_ram_mb": self.per_browser_ram_mb,
            "recommended_concurrency": self.recommended_concurrency,
            "source": self.source,
        }


@dataclass(frozen=True)
class HardwareActionReceipt:
    """Audit receipt for a hardware-only input action on an isolated browser."""

    ok: bool
    lease_id: str
    action_type: str
    payload: dict[str, Any]
    driver: str
    timestamp_utc: str
    focus_steal_prevented: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "lease_id": self.lease_id,
            "action_type": self.action_type,
            "payload": dict(self.payload),
            "driver": self.driver,
            "timestamp_utc": self.timestamp_utc,
            "focus_steal_prevented": self.focus_steal_prevented,
        }


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def _probe_windows_memory() -> tuple[float, float] | None:
    if sys.platform != "win32":
        return None
    try:
        kernel32 = getattr(ctypes, "windll", None)
        if kernel32 is None:
            return None
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not kernel32.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        free_mb = status.ullAvailPhys / (1024.0 * 1024.0)
        total_mb = status.ullTotalPhys / (1024.0 * 1024.0)
        return (round(free_mb, 2), round(total_mb, 2))
    except (OSError, AttributeError, ValueError):
        return None


def _probe_proc_meminfo() -> tuple[float, float] | None:
    meminfo_path = Path("/proc/meminfo")
    if not meminfo_path.is_file():
        return None
    try:
        values_kb: dict[str, float] = {}
        for line in meminfo_path.read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                values_kb[key.strip()] = float(parts[0])
        total_kb = values_kb.get("MemTotal")
        avail_kb = values_kb.get("MemAvailable", values_kb.get("MemFree"))
        if total_kb is None or avail_kb is None:
            return None
        return (round(avail_kb / 1024.0, 2), round(total_kb / 1024.0, 2))
    except OSError:
        return None


def _validate_per_browser_ram_mb(value: Any) -> float:
    if isinstance(value, bool):
        raise BrowserFarmError("per_browser_ram_mb must be a positive finite number, not bool")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise BrowserFarmError("per_browser_ram_mb must be a positive finite number") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise BrowserFarmError("per_browser_ram_mb must be a positive finite number")
    return parsed


def _validate_window_bounds(raw_bounds: Any) -> tuple[int, int, int, int]:
    if isinstance(raw_bounds, (str, bytes, bytearray)) or not isinstance(raw_bounds, Sequence):
        raise BrowserFarmError("window_bounds must be a 4-tuple of (x, y, width, height)")
    if len(raw_bounds) != 4:
        raise BrowserFarmError("window_bounds must be a 4-tuple of (x, y, width, height)")
    validated: list[int] = []
    for item in raw_bounds:
        if isinstance(item, bool):
            raise BrowserFarmError("window_bounds elements must be finite numbers, not bool")
        try:
            num = float(item)
        except (TypeError, ValueError) as exc:
            raise BrowserFarmError("window_bounds elements must be finite numbers") from exc
        if not math.isfinite(num):
            raise BrowserFarmError("window_bounds elements must be finite numbers")
        validated.append(int(num))
    win_x, win_y, win_w, win_h = validated
    if win_w <= 0 or win_h <= 0:
        raise BrowserFarmError("window_bounds width and height must be positive")
    return (win_x, win_y, win_w, win_h)


def probe_browser_headroom(per_browser_ram_mb: float = 256.0) -> HeadroomSnapshot:
    """Probe live OS memory and CPU headroom without arbitrary concurrency caps."""
    per_ram_mb = _validate_per_browser_ram_mb(per_browser_ram_mb)

    cpu_count = max(1, int(os.cpu_count() or 1))
    free_ram_mb: float | None = None
    total_ram_mb: float | None = None
    cpu_load_pct = 0.0
    source = "stdlib_fallback"

    if _psutil is not None:
        try:
            vm = _psutil.virtual_memory()
            free_ram_mb = round(vm.available / (1024.0 * 1024.0), 2)
            total_ram_mb = round(vm.total / (1024.0 * 1024.0), 2)
            cpu_load_pct = round(float(_psutil.cpu_percent(interval=None)), 2)
            source = "psutil"
        except (OSError, RuntimeError, ValueError, AttributeError):
            free_ram_mb = None
            total_ram_mb = None

    if free_ram_mb is None or total_ram_mb is None:
        win_mem = _probe_windows_memory()
        if win_mem is not None:
            free_ram_mb, total_ram_mb = win_mem
            source = "windows_global_memory_status_ex"
            load_1m, _load_source = probe_cpu_load()
            cpu_load_pct = round((load_1m / cpu_count) * 100.0, 2)
        else:
            linux_mem = _probe_proc_meminfo()
            if linux_mem is not None:
                free_ram_mb, total_ram_mb = linux_mem
                source = "linux_proc_meminfo"
                load_1m, _load_source = probe_cpu_load()
                cpu_load_pct = round((load_1m / cpu_count) * 100.0, 2)

    if (
        free_ram_mb is None
        or total_ram_mb is None
        or not math.isfinite(free_ram_mb)
        or not math.isfinite(total_ram_mb)
    ):
        free_ram_mb = 2048.0
        total_ram_mb = 4096.0
        source = "stdlib_fallback"

    if not math.isfinite(cpu_load_pct):
        cpu_load_pct = 0.0

    usable_ram_mb = max(0.0, free_ram_mb * 0.80)
    recommended_concurrency = max(1, int(usable_ram_mb // per_ram_mb))
    return HeadroomSnapshot(
        free_ram_mb=free_ram_mb,
        total_ram_mb=total_ram_mb,
        cpu_count=cpu_count,
        cpu_load_pct=cpu_load_pct,
        per_browser_ram_mb=per_ram_mb,
        recommended_concurrency=recommended_concurrency,
        source=source,
    )


def _normalize_path_for_check(path: Path) -> str:
    return str(path.expanduser().resolve(strict=False)).replace("\\", "/").lower().rstrip("/")


def _is_personal_browser_profile_dir(path: Path) -> bool:
    normalized = _normalize_path_for_check(path)
    for marker in _PERSONAL_PROFILE_MARKERS:
        if normalized.endswith(marker) or f"/{marker}/" in normalized or f"/{marker}" == normalized:
            return True
    home = Path.home()
    explicit_personal_dirs = (
        home / "AppData" / "Local" / "Google" / "Chrome" / "User Data",
        home / "AppData" / "Local" / "Chromium" / "User Data",
        home / "AppData" / "Local" / "Microsoft" / "Edge" / "User Data",
        home / ".config" / "google-chrome",
        home / ".config" / "chromium",
        home / "Library" / "Application Support" / "Google" / "Chrome",
        home / "Library" / "Application Support" / "Chromium",
    )
    for personal_dir in explicit_personal_dirs:
        personal_norm = _normalize_path_for_check(personal_dir)
        if normalized == personal_norm or normalized.startswith(f"{personal_norm}/"):
            return True
    return False


def _find_browser_binary(binary_path: str | Path | None = None) -> str | None:
    if binary_path is not None:
        return str(binary_path)
    for candidate_name in (
        "chrome",
        "chrome.exe",
        "google-chrome",
        "chromium",
        "chromium-browser",
        "msedge",
        "msedge.exe",
    ):
        found = shutil.which(candidate_name)
        if found:
            return found
    if sys.platform == "win32":
        win_candidates = (
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Google"
            / "Chrome"
            / "Application"
            / "chrome.exe",
        )
        for candidate in win_candidates:
            if candidate.is_file():
                return str(candidate)
    return None


def _scan_payload_for_forbidden_markers(payload: Any) -> str | None:
    if isinstance(payload, str):
        low = payload.lower()
        for marker in FORBIDDEN_PAYLOAD_MARKERS:
            if marker in low:
                return marker
        return None
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            key_hit = _scan_payload_for_forbidden_markers(str(key))
            if key_hit is not None:
                return key_hit
            val_hit = _scan_payload_for_forbidden_markers(value)
            if val_hit is not None:
                return val_hit
        return None
    if isinstance(payload, (list, tuple, set, frozenset)):
        for item in payload:
            hit = _scan_payload_for_forbidden_markers(item)
            if hit is not None:
                return hit
        return None
    try:
        serialized = json.dumps(payload, default=str).lower()
    except (TypeError, ValueError):
        serialized = str(payload).lower()
    for marker in FORBIDDEN_PAYLOAD_MARKERS:
        if marker in serialized:
            return marker
    return None


class BrowserFarm:
    """Manages isolated browser profiles, windows, and hardware-only input leases."""

    def __init__(
        self,
        profiles_root: str | Path | None = None,
        *,
        repo_root: str | Path | None = None,
    ) -> None:
        resolved_repo_root = (
            Path(repo_root).expanduser().resolve(strict=False)
            if repo_root is not None
            else Path(__file__).resolve().parents[2]
        )
        target_root = (
            Path(profiles_root).expanduser().resolve(strict=False)
            if profiles_root is not None
            else (resolved_repo_root / ".ops" / "ghost_hands" / "browser_profiles")
        )
        if _is_personal_browser_profile_dir(target_root):
            raise BrowserFarmError(
                f"Refusing to use personal browser profile directory: {target_root}"
            )

        self.repo_root: Path = resolved_repo_root
        self.profiles_root: Path = target_root
        self._lock = threading.RLock()
        self.violation_audit_log: list[dict[str, Any]] = []
        self._canon_action_log: list[BrowserFarmAction] = []
        self._leases: dict[str, BrowserProfileLease] = {}
        self._processes: dict[str, subprocess.Popen[Any]] = {}
        self._tab_groups: dict[str, list[TabGroupSpec]] = {}
        self._total_provisioned: int = 0
        self._total_released: int = 0
        self._total_reaped: int = 0
        self._rate_limit_until: float = 0.0

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
        self.teardown_all(cleanup_dir=True)

    def record_rate_limit(self, retry_after_seconds: float, *, now: float | None = None) -> float:
        """Record a dynamic HTTP 429 Retry-After backoff window."""
        if isinstance(retry_after_seconds, bool):
            raise BrowserFarmError("retry_after_seconds must be a finite non-negative number")
        secs = float(retry_after_seconds)
        if not math.isfinite(secs) or secs < 0.0:
            raise BrowserFarmError("retry_after_seconds must be a finite non-negative number")
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            self._rate_limit_until = max(self._rate_limit_until, current + secs)
            return self._rate_limit_until

    def check_admission(
        self,
        *,
        per_browser_ram_mb: float = 256.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Dynamic RAM/CPU/429 admission check with zero invented seat caps."""
        current = time.monotonic() if now is None else float(now)
        headroom = probe_browser_headroom(per_browser_ram_mb=per_browser_ram_mb)
        with self._lock:
            active_count = sum(1 for lease in self._leases.values() if lease.active)
            retry_after = max(0.0, self._rate_limit_until - current)

        if retry_after > 0.0:
            return {
                "admitted": False,
                "reason": "rate_limited_retry_after",
                "retry_after_seconds": round(retry_after, 3),
                "active_count": active_count,
                "headroom": headroom.to_dict(),
            }
        if active_count >= headroom.recommended_concurrency:
            return {
                "admitted": False,
                "reason": "headroom_pressure",
                "retry_after_seconds": 0.0,
                "active_count": active_count,
                "headroom": headroom.to_dict(),
            }
        return {
            "admitted": True,
            "reason": "within_live_headroom",
            "retry_after_seconds": 0.0,
            "active_count": active_count,
            "headroom": headroom.to_dict(),
        }

    def _record_violation(
        self,
        *,
        lease_id: str,
        reason: str,
        action_type: str | None = None,
        detail: Any = None,
    ) -> None:
        with self._lock:
            self.violation_audit_log.append(
                {
                    "timestamp_utc": _utc_now_iso(),
                    "lease_id": lease_id,
                    "action_type": action_type,
                    "reason": reason,
                    "detail": detail,
                }
            )

    def _require_active_lease(self, lease_id: str) -> BrowserProfileLease:
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                raise BrowserFarmError(f"Unknown browser profile lease: {lease_id}")
            if not lease.active:
                raise BrowserFarmError(f"Browser profile lease is inactive: {lease_id}")
            return lease

    def provision_profile(
        self,
        agent_id: str,
        *,
        tab_group_id: str | None = None,
        seat_id: str | None = None,
        window_bounds: tuple[int, int, int, int] | None = None,
    ) -> BrowserProfileLease:
        """Provision a fresh isolated browser user-data directory and lease."""
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise BrowserFarmError("agent_id must be a non-empty string")

        slug = _sanitize_slug(agent_id)
        short_id = uuid.uuid4().hex[:12]
        lease_id = f"lease_{slug}_{short_id}"
        assigned_group_id = tab_group_id or f"tg_{slug}_{short_id}"
        assigned_seat_id = seat_id or f"seat_{slug}_{short_id}"
        bounds = window_bounds if window_bounds is not None else _DEFAULT_WINDOW_BOUNDS
        normalized_bounds = _validate_window_bounds(bounds)

        self.profiles_root.mkdir(parents=True, exist_ok=True)
        user_data_dir = self.profiles_root / lease_id
        user_data_dir.mkdir(parents=True, exist_ok=True)

        lease = BrowserProfileLease(
            lease_id=lease_id,
            agent_id=agent_id.strip(),
            user_data_dir=str(user_data_dir),
            tab_group_id=assigned_group_id,
            seat_id=assigned_seat_id,
            window_bounds=normalized_bounds,
            created_at_utc=_utc_now_iso(),
            active=True,
            pid=None,
            chrome_binary=None,
        )

        marker_path = user_data_dir / "ghost_hands_lease.json"
        try:
            marker_path.write_text(
                json.dumps(lease.to_dict(), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except Exception:
            shutil.rmtree(user_data_dir, ignore_errors=True)
            raise

        with self._lock:
            self._leases[lease_id] = lease
            self._tab_groups[lease_id] = []
            self._total_provisioned += 1
        return lease

    def launch_browser(
        self,
        lease_id: str,
        *,
        urls: Sequence[str] = (),
        binary_path: str | Path | None = None,
        dry_run: bool = False,
        extra_args: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Launch an isolated browser process for an active profile lease."""
        lease = self._require_active_lease(lease_id)

        cleaned_extra_args = [str(arg) for arg in extra_args]
        for arg in cleaned_extra_args:
            low_arg = arg.strip().lower()
            for forbidden_flag in FORBIDDEN_LAUNCH_FLAGS:
                if low_arg == forbidden_flag or low_arg.startswith(f"{forbidden_flag}="):
                    self._record_violation(
                        lease_id=lease_id,
                        reason="forbidden_remote_debugging_flag",
                        action_type="launch_browser",
                        detail=arg,
                    )
                    raise CanonLawViolationError(
                        f"Forbidden remote-debugging flag rejected: {arg}"
                    )
            if low_arg == "--user-data-dir" or low_arg.startswith("--user-data-dir="):
                self._record_violation(
                    lease_id=lease_id,
                    reason="forbidden_profile_override_flag",
                    action_type="launch_browser",
                    detail=arg,
                )
                raise CanonLawViolationError(
                    f"Forbidden profile override flag rejected: {arg}"
                )

        resolved_binary = _find_browser_binary(binary_path)
        if resolved_binary is None:
            if dry_run:
                resolved_binary = "chrome"
            else:
                raise BrowserFarmError(
                    "No Chrome/Chromium binary found; pass binary_path explicitly."
                )

        win_x, win_y, win_w, win_h = lease.window_bounds
        url_list = [str(u) for u in urls]
        cmd = [
            resolved_binary,
            f"--user-data-dir={lease.user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--new-window",
            f"--window-position={win_x},{win_y}",
            f"--window-size={win_w},{win_h}",
            *cleaned_extra_args,
            *url_list,
        ]

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "lease_id": lease_id,
                "chrome_binary": resolved_binary,
                "user_data_dir": lease.user_data_dir,
                "window_bounds": list(lease.window_bounds),
                "urls": url_list,
                "command": cmd,
                "pid": None,
            }

        try:
            proc = subprocess.Popen(cmd, **windows_silent_subprocess_kwargs())
        except OSError as exc:
            raise BrowserFarmError(f"Failed to launch browser binary '{resolved_binary}': {exc}") from exc

        with self._lock:
            lease.pid = int(proc.pid)
            lease.chrome_binary = resolved_binary
            self._processes[lease_id] = proc
        return {
            "ok": True,
            "dry_run": False,
            "lease_id": lease_id,
            "chrome_binary": resolved_binary,
            "user_data_dir": lease.user_data_dir,
            "window_bounds": list(lease.window_bounds),
            "urls": url_list,
            "command": cmd,
            "pid": lease.pid,
        }

    def open_tab_group(
        self,
        lease_id: str,
        spec: TabGroupSpec,
        *,
        hardware_driver: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Register an isolated tab group and optionally drive navigation via hardware input."""
        with self._lock:
            self._require_active_lease(lease_id)
            self._tab_groups.setdefault(lease_id, []).append(spec)

        receipts: list[dict[str, Any]] = []
        if hardware_driver is not None:
            focus_receipt = self.send_hardware_action(
                lease_id,
                "focus_isolated_window",
                {"tab_group_id": spec.tab_group_id, "title": spec.title},
                hardware_driver=hardware_driver,
            )
            receipts.append(focus_receipt.to_dict())
            for url in spec.urls:
                new_tab_receipt = self.send_hardware_action(
                    lease_id,
                    "key_combo",
                    {"keys": ["ctrl", "t"], "tab_group_id": spec.tab_group_id},
                    hardware_driver=hardware_driver,
                )
                receipts.append(new_tab_receipt.to_dict())
                type_receipt = self.send_hardware_action(
                    lease_id,
                    "type_text",
                    {"text": str(url), "tab_group_id": spec.tab_group_id},
                    hardware_driver=hardware_driver,
                )
                receipts.append(type_receipt.to_dict())
                enter_receipt = self.send_hardware_action(
                    lease_id,
                    "key_press",
                    {"key": "Return", "tab_group_id": spec.tab_group_id},
                    hardware_driver=hardware_driver,
                )
                receipts.append(enter_receipt.to_dict())

        return {
            "ok": True,
            "lease_id": lease_id,
            "tab_group": spec.to_dict(),
            "receipts": receipts,
        }

    def send_hardware_action(
        self,
        lease_id: str,
        action_type: str,
        payload: dict[str, Any] | None = None,
        *,
        hardware_driver: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> HardwareActionReceipt:
        """Dispatch a strictly hardware-only action to an isolated browser lease."""
        self._require_active_lease(lease_id)
        normalized_action = str(action_type).strip()
        low_action = normalized_action.lower()
        clean_payload: dict[str, Any] = dict(payload) if payload is not None else {}

        if low_action in FORBIDDEN_HOLLOWING_ACTIONS:
            self._record_violation(
                lease_id=lease_id,
                reason="forbidden_hollowing_action",
                action_type=normalized_action,
                detail=clean_payload,
            )
            raise CanonLawViolationError(
                f"Forbidden hollowing action rejected: {normalized_action}"
            )

        if normalized_action not in ALLOWED_HARDWARE_ACTIONS:
            self._record_violation(
                lease_id=lease_id,
                reason="unknown_hardware_action",
                action_type=normalized_action,
                detail=clean_payload,
            )
            raise CanonLawViolationError(
                f"Unknown or disallowed action_type rejected: {normalized_action}"
            )

        forbidden_marker = _scan_payload_for_forbidden_markers(clean_payload)
        if forbidden_marker is not None:
            self._record_violation(
                lease_id=lease_id,
                reason="forbidden_payload_marker",
                action_type=normalized_action,
                detail=forbidden_marker,
            )
            raise CanonLawViolationError(
                f"Forbidden bypass marker '{forbidden_marker}' detected in payload"
            )

        with self._lock:
            action_index = len(self._canon_action_log)
        timestamp_utc = _utc_now_iso()
        candidate_action = BrowserFarmAction(
            action_index=action_index,
            action_kind=normalized_action,
            transport="os_hardware",
            target=lease_id,
            payload=clean_payload,
            metadata={"lease_id": lease_id},
            timestamp_utc=timestamp_utc,
            read_only=False,
        )
        canon_receipt = verify_browser_farm_canon_compliance(
            (candidate_action,),
            require_contiguous_indices=False,
        )
        if not canon_receipt.compliant:
            first = canon_receipt.violations[0]
            self._record_violation(
                lease_id=lease_id,
                reason=first.code,
                action_type=normalized_action,
                detail=first.message,
            )
            raise CanonLawViolationError(
                f"Canon Law 1 verifier rejected action ({first.code}): {first.message}"
            )

        driver_name = "dry_run_hardware_driver"
        ok = True
        focus_steal_prevented = True
        if hardware_driver is not None:
            driver_result = hardware_driver(lease_id, normalized_action, clean_payload)
            driver_name = str(driver_result.get("driver", "custom_hardware_driver"))
            ok = bool(driver_result.get("ok", True))
            focus_steal_prevented = bool(driver_result.get("focus_steal_prevented", True))

        with self._lock:
            self._canon_action_log.append(
                BrowserFarmAction(
                    action_index=len(self._canon_action_log),
                    action_kind=normalized_action,
                    transport="os_hardware",
                    target=lease_id,
                    payload=clean_payload,
                    metadata={"lease_id": lease_id, "driver": driver_name},
                    timestamp_utc=timestamp_utc,
                    read_only=False,
                )
            )

        return HardwareActionReceipt(
            ok=ok,
            lease_id=lease_id,
            action_type=normalized_action,
            payload=clean_payload,
            driver=driver_name,
            timestamp_utc=timestamp_utc,
            focus_steal_prevented=focus_steal_prevented,
        )

    def read_only_perception(
        self,
        lease_id: str,
        *,
        reader: Callable[[BrowserProfileLease], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Strictly read-only perception hook for an active browser lease."""
        lease = self._require_active_lease(lease_id)
        observation = dict(reader(lease)) if reader is not None else lease.to_dict()
        with self._lock:
            self._canon_action_log.append(
                BrowserFarmAction(
                    action_index=len(self._canon_action_log),
                    action_kind="read_only_perception",
                    transport="read_only_perception",
                    target=lease_id,
                    payload={},
                    metadata={"lease_id": lease_id},
                    timestamp_utc=_utc_now_iso(),
                    read_only=True,
                )
            )
        return {
            "ok": True,
            "lease_id": lease_id,
            "read_only": True,
            "observation": observation,
        }

    def verify_canon_compliance(
        self,
        *,
        require_non_empty: bool = False,
        expected_sha384: str | None = None,
    ) -> BrowserFarmCanonReceipt:
        """Verify this farm's recorded action trace against Canon Law 1 fail-closed."""
        with self._lock:
            snapshot = tuple(self._canon_action_log)
        return verify_browser_farm_canon_compliance(
            snapshot,
            require_non_empty=require_non_empty,
            expected_sha384=expected_sha384,
        )

    def release_profile(
        self,
        lease_id: str,
        *,
        cleanup_dir: bool = True,
    ) -> dict[str, Any]:
        """Terminate owned browser process and clean up isolated profile directory."""
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                raise BrowserFarmError(f"Unknown browser profile lease: {lease_id}")
            proc = self._processes.pop(lease_id, None)
            tracked_pid = lease.pid
            was_active = lease.active

        terminated_pid: int | None = None
        cleaned_dir = False
        try:
            if proc is not None:
                terminated_pid = int(proc.pid)
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=3.0)
                    except (OSError, subprocess.SubprocessError):
                        try:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        except (OSError, subprocess.SubprocessError):
                            pass
            elif _is_valid_numeric_pid(tracked_pid):
                terminated_pid = int(tracked_pid)
                if _is_pid_alive(terminated_pid):
                    _terminate_numeric_pid(terminated_pid)

            if cleanup_dir:
                profile_path = Path(lease.user_data_dir)
                if profile_path.exists():
                    shutil.rmtree(profile_path, ignore_errors=True)
                    cleaned_dir = not profile_path.exists()
        finally:
            with self._lock:
                lease.active = False
                lease.pid = None
                self._tab_groups.pop(lease_id, None)
                if was_active:
                    self._total_released += 1

        return {
            "ok": True,
            "lease_id": lease_id,
            "released": True,
            "terminated_pid": terminated_pid,
            "cleanup_dir": cleanup_dir,
            "cleaned_dir": cleaned_dir,
        }

    def reap_orphans(
        self,
        *,
        cleanup_dirs: bool = True,
        pid_alive_fn: Callable[[int], bool] | None = None,
        include_disk_orphans: bool = True,
    ) -> dict[str, Any]:
        """Reap dead-PID tracked leases and orphaned profile directories on disk."""
        alive_check = pid_alive_fn if pid_alive_fn is not None else _is_pid_alive
        reaped_lease_ids: list[str] = []
        reaped_disk_dirs: list[str] = []
        skipped_live_disk_dirs: list[str] = []

        with self._lock:
            active_items = [
                (lease_id, lease, self._processes.get(lease_id))
                for lease_id, lease in self._leases.items()
                if lease.active
            ]
            active_dir_names = {
                Path(lease.user_data_dir).name
                for lease in self._leases.values()
                if lease.active
            }

        for lease_id, lease, proc in active_items:
            is_dead = False
            if proc is not None:
                if proc.poll() is not None:
                    is_dead = True
            elif _is_valid_numeric_pid(lease.pid) and not alive_check(int(lease.pid)):
                is_dead = True
            if is_dead:
                self.release_profile(lease_id, cleanup_dir=cleanup_dirs)
                reaped_lease_ids.append(lease_id)

        if include_disk_orphans and self.profiles_root.is_dir():
            for child in list(self.profiles_root.iterdir()):
                if not child.is_dir() or not child.name.startswith("lease_"):
                    continue
                if child.name in active_dir_names:
                    continue
                marker = child / "ghost_hands_lease.json"
                orphan_pid: int | None = None
                if marker.is_file():
                    try:
                        data = json.loads(marker.read_text(encoding="utf-8"))
                        raw_pid = data.get("pid") if isinstance(data, dict) else None
                        if _is_valid_numeric_pid(raw_pid):
                            orphan_pid = int(raw_pid)
                    except (OSError, ValueError):
                        orphan_pid = None
                if orphan_pid is not None and alive_check(orphan_pid):
                    skipped_live_disk_dirs.append(child.name)
                    continue
                if cleanup_dirs:
                    shutil.rmtree(child, ignore_errors=True)
                    if not child.exists():
                        reaped_disk_dirs.append(child.name)
                else:
                    reaped_disk_dirs.append(child.name)

        total_reaped = len(reaped_lease_ids) + len(reaped_disk_dirs)
        with self._lock:
            self._total_reaped += total_reaped
        return {
            "ok": True,
            "reaped_lease_ids": reaped_lease_ids,
            "reaped_disk_dirs": reaped_disk_dirs,
            "skipped_live_disk_dirs": skipped_live_disk_dirs,
            "reaped_count": total_reaped,
        }

    def teardown_all(self, *, cleanup_dir: bool = True) -> dict[str, Any]:
        """Leak-free teardown of all active browser leases and owned processes."""
        with self._lock:
            active_ids = [
                lease_id for lease_id, lease in self._leases.items() if lease.active
            ]
        released_ids: list[str] = []
        errors: list[str] = []
        for lease_id in active_ids:
            try:
                self.release_profile(lease_id, cleanup_dir=cleanup_dir)
                released_ids.append(lease_id)
            except BrowserFarmError as exc:
                errors.append(f"{lease_id}: {exc}")
        return {
            "ok": len(errors) == 0,
            "released_count": len(released_ids),
            "released_lease_ids": released_ids,
            "errors": errors,
        }

    def status(self) -> dict[str, Any]:
        """Return active leases, lifecycle totals, live headroom, and violation count."""
        with self._lock:
            active_leases = [lease.to_dict() for lease in self._leases.values() if lease.active]
            total_provisioned = self._total_provisioned
            total_released = self._total_released
            total_reaped = self._total_reaped
            violation_count = len(self.violation_audit_log)
        return {
            "ok": True,
            "profiles_root": str(self.profiles_root),
            "active_leases": active_leases,
            "active_count": len(active_leases),
            "total_provisioned": total_provisioned,
            "total_released": total_released,
            "total_reaped": total_reaped,
            "headroom": probe_browser_headroom().to_dict(),
            "violation_count": violation_count,
        }

    def run_private_cc0_workflow(
        self,
        asset: Any,
        *,
        hardware_driver: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
        dry_run: bool = True,
        binary_path: str | Path | None = None,
        staging_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Delegate a private Chrome CC0 asset workflow through this farm's invariants."""
        from fractalpus.ghost_hands.private_chrome_cc0_workflow import (
            run_private_cc0_workflow as _run_cc0_workflow,
        )

        result = _run_cc0_workflow(
            asset,
            farm=self,
            hardware_driver=hardware_driver,
            dry_run=dry_run,
            binary_path=binary_path,
            staging_dir=staging_dir,
        )
        return result.to_dict()


def dispatch_browser_farm(
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    farm: BrowserFarm | None = None,
) -> dict[str, Any]:
    """Dispatch a browser farm command by action name."""
    active_farm = farm if farm is not None else BrowserFarm()
    data = dict(payload) if payload is not None else {}
    cmd = str(action).strip().lower()

    if cmd == "status":
        return active_farm.status()

    if cmd == "headroom":
        per_browser_ram_mb = _validate_per_browser_ram_mb(data.get("per_browser_ram_mb", 256.0))
        return {
            "ok": True,
            "headroom": probe_browser_headroom(per_browser_ram_mb=per_browser_ram_mb).to_dict(),
        }

    if cmd == "provision":
        agent_id = str(data.get("agent_id", "")).strip()
        raw_bounds = data.get("window_bounds")
        bounds: tuple[int, int, int, int] | None = (
            _validate_window_bounds(raw_bounds) if raw_bounds is not None else None
        )
        lease = active_farm.provision_profile(
            agent_id,
            tab_group_id=data.get("tab_group_id"),
            seat_id=data.get("seat_id"),
            window_bounds=bounds,
        )
        return {"ok": True, "lease": lease.to_dict()}

    if cmd == "launch":
        lease_id = str(data.get("lease_id", "")).strip()
        return active_farm.launch_browser(
            lease_id,
            urls=data.get("urls", ()),
            binary_path=data.get("binary_path"),
            dry_run=bool(data.get("dry_run", False)),
            extra_args=data.get("extra_args", ()),
        )

    if cmd == "open_tab_group":
        lease_id = str(data.get("lease_id", "")).strip()
        spec = TabGroupSpec(
            tab_group_id=str(data.get("tab_group_id", f"tg_{uuid.uuid4().hex[:8]}")),
            title=str(data.get("title", "Isolated Group")),
            color=str(data.get("color", "blue")),
            urls=tuple(str(u) for u in data.get("urls", ())),
            isolated_window=bool(data.get("isolated_window", True)),
        )
        return active_farm.open_tab_group(
            lease_id,
            spec,
            hardware_driver=data.get("hardware_driver"),
        )

    if cmd == "hardware_action":
        lease_id = str(data.get("lease_id", "")).strip()
        action_type = str(data.get("action_type", "")).strip()
        receipt = active_farm.send_hardware_action(
            lease_id,
            action_type,
            data.get("payload"),
            hardware_driver=data.get("hardware_driver"),
        )
        return receipt.to_dict()

    if cmd == "release":
        lease_id = str(data.get("lease_id", "")).strip()
        return active_farm.release_profile(
            lease_id,
            cleanup_dir=bool(data.get("cleanup_dir", True)),
        )

    if cmd == "verify_canon":
        receipt = active_farm.verify_canon_compliance(
            require_non_empty=bool(data.get("require_non_empty", False)),
            expected_sha384=data.get("expected_sha384"),
        )
        return receipt.to_dict()

    raise BrowserFarmError(f"Unsupported browser farm dispatch action: {action}")


__all__ = [
    "ALLOWED_HARDWARE_ACTIONS",
    "FORBIDDEN_HOLLOWING_ACTIONS",
    "FORBIDDEN_LAUNCH_FLAGS",
    "FORBIDDEN_PAYLOAD_MARKERS",
    "BrowserFarm",
    "BrowserFarmError",
    "BrowserProfileLease",
    "CanonLawViolationError",
    "HardwareActionReceipt",
    "HeadroomSnapshot",
    "TabGroupSpec",
    "dispatch_browser_farm",
    "probe_browser_headroom",
]
