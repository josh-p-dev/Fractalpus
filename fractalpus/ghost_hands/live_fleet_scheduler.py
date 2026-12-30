"""Dynamic, cap-free live fleet scheduler for Ghost Hands seats.

Provides resource-headroom admission, disjoint lease enforcement (including
Desktop-1 / focus-contention rejection), Canon Law 1 hardware-input validation,
and atomic JSON state persistence.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SEAT_KINDS: tuple[str, ...] = ("docker_gui", "win_hdesk", "chrome_profile")
VERIFICATION_UNIT = "unit_verified"
VERIFICATION_LIVE = "live_verified"

ALLOWED_MUTATION_MODE = "os_hardware_input"

_BANNED_DESKTOP_TOKENS: frozenset[str] = frozenset(
    {
        "default",
        r"winsta0\default",
        "winsta0/default",
        "desktop-1",
        "desktop_1",
    }
)

_BANNED_HOLLOWING_TOKENS: tuple[str, ...] = (
    "bpy",
    "--background",
    "fluidsynth",
    "reaper -renderproject",
    "-renderproject",
    "urllib",
    "curl",
    "runtime.evaluate",
    "wm_settext",
    "osc://",
    "osc_bypass",
    "xmlrpc",
    "jsonrpc",
    "rpc_bypass",
    "private_osc",
    "private_rpc",
)

_BANNED_WORD_RE_MAP: dict[str, re.Pattern[str]] = {
    tok: re.compile(rf"(?<![a-z0-9_]){re.escape(tok)}(?![a-z0-9_])", re.IGNORECASE)
    for tok in ("bpy", "curl", "urllib", "fluidsynth", "xmlrpc", "jsonrpc")
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_desktop_token(value: str) -> str:
    return value.strip().lower()


def _normalize_path_key(value: str) -> str:
    return os.path.normcase(os.path.normpath(value.strip()))


@dataclass(frozen=True)
class SeatFootprint:
    """Estimated resource footprint for a single live seat."""

    ram_mb: float
    cpu_cores: float
    gpu_vram_mb: float = 0.0

    def to_dict(self) -> dict[str, float]:
        return {
            "ram_mb": float(self.ram_mb),
            "cpu_cores": float(self.cpu_cores),
            "gpu_vram_mb": float(self.gpu_vram_mb),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SeatFootprint:
        return cls(
            ram_mb=float(data.get("ram_mb", 0.0)),
            cpu_cores=float(data.get("cpu_cores", 0.0)),
            gpu_vram_mb=float(data.get("gpu_vram_mb", 0.0)),
        )


DEFAULT_SEAT_FOOTPRINTS: dict[str, SeatFootprint] = {
    "docker_gui": SeatFootprint(ram_mb=256.0, cpu_cores=0.25, gpu_vram_mb=64.0),
    "win_hdesk": SeatFootprint(ram_mb=128.0, cpu_cores=0.1, gpu_vram_mb=32.0),
    "chrome_profile": SeatFootprint(ram_mb=192.0, cpu_cores=0.15, gpu_vram_mb=32.0),
}


class LeaseCollisionError(ValueError):
    """Raised when a requested seat collides with an active resource lease."""

    def __init__(
        self,
        resource_type: str,
        resource_value: str,
        existing_seat_id: str,
        requested_seat_id: str,
        message: str | None = None,
    ) -> None:
        self.resource_type = resource_type
        self.resource_value = resource_value
        self.existing_seat_id = existing_seat_id
        self.requested_seat_id = requested_seat_id
        detail = message or (
            f"Lease collision on {resource_type}={resource_value!r}: "
            f"already held by seat {existing_seat_id!r}, requested by {requested_seat_id!r}"
        )
        super().__init__(detail)


class FocusContentionError(LeaseCollisionError):
    """Raised when a win_hdesk seat attempts to target Desktop-1 / Default."""

    def __init__(
        self,
        resource_type: str,
        resource_value: str,
        requested_seat_id: str,
        existing_seat_id: str = "user_desktop_1",
    ) -> None:
        message = (
            f"Focus contention rejected: {resource_type}={resource_value!r} targets "
            f"protected Desktop-1 / Default for seat {requested_seat_id!r}"
        )
        super().__init__(
            resource_type=resource_type,
            resource_value=resource_value,
            existing_seat_id=existing_seat_id,
            requested_seat_id=requested_seat_id,
            message=message,
        )


class CanonLawViolationError(ValueError):
    """Raised when a seat request violates Canon Law 1 (hardware input only)."""

    def __init__(self, seat_id: str, violation_token: str, reason: str) -> None:
        self.seat_id = seat_id
        self.violation_token = violation_token
        self.reason = reason
        super().__init__(
            f"Canon Law 1 violation for seat {seat_id!r} (token={violation_token!r}): {reason}"
        )


class HeadroomExhaustedError(RuntimeError):
    """Raised when live host headroom or backoff prevents admitting a seat."""

    def __init__(self, requested_seats: int, available_capacity: int, reason: str) -> None:
        self.requested_seats = requested_seats
        self.available_capacity = available_capacity
        self.reason = reason
        super().__init__(
            f"Headroom exhausted: requested={requested_seats}, "
            f"available={available_capacity}: {reason}"
        )


@dataclass(frozen=True)
class HostHeadroom:
    """Snapshot of available host compute/memory headroom."""

    available_ram_mb: float
    available_cpu_cores: float
    available_gpu_vram_mb: float = 0.0
    total_ram_mb: float = 0.0
    total_cpu_cores: float = 0.0
    sampled_live: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "available_ram_mb": float(self.available_ram_mb),
            "available_cpu_cores": float(self.available_cpu_cores),
            "available_gpu_vram_mb": float(self.available_gpu_vram_mb),
            "total_ram_mb": float(self.total_ram_mb),
            "total_cpu_cores": float(self.total_cpu_cores),
            "sampled_live": bool(self.sampled_live),
        }


def _probe_windows_memory_mb() -> tuple[float, float] | None:
    """Read available and total physical RAM on Windows via GlobalMemoryStatusEx."""
    if sys.platform != "win32":
        return None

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
            ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    kernel32 = getattr(ctypes, "windll", None)
    if kernel32 is None or not hasattr(kernel32, "kernel32"):
        return None
    if not kernel32.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    avail_mb = status.ullAvailPhys / (1024.0 * 1024.0)
    total_mb = status.ullTotalPhys / (1024.0 * 1024.0)
    return avail_mb, total_mb


def _probe_posix_memory_mb() -> tuple[float, float] | None:
    """Read available and total physical RAM on POSIX via /proc/meminfo."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return None
    try:
        content = meminfo.read_text(encoding="utf-8")
    except OSError:
        return None

    total_kb: float | None = None
    avail_kb: float | None = None
    for line in content.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2:
                total_kb = float(parts[1])
        elif line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                avail_kb = float(parts[1])
    if total_kb is None or avail_kb is None:
        return None
    return avail_kb / 1024.0, total_kb / 1024.0


