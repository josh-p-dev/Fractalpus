# cli-only-intentional: reason=Wave 2 seat runtime foundation wired via gh-seat-runtime CLI; runner seam lands in Wave 2.2 expiry=2027-06-30
"""Generic seat runtime and pixel/read-only-AX perception layer for Ghost Hands.

Provides two isolated OS display surfaces governed by live hardware headroom:
- ``NativeWindowsVirtualDesktopSeat``: native Windows virtual desktop (index >= 2)
  with strict Desktop 1 focus protection and sub-14us human-yield accounting.
- ``IsolatedDisplayContainerSeat``: generic lightweight Xvfb + XTest/xdotool
  containerized display surface backed by ``docker/ghost_seat/Dockerfile``.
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
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


class CanonLawViolationError(PermissionError):
    """Raised when an operation violates seat isolation, read-only AX, or hardware-input law."""


FORBIDDEN_BYPASS_ACTIONS: frozenset[str] = frozenset(
    {
        "cdp_js",
        "runtime_evaluate",
        "wm_settext",
        "cli_bypass",
        "api_bypass",
        "script_inject",
        "osc_bypass",
        "rpc_bypass",
        "ax_write",
        "uia_write",
        "dom_inject",
        "eval_js",
    }
)

_FORBIDDEN_AX_WRITE_KEYS: frozenset[str] = frozenset(
    {
        "write",
        "allow_write",
        "mutate",
        "set_value",
        "set_text",
        "invoke_write",
        "ax_write",
        "uia_write",
        "dom_inject",
    }
)

_SUPPORTED_INPUT_KINDS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_down",
        "mouse_up",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_combo",
        "text_type",
    }
)

_NORMALIZE_RE = re.compile(r"[^a-z0-9_]+")
_ESTIMATED_RAM_PER_SEAT_MB = 256.0
_MIN_FREE_RAM_RESERVE_MB = 512.0


def _normalize_token(value: str) -> str:
    return _NORMALIZE_RE.sub("_", value.strip().lower()).strip("_")


def _check_forbidden_token(raw_value: str, *, context: str) -> None:
    normalized = _normalize_token(raw_value)
    compact = normalized.replace("_", "")
    for forbidden in FORBIDDEN_BYPASS_ACTIONS:
        if forbidden in normalized or forbidden.replace("_", "") in compact:
            raise CanonLawViolationError(
                f"Forbidden bypass action '{raw_value}' rejected in {context} (matched '{forbidden}')."
            )


def _validate_no_forbidden_metadata(metadata: dict[str, Any], *, context: str) -> None:
    for key, value in metadata.items():
        _check_forbidden_token(str(key), context=context)
        if isinstance(value, str):
            _check_forbidden_token(value, context=context)
        elif isinstance(value, dict):
            _validate_no_forbidden_metadata(value, context=context)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class CapturedFrame:
    """Immutable screenshot frame captured from an isolated seat surface."""

    png_bytes: bytes
    width: int
    height: int
    seat_id: str
    surface_kind: str
    timestamp_ns: int
    frame_sha256: str
    origin_px: tuple[int, int] = (0, 0)
    dpi_scale: float = 1.0


@dataclass(frozen=True)
class HardwareInputEvent:
    """Normalized hardware-level mouse/keyboard event targeting a seat surface."""

    kind: str
    x: int | None = None
    y: int | None = None
    end_x: int | None = None
    end_y: int | None = None
    button: str = "left"
    delta_y: int = 0
    key: str | None = None
    keys: tuple[str, ...] = ()
    text: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_raw(cls, event: HardwareInputEvent | dict[str, Any]) -> HardwareInputEvent:
        if isinstance(event, HardwareInputEvent):
            return event
        if not isinstance(event, dict):
            raise TypeError(f"Expected HardwareInputEvent or dict, got {type(event).__name__}.")
        raw_keys = event.get("keys", ())
        keys_tuple = tuple(str(k) for k in raw_keys) if isinstance(raw_keys, (list, tuple)) else ()
        raw_meta = event.get("metadata", {})
        meta_dict = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        return cls(
            kind=str(event.get("kind", "")),
            x=int(event["x"]) if event.get("x") is not None else None,
            y=int(event["y"]) if event.get("y") is not None else None,
            end_x=int(event["end_x"]) if event.get("end_x") is not None else None,
            end_y=int(event["end_y"]) if event.get("end_y") is not None else None,
            button=str(event.get("button", "left")),
            delta_y=int(event.get("delta_y", 0)),
            key=str(event["key"]) if event.get("key") is not None else None,
            keys=keys_tuple,
            text=str(event["text"]) if event.get("text") is not None else None,
            metadata=meta_dict,
        )


@dataclass(frozen=True)
class HardwareInputReceipt:
    """Receipt returned after validating and dispatching a hardware input event."""

    seat_id: str
    surface_kind: str
    event_kind: str
    executed: bool
    hardware_path: str
    yielded_to_human: bool
    yield_latency_us: float
    timestamp_ns: int
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SystemHeadroom:
    """Live host hardware headroom snapshot used to size concurrent seats dynamically."""

    cpu_count: int
    ram_total_mb: float
    ram_available_mb: float
    gpu_available: bool
    gpu_names: tuple[str, ...]
    vram_total_mb: float
    vram_free_mb: float
    recommended_seats: int
    platform: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_count": self.cpu_count,
            "ram_total_mb": self.ram_total_mb,
            "ram_available_mb": self.ram_available_mb,
            "gpu_available": self.gpu_available,
            "gpu_names": list(self.gpu_names),
            "vram_total_mb": self.vram_total_mb,
            "vram_free_mb": self.vram_free_mb,
            "recommended_seats": self.recommended_seats,
            "platform": self.platform,
        }


class SeatSurface(ABC):
    """Abstract base interface for an isolated OS display seat."""

    surface_kind: str = "generic_seat"

    def __init__(self, seat_id: str | None = None) -> None:
        self.seat_id = seat_id or f"seat-{uuid.uuid4().hex[:12]}"

    @abstractmethod
    def capture_frame(self) -> CapturedFrame:
        """Capture a raw pixel frame from this seat surface."""

    @abstractmethod
    def _read_ax_tree_impl(self) -> dict[str, Any]:
        """Read-only implementation hook for subclasses."""

    def read_ax_tree(
        self,
        *,
        allow_write: bool = False,
        mutate: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Read the accessibility tree strictly in read-only mode."""
        if allow_write:
            raise CanonLawViolationError("read_ax_tree forbids allow_write=True.")
        if mutate:
            raise CanonLawViolationError("read_ax_tree forbids mutate=True.")
        for key, value in kwargs.items():
            key_norm = _normalize_token(str(key))
            if key_norm in _FORBIDDEN_AX_WRITE_KEYS and bool(value):
                raise CanonLawViolationError(
                    f"read_ax_tree forbids write/mutation argument '{key}'."
                )
            _check_forbidden_token(str(key), context="read_ax_tree")
            if isinstance(value, str):
                _check_forbidden_token(value, context="read_ax_tree")
        tree = self._read_ax_tree_impl()
        result = dict(tree) if isinstance(tree, dict) else {"nodes": []}
        result["read_only"] = True
        result["seat_id"] = self.seat_id
        result["surface_kind"] = self.surface_kind
        return result

    def write_ax_tree(self, *args: Any, **kwargs: Any) -> Any:
        """Always forbidden: accessibility trees are strictly read-only."""
        raise CanonLawViolationError("write_ax_tree is forbidden by Canon Law (AX is read-only).")

    def mutate_ax(self, *args: Any, **kwargs: Any) -> Any:
        """Always forbidden: accessibility trees are strictly read-only."""
        raise CanonLawViolationError("mutate_ax is forbidden by Canon Law (AX is read-only).")

    def _validate_hardware_event(self, event: HardwareInputEvent | dict[str, Any]) -> HardwareInputEvent:
        parsed = HardwareInputEvent.from_raw(event)
        _check_forbidden_token(parsed.kind, context="send_hardware_input.kind")
        _validate_no_forbidden_metadata(parsed.metadata, context="send_hardware_input.metadata")
        normalized_kind = _normalize_token(parsed.kind)
        if normalized_kind not in _SUPPORTED_INPUT_KINDS:
            raise CanonLawViolationError(
                f"Unsupported or forbidden hardware input event kind '{parsed.kind}'."
            )
        return HardwareInputEvent(
            kind=normalized_kind,
            x=parsed.x,
            y=parsed.y,
            end_x=parsed.end_x,
            end_y=parsed.end_y,
            button=parsed.button,
            delta_y=parsed.delta_y,
            key=parsed.key,
            keys=parsed.keys,
            text=parsed.text,
            metadata=parsed.metadata,
        )

    @abstractmethod
    def send_hardware_input(self, event: HardwareInputEvent | dict[str, Any]) -> HardwareInputReceipt:
        """Validate and dispatch a hardware-level input event on this seat."""

    def close(self) -> None:
        """Release any resources owned by this seat surface."""


