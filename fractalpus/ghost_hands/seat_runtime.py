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
import base64
import ctypes
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Self

from fractalpus.ghost_hands.desktop_seat_guard import (
    FORBIDDEN_AX_WRITE_KEYS as _FORBIDDEN_AX_WRITE_KEYS,
)
from fractalpus.ghost_hands.desktop_seat_guard import (
    FORBIDDEN_BYPASS_ACTIONS,
    DesktopSeatGuard,
)
from fractalpus.ghost_hands.desktop_seat_guard import (
    SUPPORTED_INPUT_KINDS as _SUPPORTED_INPUT_KINDS,
)
from fractalpus.ghost_hands.desktop_seat_guard import (
    find_forbidden_bypass as _find_forbidden_bypass,
)
from fractalpus.ghost_hands.desktop_seat_guard import (
    normalize_token as _normalize_token,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


class CanonLawViolationError(PermissionError):
    """Raised when an operation violates seat isolation, read-only AX, or hardware-input law."""

_NORMALIZE_RE = re.compile(r"[^a-z0-9_]+")
_ESTIMATED_RAM_PER_SEAT_MB = 256.0
_MIN_FREE_RAM_RESERVE_MB = 512.0

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


_LASTINPUTINFO_SIZE = ctypes.sizeof(_LASTINPUTINFO)


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_ulong),
        ("wParamL", ctypes.c_ushort),
        ("wParamH", ctypes.c_ushort),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_ulong),
        ("u", _INPUT_UNION),
    ]


_WIN32_GET_LAST_INPUT_INFO: Any = None
_WIN32_GET_TICK_COUNT: Any = None
_WIN32_SEND_INPUT: Any = None
_WIN32_BYREF = ctypes.byref

if sys.platform == "win32":
    try:
        _user32 = ctypes.windll.user32
        _kernel32 = ctypes.windll.kernel32
        _WIN32_GET_LAST_INPUT_INFO = _user32.GetLastInputInfo
        _WIN32_GET_TICK_COUNT = _kernel32.GetTickCount
        _WIN32_SEND_INPUT = _user32.SendInput
        _WIN32_SEND_INPUT.argtypes = [ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int]
        _WIN32_SEND_INPUT.restype = ctypes.c_uint
    except (OSError, AttributeError):
        _WIN32_GET_LAST_INPUT_INFO = None
        _WIN32_GET_TICK_COUNT = None
        _WIN32_SEND_INPUT = None

_MOUSE_BUTTON_FLAGS: dict[str, tuple[int, int]] = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}

_VK_CODE_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "escape": 0x1B,
    "esc": 0x1B,
    "space": 0x20,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "win": 0x5B,
    "lwin": 0x5B,
    "super": 0x5B,
    "meta": 0x5B,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    **{chr(c): c for c in range(ord("0"), ord("9") + 1)},
    **{chr(c).lower(): c for c in range(ord("A"), ord("Z") + 1)},
}


def _resolve_vk_code(key: str) -> int:
    normalized = key.strip().lower()
    if normalized in _VK_CODE_MAP:
        return _VK_CODE_MAP[normalized]
    raise ValueError(f"Unsupported virtual key name: '{key}'.")


def _normalize_abs_coord(value: int, extent: int) -> int:
    span = max(1, int(extent) - 1)
    clamped = max(0, min(int(value), span))
    return round((clamped * 65535) / span)


def _make_mouse_input(
    *,
    dx: int = 0,
    dy: int = 0,
    mouse_data: int = 0,
    flags: int = 0,
) -> _INPUT:
    inp = _INPUT()
    inp.type = INPUT_MOUSE
    inp.u.mi = _MOUSEINPUT(
        dx=int(dx),
        dy=int(dy),
        mouseData=int(mouse_data) & 0xFFFFFFFF,
        dwFlags=int(flags),
        time=0,
        dwExtraInfo=0,
    )
    return inp


def _make_keybd_input(*, vk: int = 0, scan: int = 0, flags: int = 0) -> _INPUT:
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki = _KEYBDINPUT(
        wVk=int(vk),
        wScan=int(scan),
        dwFlags=int(flags),
        time=0,
        dwExtraInfo=0,
    )
    return inp