def probe_host_headroom() -> HostHeadroom:
    """Probe live host RAM/CPU headroom without inventing static caps."""
    cpu_count = float(os.cpu_count() or 1)

    try:
        import psutil  # type: ignore[import-untyped]

        vm = psutil.virtual_memory()
        cpu_pct = max(0.0, min(100.0, float(psutil.cpu_percent(interval=None))))
        avail_cores = (
            max(0.25, round(cpu_count * max(0.10, 1.0 - cpu_pct / 100.0), 3))
            if cpu_count >= 1.0
            else max(0.0, cpu_count * (1.0 - cpu_pct / 100.0))
        )
        return HostHeadroom(
            available_ram_mb=float(vm.available) / (1024.0 * 1024.0),
            available_cpu_cores=avail_cores,
            available_gpu_vram_mb=0.0,
            total_ram_mb=float(vm.total) / (1024.0 * 1024.0),
            total_cpu_cores=cpu_count,
            sampled_live=True,
        )
    except (ImportError, OSError, AttributeError, ValueError):
        avail_cores = cpu_count

    mem = _probe_windows_memory_mb() if sys.platform == "win32" else _probe_posix_memory_mb()
    if mem is not None:
        avail_mb, total_mb = mem
        return HostHeadroom(
            available_ram_mb=avail_mb,
            available_cpu_cores=cpu_count,
            available_gpu_vram_mb=0.0,
            total_ram_mb=total_mb,
            total_cpu_cores=cpu_count,
            sampled_live=True,
        )

    return HostHeadroom(
        available_ram_mb=0.0,
        available_cpu_cores=cpu_count,
        available_gpu_vram_mb=0.0,
        total_ram_mb=0.0,
        total_cpu_cores=cpu_count,
        sampled_live=False,
    )