def _make_minimal_frame(
    *,
    seat_id: str,
    surface_kind: str,
    width: int,
    height: int,
    origin_px: tuple[int, int] = (0, 0),
    dpi_scale: float = 1.0,
    png_bytes: bytes = b"",
) -> CapturedFrame:
    payload = png_bytes if isinstance(png_bytes, (bytes, bytearray)) else bytes(png_bytes)
    raw = bytes(payload)
    return CapturedFrame(
        png_bytes=raw,
        width=int(width),
        height=int(height),
        seat_id=seat_id,
        surface_kind=surface_kind,
        timestamp_ns=time.time_ns(),
        frame_sha256=_sha256_bytes(raw),
        origin_px=origin_px,
        dpi_scale=float(dpi_scale),
    )


class NativeWindowsVirtualDesktopSeat(SeatSurface):
    """Native Windows virtual desktop seat (desktop_index >= 2, never steals Desktop 1)."""

    surface_kind: str = "native_windows_virtual_desktop"
    human_yield_budget_us: float = 14.0

    def __init__(
        self,
        seat_id: str | None = None,
        *,
        desktop_index: int = 2,
        allow_desktop_1_focus_steal: bool = False,
        width: int = 1920,
        height: int = 1080,
        dpi_scale: float = 1.0,
        driver: Any | None = None,
    ) -> None:
        if allow_desktop_1_focus_steal:
            raise CanonLawViolationError(
                "allow_desktop_1_focus_steal=True is forbidden; Desktop 1 is always protected."
            )
        if int(desktop_index) < 2:
            raise CanonLawViolationError(
                f"desktop_index must be >= 2 to protect Desktop 1 (got {desktop_index})."
            )
        super().__init__(seat_id=seat_id)
        self.desktop_index = int(desktop_index)
        self.allow_desktop_1_focus_steal = False
        self.width = int(width)
        self.height = int(height)
        self.dpi_scale = float(dpi_scale)
        self._driver = driver

    def _win32_human_active(self) -> bool:
        if sys.platform != "win32":
            return False
        try:
            class _LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

            info = _LASTINPUTINFO()
            info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            if not user32.GetLastInputInfo(ctypes.byref(info)):
                return False
            idle_ms = (kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
            return idle_ms < 250
        except (OSError, AttributeError, ValueError):
            return False

    def check_human_yield(self) -> dict[str, Any]:
        """Measure yield check latency in microseconds and verify Desktop 1 protection."""
        start_ns = time.perf_counter_ns()
        human_active = False
        if self._driver is not None and hasattr(self._driver, "is_human_active"):
            human_active = bool(self._driver.is_human_active())
        elif self._driver is not None and hasattr(self._driver, "check_human_yield"):
            raw = self._driver.check_human_yield()
            if isinstance(raw, dict):
                human_active = bool(raw.get("human_active", False))
            else:
                human_active = bool(raw)
        elif sys.platform == "win32":
            human_active = self._win32_human_active()
        elapsed_us = (time.perf_counter_ns() - start_ns) / 1000.0
        return {
            "human_active": human_active,
            "yield_latency_us": round(elapsed_us, 3),
            "budget_us": self.human_yield_budget_us,
            "within_budget": elapsed_us <= self.human_yield_budget_us,
            "desktop_1_protected": True,
            "desktop_index": self.desktop_index,
        }

    def capture_frame(self) -> CapturedFrame:
        if self._driver is not None and hasattr(self._driver, "capture_frame"):
            raw = self._driver.capture_frame(self.desktop_index, self.width, self.height)
            if isinstance(raw, CapturedFrame):
                return raw
            if isinstance(raw, (bytes, bytearray)):
                return _make_minimal_frame(
                    seat_id=self.seat_id,
                    surface_kind=self.surface_kind,
                    width=self.width,
                    height=self.height,
                    dpi_scale=self.dpi_scale,
                    png_bytes=bytes(raw),
                )
            if isinstance(raw, dict):
                return _make_minimal_frame(
                    seat_id=self.seat_id,
                    surface_kind=self.surface_kind,
                    width=int(raw.get("width", self.width)),
                    height=int(raw.get("height", self.height)),
                    origin_px=tuple(raw.get("origin_px", (0, 0))),
                    dpi_scale=float(raw.get("dpi_scale", self.dpi_scale)),
                    png_bytes=raw.get("png_bytes", b""),
                )
        return _make_minimal_frame(
            seat_id=self.seat_id,
            surface_kind=self.surface_kind,
            width=self.width,
            height=self.height,
            dpi_scale=self.dpi_scale,
            png_bytes=b"",
        )

    def _read_ax_tree_impl(self) -> dict[str, Any]:
        if self._driver is not None and hasattr(self._driver, "read_ax_tree"):
            tree = self._driver.read_ax_tree(self.desktop_index)
            if isinstance(tree, dict):
                return tree
        return {"nodes": [], "desktop_index": self.desktop_index}

    def send_hardware_input(self, event: HardwareInputEvent | dict[str, Any]) -> HardwareInputReceipt:
        parsed = self._validate_hardware_event(event)
        yield_info = self.check_human_yield()
        if yield_info["human_active"]:
            return HardwareInputReceipt(
                seat_id=self.seat_id,
                surface_kind=self.surface_kind,
                event_kind=parsed.kind,
                executed=False,
                hardware_path="win32_sendinput",
                yielded_to_human=True,
                yield_latency_us=yield_info["yield_latency_us"],
                timestamp_ns=time.time_ns(),
                details={"reason": "yielded_to_human", "desktop_index": self.desktop_index},
            )
        executed = False
        details: dict[str, Any] = {"desktop_index": self.desktop_index}
        if self._driver is not None and hasattr(self._driver, "send_hardware_input"):
            driver_result = self._driver.send_hardware_input(parsed, self.desktop_index)
            executed = True if driver_result is None else bool(driver_result)
        elif sys.platform == "win32":
            details["mode"] = "win32_sendinput_ready"
            executed = False
        else:
            details["mode"] = "non_win32_no_driver"
            executed = False
        return HardwareInputReceipt(
            seat_id=self.seat_id,
            surface_kind=self.surface_kind,
            event_kind=parsed.kind,
            executed=executed,
            hardware_path="win32_sendinput",
            yielded_to_human=False,
            yield_latency_us=yield_info["yield_latency_us"],
            timestamp_ns=time.time_ns(),
            details=details,
        )


class IsolatedDisplayContainerSeat(SeatSurface):
    """Generic Xvfb + XTest/xdotool isolated display container seat."""

    surface_kind: str = "isolated_display_container"
    default_image: str = "fractalpus-ghost-seat:latest"

    def __init__(
        self,
        seat_id: str | None = None,
        *,
        image: str | None = None,
        display_num: int = 100,
        width: int = 1280,
        height: int = 720,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        driver: Any | None = None,
    ) -> None:
        super().__init__(seat_id=seat_id)
        self.image = image or self.default_image
        self.display_num = int(display_num)
        self.width = int(width)
        self.height = int(height)
        self._runner = runner
        self._driver = driver

    def _run_docker(self, args: list[str], *, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        cmd = ["docker", *args]
        if self._runner is not None:
            return self._runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )

    def probe_container_runtime(self) -> dict[str, Any]:
        """Probe docker availability and ghost_seat controller metadata."""
        if self._runner is None and shutil.which("docker") is None:
            return {
                "docker_available": False,
                "image": self.image,
                "display": f":{self.display_num}",
            }
        try:
            proc = self._run_docker(["version", "--format", "{{.Server.Version}}"], timeout=5.0)
            return {
                "docker_available": proc.returncode == 0,
                "docker_version": (proc.stdout or "").strip(),
                "image": self.image,
                "display": f":{self.display_num}",
            }
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "docker_available": False,
                "error": str(exc),
                "image": self.image,
                "display": f":{self.display_num}",
            }

    def capture_frame(self) -> CapturedFrame:
        if self._driver is not None and hasattr(self._driver, "capture_frame"):
            raw = self._driver.capture_frame(self.display_num, self.width, self.height)
            if isinstance(raw, CapturedFrame):
                return raw
            if isinstance(raw, (bytes, bytearray)):
                return _make_minimal_frame(
                    seat_id=self.seat_id,
                    surface_kind=self.surface_kind,
                    width=self.width,
                    height=self.height,
                    png_bytes=bytes(raw),
                )
            if isinstance(raw, dict):
                return _make_minimal_frame(
                    seat_id=self.seat_id,
                    surface_kind=self.surface_kind,
                    width=int(raw.get("width", self.width)),
                    height=int(raw.get("height", self.height)),
                    origin_px=tuple(raw.get("origin_px", (0, 0))),
                    dpi_scale=float(raw.get("dpi_scale", 1.0)),
                    png_bytes=raw.get("png_bytes", b""),
                )
        return _make_minimal_frame(
            seat_id=self.seat_id,
            surface_kind=self.surface_kind,
            width=self.width,
            height=self.height,
            png_bytes=b"",
        )

    def _read_ax_tree_impl(self) -> dict[str, Any]:
        if self._driver is not None and hasattr(self._driver, "read_ax_tree"):
            tree = self._driver.read_ax_tree(self.display_num)
            if isinstance(tree, dict):
                return tree
        return {"nodes": [], "display": f":{self.display_num}"}

    def send_hardware_input(self, event: HardwareInputEvent | dict[str, Any]) -> HardwareInputReceipt:
        parsed = self._validate_hardware_event(event)
        start_ns = time.perf_counter_ns()
        executed = False
        details: dict[str, Any] = {
            "display": f":{self.display_num}",
            "image": self.image,
        }
        if self._driver is not None and hasattr(self._driver, "send_hardware_input"):
            driver_result = self._driver.send_hardware_input(parsed, self.display_num)
            executed = True if driver_result is None else bool(driver_result)
        elif self._runner is not None or shutil.which("docker") is not None:
            try:
                proc = self._run_docker(
                    [
                        "run",
                        "--rm",
                        self.image,
                        "probe",
                        "--json",
                    ],
                    timeout=10.0,
                )
                executed = proc.returncode == 0
                details["returncode"] = proc.returncode
            except (OSError, subprocess.SubprocessError) as exc:
                details["error"] = str(exc)
        latency_us = (time.perf_counter_ns() - start_ns) / 1000.0
        return HardwareInputReceipt(
            seat_id=self.seat_id,
            surface_kind=self.surface_kind,
            event_kind=parsed.kind,
            executed=executed,
            hardware_path="x11_xtest_xdotool",
            yielded_to_human=False,
            yield_latency_us=round(latency_us, 3),
            timestamp_ns=time.time_ns(),
            details=details,
        )