def _validate_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must not be a bool.")  # noqa: TRY004
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be finite (got {value!r}).")
    result = int(value)
    if min_value is not None and result < min_value:
        raise ValueError(f"{name} must be >= {min_value} (got {result}).")
    return result


def _validate_finite_float(
    value: Any,
    name: str,
    *,
    min_value: float | None = None,
    strict: bool = False,
) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must not be a bool.")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite (got {value!r}).")
    if min_value is not None and (
        (strict and result <= min_value) or (not strict and result < min_value)
    ):
        op = ">" if strict else ">="
        raise ValueError(f"{name} must be {op} {min_value} (got {result}).")
    return result


def build_win32_sendinput_structs(
    event: HardwareInputEvent,
    *,
    screen_width: int = 1920,
    screen_height: int = 1080,
) -> list[_INPUT]:
    """Build 64-bit-safe Win32 ``INPUT`` structures for a ``HardwareInputEvent``."""
    screen_width = _validate_int(screen_width, "screen_width", min_value=1)
    screen_height = _validate_int(screen_height, "screen_height", min_value=1)
    kind = _normalize_token(event.kind)
    structs: list[_INPUT] = []
    move_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK

    def _append_move(x: int, y: int) -> None:
        structs.append(
            _make_mouse_input(
                dx=_normalize_abs_coord(x, screen_width),
                dy=_normalize_abs_coord(y, screen_height),
                flags=move_flags,
            )
        )

    btn_key = event.button.strip().lower()
    down_flag, up_flag = _MOUSE_BUTTON_FLAGS.get(btn_key, _MOUSE_BUTTON_FLAGS["left"])

    if kind == "mouse_move":
        if event.x is not None and event.y is not None:
            _append_move(event.x, event.y)
    elif kind == "mouse_click":
        if event.x is not None and event.y is not None:
            _append_move(event.x, event.y)
        structs.append(_make_mouse_input(flags=down_flag))
        structs.append(_make_mouse_input(flags=up_flag))
    elif kind == "mouse_down":
        if event.x is not None and event.y is not None:
            _append_move(event.x, event.y)
        structs.append(_make_mouse_input(flags=down_flag))
    elif kind == "mouse_up":
        if event.x is not None and event.y is not None:
            _append_move(event.x, event.y)
        structs.append(_make_mouse_input(flags=up_flag))
    elif kind == "mouse_drag":
        if event.x is not None and event.y is not None:
            _append_move(event.x, event.y)
        structs.append(_make_mouse_input(flags=down_flag))
        if event.end_x is not None and event.end_y is not None:
            _append_move(event.end_x, event.end_y)
        structs.append(_make_mouse_input(flags=up_flag))
    elif kind == "mouse_scroll":
        structs.append(
            _make_mouse_input(
                mouse_data=int(event.delta_y) * 120,
                flags=MOUSEEVENTF_WHEEL,
            )
        )
    elif kind == "key_press":
        if event.key is not None:
            vk = _resolve_vk_code(event.key)
            structs.append(_make_keybd_input(vk=vk, flags=0))
            structs.append(_make_keybd_input(vk=vk, flags=KEYEVENTF_KEYUP))
    elif kind == "key_combo":
        keys = event.keys if event.keys else ((event.key,) if event.key is not None else ())
        vks = [_resolve_vk_code(k) for k in keys]
        for vk in vks:
            structs.append(_make_keybd_input(vk=vk, flags=0))
        for vk in reversed(vks):
            structs.append(_make_keybd_input(vk=vk, flags=KEYEVENTF_KEYUP))
    elif kind == "text_type":
        raw = (event.text or "").encode("utf-16-le")
        for idx in range(0, len(raw), 2):
            code_unit = raw[idx] | (raw[idx + 1] << 8)
            structs.append(_make_keybd_input(vk=0, scan=code_unit, flags=KEYEVENTF_UNICODE))
            structs.append(
                _make_keybd_input(vk=0, scan=code_unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
            )
    else:
        raise CanonLawViolationError(f"Unsupported Win32 SendInput event kind '{event.kind}'.")

    return structs


def _dispatch_win32_sendinput(
    event: HardwareInputEvent,
    *,
    screen_width: int = 1920,
    screen_height: int = 1080,
) -> dict[str, Any]:
    structs = build_win32_sendinput_structs(
        event,
        screen_width=screen_width,
        screen_height=screen_height,
    )
    if sys.platform != "win32" or _WIN32_SEND_INPUT is None:
        return {
            "sent": 0,
            "expected": len(structs),
            "error": "win32_sendinput_unavailable",
        }
    if not structs:
        return {"sent": 0, "expected": 0, "mode": "win32_sendinput"}
    array_type = _INPUT * len(structs)
    payload = array_type(*structs)
    sent = int(_WIN32_SEND_INPUT(len(structs), payload, ctypes.sizeof(_INPUT)))
    return {"sent": sent, "expected": len(structs), "mode": "win32_sendinput"}


def read_win32_uia_tree_readonly(
    hwnd: int | None = None,
    *,
    max_elements: int = 64,
) -> dict[str, Any]:
    """Extract a strictly read-only UI Automation accessibility tree on Windows."""
    if sys.platform != "win32":
        return {"read_only": True, "nodes": [], "error": "not_win32"}
    try:
        import comtypes  # type: ignore[import-not-found]
        import comtypes.client  # type: ignore[import-not-found]
    except ImportError:
        return {"read_only": True, "nodes": [], "error": "comtypes_unavailable"}

    nodes: list[dict[str, Any]] = []
    com_error_cls = getattr(comtypes, "COMError", OSError)
    try:
        uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
        uia = comtypes.client.CreateObject(
            uia_mod.CUIAutomation,
            interface=uia_mod.IUIAutomation,
        )
        root = uia.ElementFromHandle(hwnd) if hwnd is not None else uia.GetRootElement()
        if root is None:
            return {"read_only": True, "nodes": [], "error": "uia_root_unavailable"}
        condition = uia.CreateTrueCondition()
        scope = uia_mod.TreeScope_Subtree if hwnd is not None else uia_mod.TreeScope_Children
        elements = root.FindAll(scope, condition)
        limit = min(int(elements.Length), max(0, int(max_elements)))
        for idx in range(limit):
            el = elements.GetElement(idx)
            rect = el.CurrentBoundingRectangle
            bbox = [
                int(rect.left),
                int(rect.top),
                int(rect.right - rect.left),
                int(rect.bottom - rect.top),
            ]
            nodes.append(
                {
                    "role": str(el.CurrentLocalizedControlType or el.CurrentControlType),
                    "name": str(el.CurrentName or ""),
                    "automation_id": str(el.CurrentAutomationId or ""),
                    "bbox": bbox,
                    "enabled": bool(el.CurrentIsEnabled),
                    "readonly": True,
                }
            )
    except (OSError, AttributeError, ValueError, RuntimeError, TypeError, com_error_cls) as exc:
        return {"read_only": True, "nodes": nodes, "error": str(exc)}

    return {"read_only": True, "nodes": nodes}


def _check_forbidden_token(raw_value: str, *, context: str) -> None:
    forbidden = _find_forbidden_bypass(raw_value)
    if forbidden is not None:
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
            x=_validate_int(event["x"], "x") if event.get("x") is not None else None,
            y=_validate_int(event["y"], "y") if event.get("y") is not None else None,
            end_x=_validate_int(event["end_x"], "end_x") if event.get("end_x") is not None else None,
            end_y=_validate_int(event["end_y"], "end_y") if event.get("end_y") is not None else None,
            button=str(event.get("button", "left")),
            delta_y=_validate_int(event.get("delta_y", 0), "delta_y"),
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
        live_sendinput_enabled: bool = False,
        live_uia_enabled: bool = False,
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
        self.width = _validate_int(width, "width", min_value=1)
        self.height = _validate_int(height, "height", min_value=1)
        self.dpi_scale = _validate_finite_float(dpi_scale, "dpi_scale", min_value=0.0, strict=True)
        self._driver = driver
        self.live_sendinput_enabled = bool(live_sendinput_enabled)
        self.live_uia_enabled = bool(live_uia_enabled)
        self.guard = DesktopSeatGuard(
            seat_id=self.seat_id,
            desktop_index=self.desktop_index,
            require_isolated_desktop=True,
        )
        self.guard.transition("active", reason="seat_initialized")

    def _win32_human_active(self) -> bool:
        if _WIN32_GET_LAST_INPUT_INFO is None or _WIN32_GET_TICK_COUNT is None:
            return False
        info = _LASTINPUTINFO()
        info.cbSize = _LASTINPUTINFO_SIZE
        if not _WIN32_GET_LAST_INPUT_INFO(_WIN32_BYREF(info)):
            return False
        idle_ms = (_WIN32_GET_TICK_COUNT() - info.dwTime) & 0xFFFFFFFF
        return idle_ms < 250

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

    def close(self) -> None:
        """Release any resources owned by this seat surface."""
        if self.guard.state not in ("released", "faulted"):
            self.guard.transition("released", reason="seat_closed")

    def _read_ax_tree_impl(self) -> dict[str, Any]:
        if self._driver is not None and hasattr(self._driver, "read_ax_tree"):
            tree = self._driver.read_ax_tree(self.desktop_index)
            if isinstance(tree, dict):
                return tree
        if self._driver is None and self.live_uia_enabled:
            tree = read_win32_uia_tree_readonly()
            tree["desktop_index"] = self.desktop_index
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
        elif sys.platform == "win32" and self.live_sendinput_enabled:
            dispatch_result = _dispatch_win32_sendinput(
                parsed,
                screen_width=self.width,
                screen_height=self.height,
            )
            details.update(dispatch_result)
            executed = True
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
        container_name: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        driver: Any | None = None,
    ) -> None:
        super().__init__(seat_id=seat_id)
        self.image = image or self.default_image
        self.display_num = _validate_int(display_num, "display_num", min_value=0)
        self.width = _validate_int(width, "width", min_value=1)
        self.height = _validate_int(height, "height", min_value=1)
        self.container_name = container_name
        self._runner = runner
        self._driver = driver

    def _run_docker(self, args: list[str], *, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        timeout = _validate_finite_float(timeout, "timeout", min_value=0.0, strict=True)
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
        elif self.container_name:
            try:
                proc = self._run_docker(
                    [
                        "exec",
                        self.container_name,
                        "python3",
                        "/opt/ghost_seat/seat_controller.py",
                        "capture-png",
                        "--display",
                        f":{self.display_num}",
                        "--base64",
                    ],
                    timeout=15.0,
                )
                if proc.returncode == 0 and proc.stdout:
                    payload = json.loads(proc.stdout)
                    raw_b64 = payload.get("png_base64", "")
                    png_bytes = base64.b64decode(raw_b64) if raw_b64 else b""
                    return _make_minimal_frame(
                        seat_id=self.seat_id,
                        surface_kind=self.surface_kind,
                        width=int(payload.get("width", self.width)),
                        height=int(payload.get("height", self.height)),
                        png_bytes=png_bytes,
                    )
            except (OSError, subprocess.SubprocessError, ValueError, TypeError):
                pass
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
        elif self.container_name:
            cmd = [
                "exec",
                self.container_name,
                "python3",
                "/opt/ghost_seat/seat_controller.py",
                "send-input",
                "--display",
                f":{self.display_num}",
                "--kind",
                parsed.kind,
            ]
            if parsed.x is not None:
                cmd.extend(["--x", str(parsed.x)])
            if parsed.y is not None:
                cmd.extend(["--y", str(parsed.y)])
            if parsed.end_x is not None:
                cmd.extend(["--end-x", str(parsed.end_x)])
            if parsed.end_y is not None:
                cmd.extend(["--end-y", str(parsed.end_y)])
            if parsed.button:
                cmd.extend(["--button", parsed.button])
            if parsed.delta_y:
                cmd.extend(["--delta-y", str(parsed.delta_y)])
            if parsed.key is not None:
                cmd.extend(["--key", parsed.key])
            if parsed.keys:
                cmd.extend(["--keys", ",".join(parsed.keys)])
            if parsed.text is not None:
                cmd.extend(["--text", parsed.text])
            details["container_name"] = self.container_name
            try:
                proc = self._run_docker(cmd, timeout=15.0)
                executed = proc.returncode == 0
                details["returncode"] = proc.returncode
                if proc.stdout:
                    details["stdout"] = proc.stdout.strip()
                if proc.stderr and proc.returncode != 0:
                    details["stderr"] = proc.stderr.strip()
            except (OSError, subprocess.SubprocessError) as exc:
                details["error"] = str(exc)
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


@dataclass
class SeatLease:
    """Tracks ownership and liveness metadata for an active seat surface."""

    seat_id: str
    owner_id: str
    surface_kind: str
    acquired_at_ns: int
    last_heartbeat_ns: int
    ttl_seconds: float | None = None


class SeatRuntimeManager:
    """Manages active isolated seat surfaces without artificial static seat caps."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._seats: dict[str, SeatSurface] = {}
        self._leases: dict[str, SeatLease] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release_all()

    def create_seat(self, surface_kind: str, **kwargs: Any) -> SeatSurface:
        cls = _SURFACE_REGISTRY.get(surface_kind)
        if cls is None:
            raise ValueError(
                f"Unknown surface_kind '{surface_kind}'. Supported: {sorted(_SURFACE_REGISTRY)}."
            )
        seat = cls(**kwargs)
        now_ns = time.time_ns()
        with self._lock:
            self._seats[seat.seat_id] = seat
            self._leases[seat.seat_id] = SeatLease(
                seat_id=seat.seat_id,
                owner_id="default",
                surface_kind=seat.surface_kind,
                acquired_at_ns=now_ns,
                last_heartbeat_ns=now_ns,
                ttl_seconds=None,
            )
        return seat

    def acquire_lease(
        self,
        surface_kind: str,
        *,
        owner_id: str = "default",
        ttl_seconds: float | None = None,
        **kwargs: Any,
    ) -> SeatSurface:
        """Create a seat and bind it to an explicit lease for stale/orphan cleanup."""
        validated_ttl = (
            _validate_finite_float(ttl_seconds, "ttl_seconds", min_value=0.0)
            if ttl_seconds is not None
            else None
        )
        cls = _SURFACE_REGISTRY.get(surface_kind)
        if cls is None:
            raise ValueError(
                f"Unknown surface_kind '{surface_kind}'. Supported: {sorted(_SURFACE_REGISTRY)}."
            )
        seat = cls(**kwargs)
        now_ns = time.time_ns()
        with self._lock:
            self._seats[seat.seat_id] = seat
            self._leases[seat.seat_id] = SeatLease(
                seat_id=seat.seat_id,
                owner_id=owner_id,
                surface_kind=seat.surface_kind,
                acquired_at_ns=now_ns,
                last_heartbeat_ns=now_ns,
                ttl_seconds=validated_ttl,
            )
        return seat

    def heartbeat_lease(self, seat_id: str, *, now_ns: int | None = None) -> bool:
        """Refresh the heartbeat timestamp for an active seat lease."""
        with self._lock:
            lease = self._leases.get(seat_id)
            if lease is None:
                return False
            lease.last_heartbeat_ns = time.time_ns() if now_ns is None else int(now_ns)
            return True

    def get_lease(self, seat_id: str) -> SeatLease | None:
        with self._lock:
            return self._leases.get(seat_id)

    def get_seat(self, seat_id: str) -> SeatSurface | None:
        with self._lock:
            return self._seats.get(seat_id)

    def list_seats(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "seat_id": seat.seat_id,
                    "surface_kind": seat.surface_kind,
                }
                for seat in self._seats.values()
            ]

    def release_seat(self, seat_id: str) -> bool:
        with self._lock:
            seat = self._seats.pop(seat_id, None)
            self._leases.pop(seat_id, None)
        if seat is None:
            return False
        try:
            seat.close()
        except Exception as exc:  # noqa: BLE001 — cleanup must not leak or block other releases
            _ = exc
        return True

    def cleanup_stale_leases(
        self,
        max_idle_seconds: float | None = None,
        *,
        now_ns: int | None = None,
    ) -> list[str]:
        """Release and close any leases whose TTL or max_idle_seconds has expired."""
        validated_max_idle = (
            _validate_finite_float(max_idle_seconds, "max_idle_seconds", min_value=0.0)
            if max_idle_seconds is not None
            else None
        )
        current_ns = time.time_ns() if now_ns is None else int(now_ns)
        expired_ids: list[str] = []
        with self._lock:
            for seat_id, lease in list(self._leases.items()):
                effective_ttl = (
                    lease.ttl_seconds if lease.ttl_seconds is not None else validated_max_idle
                )
                if effective_ttl is None:
                    continue
                idle_seconds = (current_ns - lease.last_heartbeat_ns) / 1_000_000_000.0
                if idle_seconds >= effective_ttl:
                    expired_ids.append(seat_id)
        released: list[str] = []
        for seat_id in expired_ids:
            if self.release_seat(seat_id):
                released.append(seat_id)
        return released

    def release_all(self) -> int:
        """Safely close and release all active seats and leases."""
        with self._lock:
            seat_ids = list(self._seats.keys())
        released = 0
        for seat_id in seat_ids:
            if self.release_seat(seat_id):
                released += 1
        return released

    @contextmanager
    def lease(
        self,
        surface_kind: str,
        *,
        owner_id: str = "default",
        ttl_seconds: float | None = None,
        **kwargs: Any,
    ) -> Iterator[SeatSurface]:
        """Context manager guaranteeing seat release on normal exit or exception."""
        seat = self.acquire_lease(
            surface_kind,
            owner_id=owner_id,
            ttl_seconds=ttl_seconds,
            **kwargs,
        )
        try:
            yield seat
        finally:
            self.release_seat(seat.seat_id)

    def probe_system_headroom(self) -> SystemHeadroom:
        return probe_system_headroom()

    def verify_canon_isolation(
        self,
        *,
        seat: SeatSurface | None = None,
        event: HardwareInputEvent | dict[str, Any] | None = None,
        receipt: HardwareInputReceipt | None = None,
        commands: list[str] | tuple[str, ...] = (),
        config: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        leaked_handles: list[str] | tuple[str, ...] = (),
        leaked_processes: list[str] | tuple[str, ...] = (),
        lingering_displays: list[str] | tuple[str, ...] = (),
        focus_bleed: bool = False,
        desktop_1_bleed: bool = False,
        guard_state: str | None = None,
    ) -> dict[str, Any]:
        """Verify Canon Law 1 hardware-only dispatch and isolated teardown."""
        from fractalpus.ghost_hands.seat_runtime_canon_verifier import (
            verify_seat_runtime_canon,
        )

        report = verify_seat_runtime_canon(
            seat=seat,
            manager=self,
            event=event,
            receipt=receipt,
            commands=commands,
            config=config,
            metadata=metadata,
            leaked_handles=leaked_handles,
            leaked_processes=leaked_processes,
            lingering_displays=lingering_displays,
            focus_bleed=focus_bleed,
            desktop_1_bleed=desktop_1_bleed,
            guard_state=guard_state,
        )
        return report.to_dict()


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
    if normalized == "validate-hdesk-leases":
        from fractalpus.ghost_hands.native_hdesk_lease_bridge import (
            validate_hdesk_leases,
        )

        now_ms = int(kwargs.get("now_ms", 0))
        leases = list(kwargs.get("leases") or [])
        force_python = bool(kwargs.get("force_python", False))
        return validate_hdesk_leases(now_ms, leases, force_python=force_python)
    if normalized == "verify-canon":
        from fractalpus.ghost_hands.seat_runtime_canon_verifier import (
            verify_seat_runtime_canon,
        )

        report = verify_seat_runtime_canon(
            seat=kwargs.get("seat"),
            manager=kwargs.get("manager"),
            event=kwargs.get("event"),
            receipt=kwargs.get("receipt"),
            commands=kwargs.get("commands") or (),
            config=kwargs.get("config"),
            metadata=kwargs.get("metadata"),
            leaked_handles=kwargs.get("leaked_handles") or (),
            leaked_processes=kwargs.get("leaked_processes") or (),
            lingering_displays=kwargs.get("lingering_displays") or (),
            focus_bleed=bool(kwargs.get("focus_bleed", False)),
            desktop_1_bleed=bool(kwargs.get("desktop_1_bleed", False)),
            guard_state=kwargs.get("guard_state"),
        )
        return report.to_dict()
    return {
        "ok": False,
        "action": normalized,
        "error": (
            f"Unknown action '{action}'. "
            "Supported: probe, status, list-surfaces, validate-hdesk-leases, verify-canon."
        ),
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
    "build_win32_sendinput_structs",
    "dispatch_seat_runtime",
    "main",
    "probe_system_headroom",
    "read_win32_uia_tree_readonly",
]


if __name__ == "__main__":
    raise SystemExit(main())