@dataclass(frozen=True)
class MutationContract:
    """Declares how a seat performs UI mutations for Canon Law 1 checking."""

    mutation_mode: str = ALLOWED_MUTATION_MODE
    command_argv: tuple[str, ...] = ()
    driver_flags: tuple[str, ...] = ()


def _find_banned_token(text: str) -> str | None:
    lowered = text.lower()
    for token in _BANNED_HOLLOWING_TOKENS:
        word_re = _BANNED_WORD_RE_MAP.get(token)
        if word_re is not None:
            if word_re.search(lowered):
                return token
        elif token in lowered:
            return token
    return None


def validate_canon_law_1(seat_id: str, contract: MutationContract) -> None:
    """Reject non-hardware mutation modes or banned hollowing shortcuts."""
    mode = contract.mutation_mode.strip()
    if mode.lower() != ALLOWED_MUTATION_MODE:
        raise CanonLawViolationError(
            seat_id=seat_id,
            violation_token=mode or "<empty>",
            reason=(
                f"mutation_mode must be {ALLOWED_MUTATION_MODE!r}, got {mode!r}"
            ),
        )

    joined_argv = " ".join(contract.command_argv)
    fields_to_scan = [
        ("mutation_mode", contract.mutation_mode),
        ("command_argv", joined_argv),
        *(("command_argv", arg) for arg in contract.command_argv),
        *(("driver_flags", flag) for flag in contract.driver_flags),
    ]
    for field_name, raw_value in fields_to_scan:
        hit = _find_banned_token(raw_value)
        if hit is not None:
            raise CanonLawViolationError(
                seat_id=seat_id,
                violation_token=hit,
                reason=f"banned hollowing/bypass token {hit!r} detected in {field_name}",
            )


@dataclass(frozen=True)
class SeatRequest:
    """Request to admit a new isolated live seat."""

    seat_id: str
    seat_kind: str
    session_id: str
    desktop_handle: str | None = None
    hdesk_name: str | None = None
    container_id: str | None = None
    profile_dir: str | None = None
    hwnd_leases: tuple[int, ...] = ()
    mutation_contract: MutationContract = field(default_factory=MutationContract)
    footprint: SeatFootprint | None = None


@dataclass
class SeatLease:
    """Active lease held by an admitted seat."""

    seat_id: str
    seat_kind: str
    session_id: str
    desktop_handle: str | None
    hdesk_name: str | None
    container_id: str | None
    profile_dir: str | None
    hwnd_leases: tuple[int, ...]
    created_at: str
    heartbeat_at: str
    status: str
    mutation_mode: str
    footprint: SeatFootprint

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "seat_kind": self.seat_kind,
            "session_id": self.session_id,
            "desktop_handle": self.desktop_handle,
            "hdesk_name": self.hdesk_name,
            "container_id": self.container_id,
            "profile_dir": self.profile_dir,
            "hwnd_leases": list(self.hwnd_leases),
            "created_at": self.created_at,
            "heartbeat_at": self.heartbeat_at,
            "status": self.status,
            "mutation_mode": self.mutation_mode,
            "footprint": self.footprint.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SeatLease:
        seat_kind = str(data["seat_kind"])
        raw_fp = data.get("footprint")
        footprint = (
            SeatFootprint.from_dict(raw_fp)
            if isinstance(raw_fp, dict)
            else DEFAULT_SEAT_FOOTPRINTS.get(
                seat_kind, SeatFootprint(ram_mb=192.0, cpu_cores=0.15, gpu_vram_mb=32.0)
            )
        )
        return cls(
            seat_id=str(data["seat_id"]),
            seat_kind=seat_kind,
            session_id=str(data["session_id"]),
            desktop_handle=data.get("desktop_handle"),
            hdesk_name=data.get("hdesk_name"),
            container_id=data.get("container_id"),
            profile_dir=data.get("profile_dir"),
            hwnd_leases=tuple(int(h) for h in data.get("hwnd_leases", ())),
            created_at=str(data["created_at"]),
            heartbeat_at=str(data["heartbeat_at"]),
            status=str(data.get("status", "active")),
            mutation_mode=str(data.get("mutation_mode", ALLOWED_MUTATION_MODE)),
            footprint=footprint,
        )