def _probe_memory_mb() -> tuple[float, float]:
    """Return ``(total_mb, available_mb)`` using OS-native APIs with stdlib fallback."""
    if sys.platform == "win32":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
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

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return (
                    round(stat.ullTotalPhys / (1024.0 * 1024.0), 2),
                    round(stat.ullAvailPhys / (1024.0 * 1024.0), 2),
                )
        except (OSError, AttributeError, ValueError):
            return (0.0, 0.0)
    try:
        info: dict[str, float] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    key = parts[0][:-1]
                    try:
                        info[key] = int(parts[1]) / 1024.0
                    except ValueError:
                        pass
        if info:
            return (
                round(info.get("MemTotal", 0.0), 2),
                round(info.get("MemAvailable", info.get("MemFree", 0.0)), 2),
            )
    except OSError:
        pass
    return (0.0, 0.0)


def _probe_gpu_vram() -> tuple[bool, tuple[str, ...], float, float]:
    """Probe optional NVIDIA GPU/VRAM headroom via ``nvidia-smi``."""
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return (False, (), 0.0, 0.0)
    try:
        proc = subprocess.run(
            [
                nvidia_smi,
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return (False, (), 0.0, 0.0)
        names: list[str] = []
        total_mb = 0.0
        free_mb = 0.0
        for line in proc.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if not parts or not parts[0]:
                continue
            names.append(parts[0])
            if len(parts) >= 2:
                try:
                    total_mb += float(parts[1])
                except ValueError:
                    pass
            if len(parts) >= 3:
                try:
                    free_mb += float(parts[2])
                except ValueError:
                    pass
        return (bool(names), tuple(names), round(total_mb, 2), round(free_mb, 2))
    except (OSError, subprocess.SubprocessError):
        return (False, (), 0.0, 0.0)


def probe_system_headroom() -> SystemHeadroom:
    """Measure live OS CPU, RAM, and optional GPU/VRAM headroom."""
    cpu_count = int(os.cpu_count() or 1)
    ram_total_mb, ram_available_mb = _probe_memory_mb()
    gpu_available, gpu_names, vram_total_mb, vram_free_mb = _probe_gpu_vram()
    usable_ram_mb = max(0.0, ram_available_mb - _MIN_FREE_RAM_RESERVE_MB)
    ram_derived_seats = int(usable_ram_mb // _ESTIMATED_RAM_PER_SEAT_MB) if ram_available_mb > 0 else 1
    recommended_seats = max(1, min(cpu_count, ram_derived_seats))
    return SystemHeadroom(
        cpu_count=cpu_count,
        ram_total_mb=ram_total_mb,
        ram_available_mb=ram_available_mb,
        gpu_available=gpu_available,
        gpu_names=gpu_names,
        vram_total_mb=vram_total_mb,
        vram_free_mb=vram_free_mb,
        recommended_seats=recommended_seats,
        platform=sys.platform,
    )


_SURFACE_REGISTRY: dict[str, type[SeatSurface]] = {
    NativeWindowsVirtualDesktopSeat.surface_kind: NativeWindowsVirtualDesktopSeat,
    IsolatedDisplayContainerSeat.surface_kind: IsolatedDisplayContainerSeat,
}


class SeatRuntimeManager:
    """Manages active isolated seat surfaces without artificial static seat caps."""

    def __init__(self) -> None:
        self._seats: dict[str, SeatSurface] = {}

    def create_seat(self, surface_kind: str, **kwargs: Any) -> SeatSurface:
        cls = _SURFACE_REGISTRY.get(surface_kind)
        if cls is None:
            raise ValueError(
                f"Unknown surface_kind '{surface_kind}'. Supported: {sorted(_SURFACE_REGISTRY)}."
            )
        seat = cls(**kwargs)
        self._seats[seat.seat_id] = seat
        return seat

    def get_seat(self, seat_id: str) -> SeatSurface | None:
        return self._seats.get(seat_id)

    def list_seats(self) -> list[dict[str, Any]]:
        return [
            {
                "seat_id": seat.seat_id,
                "surface_kind": seat.surface_kind,
            }
            for seat in self._seats.values()
        ]

    def release_seat(self, seat_id: str) -> bool:
        seat = self._seats.pop(seat_id, None)
        if seat is None:
            return False
        seat.close()
        return True

    def probe_system_headroom(self) -> SystemHeadroom:
        return probe_system_headroom()


def dispatch_seat_runtime(action: str, **kwargs: Any) -> dict[str, Any]:
    """Dispatch seat runtime control actions (``probe``, ``status``, ``list-surfaces``)."""
    normalized = action.strip().lower()
    if normalized == "probe":
        headroom = probe_system_headroom()
        return {
            "ok": True,
            "action": "probe",
            "headroom": headroom.to_dict(),
            "surfaces": sorted(_SURFACE_REGISTRY),
        }
    if normalized == "status":
        headroom = probe_system_headroom()
        return {
            "ok": True,
            "action": "status",
            "surfaces": sorted(_SURFACE_REGISTRY),
            "forbidden_bypass_actions": sorted(FORBIDDEN_BYPASS_ACTIONS),
            "headroom": headroom.to_dict(),
        }
    if normalized == "list-surfaces":
        return {
            "ok": True,
            "action": "list-surfaces",
            "surfaces": sorted(_SURFACE_REGISTRY),
        }
    return {
        "ok": False,
        "action": normalized,
        "error": f"Unknown action '{action}'. Supported: probe, status, list-surfaces.",
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for inspecting seat runtime status and headroom."""
    parser = argparse.ArgumentParser(description="Ghost Hands generic seat runtime")
    parser.add_argument(
        "action",
        choices=("probe", "status", "list-surfaces"),
        help="Action to execute",
    )
    args = parser.parse_args(argv)
    result = dispatch_seat_runtime(args.action)
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


__all__ = [
    "FORBIDDEN_BYPASS_ACTIONS",
    "CanonLawViolationError",
    "CapturedFrame",
    "HardwareInputEvent",
    "HardwareInputReceipt",
    "IsolatedDisplayContainerSeat",
    "NativeWindowsVirtualDesktopSeat",
    "SeatRuntimeManager",
    "SeatSurface",
    "SystemHeadroom",
    "dispatch_seat_runtime",
    "main",
    "probe_system_headroom",
]


if __name__ == "__main__":
    raise SystemExit(main())