class LiveFleetScheduler:
    """Schedules live Ghost Hands seats strictly from host headroom & disjoint leases."""

    def __init__(
        self,
        state_file: str | Path | None = None,
        headroom_provider: Callable[[], HostHeadroom] | None = None,
        live_backend_probed: bool = False,
    ) -> None:
        self.state_file = Path(state_file) if state_file is not None else None
        self._headroom_provider = headroom_provider or probe_host_headroom
        self._live_backend_probed = bool(live_backend_probed)
        self._last_headroom: HostHeadroom | None = None

        self._leases: dict[str, SeatLease] = {}
        self._desktop_handles: dict[str, str] = {}
        self._hdesk_names: dict[str, str] = {}
        self._container_ids: dict[str, str] = {}
        self._profile_dirs: dict[str, str] = {}
        self._hwnd_owners: dict[int, str] = {}

        if self.state_file is not None and self.state_file.exists():
            self.reload()

    def _resolve_headroom(self, headroom: HostHeadroom | None) -> HostHeadroom:
        snap = headroom if headroom is not None else self._headroom_provider()
        self._last_headroom = snap
        return snap

    @property
    def verification_tier(self) -> str:
        if not self._live_backend_probed:
            return VERIFICATION_UNIT
        snap = self._last_headroom
        if snap is None:
            snap = self._resolve_headroom(None)
        if snap.sampled_live:
            return VERIFICATION_LIVE
        return VERIFICATION_UNIT

    def _validate_seat_kind(self, seat_kind: str) -> None:
        if seat_kind not in SEAT_KINDS:
            raise ValueError(
                f"Unknown seat_kind {seat_kind!r}; expected one of {SEAT_KINDS}"
            )

    def _resolve_footprint(
        self, seat_kind: str, footprint: SeatFootprint | None
    ) -> SeatFootprint:
        self._validate_seat_kind(seat_kind)
        return footprint if footprint is not None else DEFAULT_SEAT_FOOTPRINTS[seat_kind]

    def _clear_indices(self) -> None:
        self._desktop_handles.clear()
        self._hdesk_names.clear()
        self._container_ids.clear()
        self._profile_dirs.clear()
        self._hwnd_owners.clear()

    def _index_lease(self, lease: SeatLease) -> None:
        if lease.desktop_handle is not None and lease.desktop_handle.strip():
            self._desktop_handles[_normalize_desktop_token(lease.desktop_handle)] = lease.seat_id
        if lease.hdesk_name is not None and lease.hdesk_name.strip():
            self._hdesk_names[_normalize_desktop_token(lease.hdesk_name)] = lease.seat_id
        if lease.container_id is not None and lease.container_id.strip():
            self._container_ids[lease.container_id.strip()] = lease.seat_id
        if lease.profile_dir is not None and lease.profile_dir.strip():
            self._profile_dirs[_normalize_path_key(lease.profile_dir)] = lease.seat_id
        for hwnd in lease.hwnd_leases:
            self._hwnd_owners[int(hwnd)] = lease.seat_id

    def _unindex_lease(self, lease: SeatLease) -> None:
        if lease.desktop_handle is not None and lease.desktop_handle.strip():
            key = _normalize_desktop_token(lease.desktop_handle)
            if self._desktop_handles.get(key) == lease.seat_id:
                del self._desktop_handles[key]
        if lease.hdesk_name is not None and lease.hdesk_name.strip():
            key = _normalize_desktop_token(lease.hdesk_name)
            if self._hdesk_names.get(key) == lease.seat_id:
                del self._hdesk_names[key]
        if lease.container_id is not None and lease.container_id.strip():
            key = lease.container_id.strip()
            if self._container_ids.get(key) == lease.seat_id:
                del self._container_ids[key]
        if lease.profile_dir is not None and lease.profile_dir.strip():
            key = _normalize_path_key(lease.profile_dir)
            if self._profile_dirs.get(key) == lease.seat_id:
                del self._profile_dirs[key]
        for hwnd in lease.hwnd_leases:
            h = int(hwnd)
            if self._hwnd_owners.get(h) == lease.seat_id:
                del self._hwnd_owners[h]

    def _committed_footprint(self) -> tuple[float, float, float]:
        ram = 0.0
        cpu = 0.0
        gpu = 0.0
        for lease in self._leases.values():
            ram += lease.footprint.ram_mb
            cpu += lease.footprint.cpu_cores
            gpu += lease.footprint.gpu_vram_mb
        return ram, cpu, gpu

    def compute_admissible_capacity(
        self,
        seat_kind: str = "chrome_profile",
        headroom: HostHeadroom | None = None,
        retry_after_seconds: float | None = None,
        api_429_count: int = 0,
        footprint: SeatFootprint | None = None,
    ) -> dict[str, Any]:
        """Compute dynamic admissible seat capacity from host headroom and backoff."""
        fp = self._resolve_footprint(seat_kind, footprint)
        snap = self._resolve_headroom(headroom)
        used_ram, used_cpu, used_gpu = self._committed_footprint()

        rem_ram = max(0.0, snap.available_ram_mb - used_ram)
        rem_cpu = max(0.0, snap.available_cpu_cores - used_cpu)
        rem_gpu = max(0.0, snap.available_gpu_vram_mb - used_gpu)

        bounds: dict[str, int] = {}
        if fp.ram_mb > 0.0:
            bounds["ram"] = math.floor(rem_ram / fp.ram_mb)
        if fp.cpu_cores > 0.0:
            bounds["cpu"] = math.floor(rem_cpu / fp.cpu_cores)
        if fp.gpu_vram_mb > 0.0 and snap.available_gpu_vram_mb > 0.0:
            bounds["gpu"] = math.floor(rem_gpu / fp.gpu_vram_mb)

        raw_capacity = min(bounds.values()) if bounds else 0
        raw_capacity = max(0, raw_capacity)

        throttled = False
        backoff_factor = 1.0
        if retry_after_seconds is not None and retry_after_seconds > 0.0:
            admissible = 0
            throttled = True
            backoff_factor = 0.0
        elif api_429_count > 0:
            backoff_factor = 0.5 ** int(api_429_count)
            admissible = math.floor(raw_capacity * backoff_factor)
            throttled = True
        else:
            admissible = raw_capacity

        limiting_resource = (
            min(bounds, key=lambda k: bounds[k]) if bounds else "none"
        )
        if throttled:
            limiting_resource = (
                "retry_after"
                if (retry_after_seconds is not None and retry_after_seconds > 0.0)
                else "api_429_backoff"
            )

        return {
            "seat_kind": seat_kind,
            "active_seats": len(self._leases),
            "raw_capacity": raw_capacity,
            "admissible_additional": admissible,
            "throttled": throttled,
            "backoff_factor": backoff_factor,
            "limiting_resource": limiting_resource,
            "remaining_ram_mb": rem_ram,
            "remaining_cpu_cores": rem_cpu,
            "remaining_gpu_vram_mb": rem_gpu,
            "footprint": fp.to_dict(),
            "headroom": snap.to_dict(),
            "verification_tier": self.verification_tier,
        }

    def plan(
        self,
        seat_kind: str = "chrome_profile",
        requested_seats: int = 1,
        headroom: HostHeadroom | None = None,
        retry_after_seconds: float | None = None,
        api_429_count: int = 0,
    ) -> dict[str, Any]:
        """Plan how many requested seats can be admitted right now."""
        if requested_seats < 0:
            raise ValueError(f"requested_seats must be >= 0, got {requested_seats}")
        cap = self.compute_admissible_capacity(
            seat_kind=seat_kind,
            headroom=headroom,
            retry_after_seconds=retry_after_seconds,
            api_429_count=api_429_count,
        )
        admissible = int(cap["admissible_additional"])
        planned_now = min(requested_seats, admissible)
        deferred = max(0, requested_seats - planned_now)
        return {
            "ok": True,
            "seat_kind": seat_kind,
            "requested_seats": requested_seats,
            "admissible_additional": admissible,
            "planned_now": planned_now,
            "deferred": deferred,
            "can_admit_all": deferred == 0,
            "limiting_resource": cap["limiting_resource"],
            "throttled": cap["throttled"],
            "verification_tier": cap["verification_tier"],
        }

    def _check_desktop_1_ban(self, request: SeatRequest) -> None:
        if request.seat_kind != "win_hdesk":
            return
        for field_name, value in (
            ("desktop_handle", request.desktop_handle),
            ("hdesk_name", request.hdesk_name),
        ):
            if value is not None and _normalize_desktop_token(value) in _BANNED_DESKTOP_TOKENS:
                raise FocusContentionError(
                    resource_type=field_name,
                    resource_value=value,
                    requested_seat_id=request.seat_id,
                )

    def _check_disjoint_leases(self, request: SeatRequest) -> None:
        if request.seat_id in self._leases:
            raise LeaseCollisionError(
                resource_type="seat_id",
                resource_value=request.seat_id,
                existing_seat_id=request.seat_id,
                requested_seat_id=request.seat_id,
            )

        if request.desktop_handle is not None and request.desktop_handle.strip():
            key = _normalize_desktop_token(request.desktop_handle)
            existing = self._desktop_handles.get(key)
            if existing is not None:
                raise LeaseCollisionError(
                    resource_type="desktop_handle",
                    resource_value=request.desktop_handle,
                    existing_seat_id=existing,
                    requested_seat_id=request.seat_id,
                )

        if request.hdesk_name is not None and request.hdesk_name.strip():
            key = _normalize_desktop_token(request.hdesk_name)
            existing = self._hdesk_names.get(key)
            if existing is not None:
                raise LeaseCollisionError(
                    resource_type="hdesk_name",
                    resource_value=request.hdesk_name,
                    existing_seat_id=existing,
                    requested_seat_id=request.seat_id,
                )

        if request.container_id is not None and request.container_id.strip():
            key = request.container_id.strip()
            existing = self._container_ids.get(key)
            if existing is not None:
                raise LeaseCollisionError(
                    resource_type="container_id",
                    resource_value=request.container_id,
                    existing_seat_id=existing,
                    requested_seat_id=request.seat_id,
                )

        if request.profile_dir is not None and request.profile_dir.strip():
            key = _normalize_path_key(request.profile_dir)
            existing = self._profile_dirs.get(key)
            if existing is not None:
                raise LeaseCollisionError(
                    resource_type="profile_dir",
                    resource_value=request.profile_dir,
                    existing_seat_id=existing,
                    requested_seat_id=request.seat_id,
                )

        seen_hwnds: set[int] = set()
        for hwnd in request.hwnd_leases:
            h = int(hwnd)
            if h in seen_hwnds:
                raise LeaseCollisionError(
                    resource_type="hwnd",
                    resource_value=str(h),
                    existing_seat_id=request.seat_id,
                    requested_seat_id=request.seat_id,
                )
            seen_hwnds.add(h)
            existing = self._hwnd_owners.get(h)
            if existing is not None:
                raise LeaseCollisionError(
                    resource_type="hwnd",
                    resource_value=str(h),
                    existing_seat_id=existing,
                    requested_seat_id=request.seat_id,
                )

    def admit(
        self,
        request: SeatRequest,
        headroom: HostHeadroom | None = None,
        retry_after_seconds: float | None = None,
        api_429_count: int = 0,
    ) -> dict[str, Any]:
        """Validate and admit a seat, persisting state atomically if configured."""
        fp = self._resolve_footprint(request.seat_kind, request.footprint)
        validate_canon_law_1(request.seat_id, request.mutation_contract)
        self._check_desktop_1_ban(request)
        self._check_disjoint_leases(request)

        cap = self.compute_admissible_capacity(
            seat_kind=request.seat_kind,
            headroom=headroom,
            retry_after_seconds=retry_after_seconds,
            api_429_count=api_429_count,
            footprint=fp,
        )
        admissible = int(cap["admissible_additional"])
        if admissible < 1:
            raise HeadroomExhaustedError(
                requested_seats=1,
                available_capacity=admissible,
                reason=f"limited by {cap['limiting_resource']}",
            )

        now = _utc_now_iso()
        lease = SeatLease(
            seat_id=request.seat_id,
            seat_kind=request.seat_kind,
            session_id=request.session_id,
            desktop_handle=request.desktop_handle,
            hdesk_name=request.hdesk_name,
            container_id=request.container_id,
            profile_dir=request.profile_dir,
            hwnd_leases=tuple(int(h) for h in request.hwnd_leases),
            created_at=now,
            heartbeat_at=now,
            status="active",
            mutation_mode=request.mutation_contract.mutation_mode.strip(),
            footprint=fp,
        )
        self._leases[lease.seat_id] = lease
        self._index_lease(lease)
        if self.state_file is not None:
            self.save()

        return {
            "ok": True,
            "admitted": True,
            "lease": lease.to_dict(),
            "capacity": cap,
            "verification_tier": self.verification_tier,
        }

    def release(self, seat_id: str) -> dict[str, Any]:
        """Release an active seat lease and persist state if configured."""
        lease = self._leases.pop(seat_id, None)
        if lease is None:
            return {
                "ok": False,
                "released": False,
                "seat_id": seat_id,
                "active_seats": len(self._leases),
                "verification_tier": self.verification_tier,
            }
        self._unindex_lease(lease)
        if self.state_file is not None:
            self.save()
        return {
            "ok": True,
            "released": True,
            "seat_id": seat_id,
            "active_seats": len(self._leases),
            "verification_tier": self.verification_tier,
        }

    def heartbeat(self, seat_id: str) -> dict[str, Any]:
        """Update heartbeat timestamp for an active seat."""
        lease = self._leases.get(seat_id)
        if lease is None:
            raise KeyError(f"Unknown seat_id {seat_id!r}")
        lease.heartbeat_at = _utc_now_iso()
        if self.state_file is not None:
            self.save()
        return {
            "ok": True,
            "seat_id": seat_id,
            "heartbeat_at": lease.heartbeat_at,
            "status": lease.status,
            "verification_tier": self.verification_tier,
        }

    def status(self, headroom: HostHeadroom | None = None) -> dict[str, Any]:
        """Return current fleet leases, committed footprint, and headroom."""
        snap = self._resolve_headroom(headroom)
        used_ram, used_cpu, used_gpu = self._committed_footprint()
        by_kind = {kind: 0 for kind in SEAT_KINDS}
        for lease in self._leases.values():
            by_kind[lease.seat_kind] = by_kind.get(lease.seat_kind, 0) + 1
        active_count = len(self._leases)
        return {
            "ok": True,
            "active_seats": active_count,
            "active_count": active_count,
            "by_kind": by_kind,
            "seats_by_kind": by_kind,
            "committed_footprint": {
                "ram_mb": used_ram,
                "cpu_cores": used_cpu,
                "gpu_vram_mb": used_gpu,
            },
            "headroom": snap.to_dict(),
            "seats": [lease.to_dict() for lease in self._leases.values()],
            "leases": {sid: lease.to_dict() for sid, lease in self._leases.items()},
            "verification_tier": self.verification_tier,
        }

    def save(self) -> None:
        """Persist scheduler state atomically (temp file + fsync + replace)."""
        if self.state_file is None:
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "saved_at": _utc_now_iso(),
            "leases": [lease.to_dict() for lease in self._leases.values()],
        }
        encoded = json.dumps(payload, indent=2, sort_keys=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=str(self.state_file.parent),
            prefix=f".{self.state_file.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.state_file)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def reload(self) -> None:
        """Reload scheduler state from disk and rebuild all lease indices."""
        if self.state_file is None or not self.state_file.exists():
            return
        data = json.loads(self.state_file.read_text(encoding="utf-8"))
        self._leases.clear()
        self._clear_indices()
        for raw_lease in data.get("leases", []):
            lease = SeatLease.from_dict(raw_lease)
            self._leases[lease.seat_id] = lease
            self._index_lease(lease)
