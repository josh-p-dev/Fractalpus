"""Cross-platform Python facade for the 3-tier Win32 DesktopMatrix and Ghost Hands input.

Provides typed immutable models, binary discovery, cross-OS capability probing,
fail-closed kill-switch and Tier-3 arming guards, and dual transport over either
the persistent ``daemon`` JSON-lines v1 RPC daemon or the ``ghost_hands_cli`` binary.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.daemon_client import DaemonClient, DaemonError
from fractalpus.ghost_hands.errors import (
    GhostHandsError,
    KillSwitchError,
    PermissionDeniedError,
)
from fractalpus.ghost_hands.win_hdesk_studio_bridge import (
    verify_zero_px_desktop1_invariance,
)
from fractalpus.ghost_hands.window_isolation_guard import (
    AtomicHumanInputYieldProbe,
    CanonLaw1ViolationError,  # noqa: F401
    Desktop1Snapshot,
    DesktopLeakError,
    FocusStealAuditResult,
    HumanInputYieldTelemetry,
    HumanTakeoverActiveError,
    detect_desktop1_leaks,
    enforce_canon_law_1_hardened,
)

_VALID_INPUT_MODES = frozenset({"window_message", "isolated_desktop", "foreground_copilot"})
_VALID_MOUSE_BUTTONS = frozenset({"left", "right", "middle"})
_OWNED_DEMO_TARGET = "owned-demo"
_MAX_DRAG_STEPS = 65_535  # Reason: Rust wire u16::MAX protocol bound; Expiry: review if Rust Drag steps widens beyond u16
_DEFAULT_KILL_SWITCH_RELATIVE_PATH = Path(".ops/ghost_hands_kill_switch")
_LEGACY_KILL_SWITCH_RELATIVE_PATH = Path(".ops/ghost_hands_kill_switch")
_DEFAULT_PROBE_TIMEOUT_SECONDS = 15
_DAEMON_RPC_VERSION = 1
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _subprocess_creation_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": _CREATE_NO_WINDOW}
    return {}


class DesktopTier(str, Enum):
    """Execution tier for desktop isolation and input routing."""

    ISOLATED_HDESK = "isolated_hdesk"
    WATCHABLE_OS_DESKTOP = "watchable_os_desktop"
    FOREGROUND_COPILOT = "foreground_copilot"


class InputActionKind(str, Enum):
    """Universal input action vocabulary shared with the Rust Ghost Hands crate."""

    MOVE = "move"
    LEFT_CLICK = "left_click"
    RIGHT_CLICK = "right_click"
    MIDDLE_CLICK = "middle_click"
    DOUBLE_CLICK = "double_click"
    DRAG = "drag"
    WHEEL_SCROLL = "scroll"
    KEY_PRESS = "key_press"
    KEY_DOWN = "key_down"
    KEY_UP = "key_up"
    MOUSE_DOWN = "mouse_down"
    MOUSE_UP = "mouse_up"
    KEY_CHORD = "key_chord"
    TYPE_UNICODE = "type_unicode"


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool, got {value!r}")
    return value


def _require_int(
    value: Any,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int (not bool), got {value!r}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value!r}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value!r}")
    return value


def _require_opt_int(value: Any, name: str, *, min_value: int | None = None) -> int | None:
    if value is None:
        return None
    return _require_int(value, name, min_value=min_value)


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value


def _require_opt_non_empty_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    return _require_non_empty_str(value, name)


def _require_mapping(data: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise ValueError(f"{name} must be a mapping, got {type(data).__name__}")
    return data


_USER_HOME_PATTERNS = (
    re.compile(r"[A-Za-z]:\\Users\\[^\\/:*?\"<>|\r\n]+", re.IGNORECASE),
    re.compile(r"[A-Za-z]:/Users/[^\\/:*?\"<>|\r\n]+", re.IGNORECASE),
    re.compile(r"/Users/[^/\\\r\n]+"),
    re.compile(r"/home/[^/\\\r\n]+"),
)
_USERPROFILE_TOKEN_RE = re.compile(r"%USERPROFILE%", re.IGNORECASE)

# Reason: "watchable_vd" alias remains until all v3.4.x callers migrate to "watchable_os_desktop"; Expiry: review at v3.6.0
_DESKTOP_TIER_ALIASES: dict[str, DesktopTier] = {
    "isolated_hdesk": DesktopTier.ISOLATED_HDESK,
    "isolated": DesktopTier.ISOLATED_HDESK,
    "hdesk": DesktopTier.ISOLATED_HDESK,
    "tier1": DesktopTier.ISOLATED_HDESK,
    "tier_1": DesktopTier.ISOLATED_HDESK,
    "tier-1": DesktopTier.ISOLATED_HDESK,
    "watchable_os_desktop": DesktopTier.WATCHABLE_OS_DESKTOP,
    "watchable_vd": DesktopTier.WATCHABLE_OS_DESKTOP,
    "watchable": DesktopTier.WATCHABLE_OS_DESKTOP,
    "tier2": DesktopTier.WATCHABLE_OS_DESKTOP,
    "tier_2": DesktopTier.WATCHABLE_OS_DESKTOP,
    "tier-2": DesktopTier.WATCHABLE_OS_DESKTOP,
    "foreground_copilot": DesktopTier.FOREGROUND_COPILOT,
    "foreground": DesktopTier.FOREGROUND_COPILOT,
    "copilot": DesktopTier.FOREGROUND_COPILOT,
    "tier3": DesktopTier.FOREGROUND_COPILOT,
    "tier_3": DesktopTier.FOREGROUND_COPILOT,
    "tier-3": DesktopTier.FOREGROUND_COPILOT,
}


def _redact_user_paths(text: str) -> str:
    if not text:
        return text
    redacted = text
    for raw_home in (os.environ.get("USERPROFILE", ""), os.path.expanduser("~")):
        home = raw_home.strip()
        if home and home != "/" and home != "~":
            redacted = redacted.replace(home, "<USER_HOME>")
            fwd = home.replace("\\", "/")
            if fwd != home:
                redacted = redacted.replace(fwd, "<USER_HOME>")
    redacted = _USERPROFILE_TOKEN_RE.sub("<USER_HOME>", redacted)
    for pattern in _USER_HOME_PATTERNS:
        redacted = pattern.sub("<USER_HOME>", redacted)
    return redacted


def normalize_desktop_tier(value: DesktopTier | str) -> DesktopTier:
    """Normalize a ``DesktopTier`` or alias string to its canonical enum value."""
    if isinstance(value, DesktopTier):
        return value
    if isinstance(value, str):
        key = value.strip().lower()
        tier = _DESKTOP_TIER_ALIASES.get(key)
        if tier is not None:
            return tier
    raise ValueError(f"unknown desktop tier: {value!r}")


def _coerce_desktop_tier(value: DesktopTier | str) -> DesktopTier:
    return normalize_desktop_tier(value)


_INPUT_ACTION_ALIASES: dict[str, InputActionKind] = {
    "type_text": InputActionKind.TYPE_UNICODE,
    "type": InputActionKind.TYPE_UNICODE,
    "input_text": InputActionKind.TYPE_UNICODE,
    "write": InputActionKind.TYPE_UNICODE,
    "type_unicode": InputActionKind.TYPE_UNICODE,
    "hotkey": InputActionKind.KEY_CHORD,
    "shortcut": InputActionKind.KEY_CHORD,
    "chord": InputActionKind.KEY_CHORD,
    "key_chord": InputActionKind.KEY_CHORD,
    "click": InputActionKind.LEFT_CLICK,
    "left_click": InputActionKind.LEFT_CLICK,
    "mouse_click": InputActionKind.LEFT_CLICK,
    "right_click": InputActionKind.RIGHT_CLICK,
    "context_click": InputActionKind.RIGHT_CLICK,
    "middle_click": InputActionKind.MIDDLE_CLICK,
    "double_click": InputActionKind.DOUBLE_CLICK,
    "dblclick": InputActionKind.DOUBLE_CLICK,
    "drag": InputActionKind.DRAG,
    "mouse_drag": InputActionKind.DRAG,
    "move": InputActionKind.MOVE,
    "mouse_move": InputActionKind.MOVE,
    "hover": InputActionKind.MOVE,
    "scroll": InputActionKind.WHEEL_SCROLL,
    "wheel_scroll": InputActionKind.WHEEL_SCROLL,
    "mouse_wheel": InputActionKind.WHEEL_SCROLL,
    "key_press": InputActionKind.KEY_PRESS,
    "press": InputActionKind.KEY_PRESS,
    "key": InputActionKind.KEY_PRESS,
    "key_down": InputActionKind.KEY_DOWN,
    "key_up": InputActionKind.KEY_UP,
    "mouse_down": InputActionKind.MOUSE_DOWN,
    "mouse_up": InputActionKind.MOUSE_UP,
}


def normalize_input_action_kind(value: InputActionKind | str) -> InputActionKind:
    """Normalize an ``InputActionKind`` or verb alias string to its canonical enum value."""
    if isinstance(value, InputActionKind):
        return value
    if isinstance(value, str):
        key = value.strip().lower()
        kind = _INPUT_ACTION_ALIASES.get(key)
        if kind is not None:
            return kind
        return InputActionKind(key)
    raise ValueError(f"action must be an InputActionKind or str, got {value!r}")


def _coerce_action_kind(value: InputActionKind | str) -> InputActionKind:
    return normalize_input_action_kind(value)


def _validate_hwnd(hwnd: Any, *, allow_owned_demo: bool = True) -> int | str:
    if isinstance(hwnd, bool):
        raise ValueError(f"hwnd must not be a bool, got {hwnd!r}")
    if isinstance(hwnd, int):
        if hwnd <= 0:
            raise ValueError(f"hwnd int must be > 0, got {hwnd!r}")
        return hwnd
    if isinstance(hwnd, str) and allow_owned_demo and hwnd == _OWNED_DEMO_TARGET:
        return hwnd
    if allow_owned_demo:
        raise ValueError(
            f"hwnd must be a positive int or {_OWNED_DEMO_TARGET!r}, got {hwnd!r}"
        )
    raise ValueError(f"hwnd must be a positive int, got {hwnd!r}")


def _validate_vk(vk: Any, name: str = "vk") -> int | str:
    if isinstance(vk, bool):
        raise ValueError(f"{name} must not be a bool, got {vk!r}")
    if isinstance(vk, int):
        if vk <= 0:
            raise ValueError(f"{name} int must be > 0, got {vk!r}")
        return vk
    if isinstance(vk, str) and vk.strip():
        return vk
    raise ValueError(f"{name} must be a positive int or non-empty str, got {vk!r}")


def _validate_modifiers(modifiers: Any) -> tuple[str | int, ...]:
    if not isinstance(modifiers, tuple):
        raise ValueError(f"modifiers must be a tuple, got {type(modifiers).__name__}")
    for idx, item in enumerate(modifiers):
        _validate_vk(item, name=f"modifiers[{idx}]")
    return modifiers


def _coerce_str_seq(value: Any, name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"{name} must be a sequence of strings, got {type(value).__name__}")
    out: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str):
            raise ValueError(f"{name}[{idx}] must be a str, got {item!r}")
        out.append(item)
    return tuple(out)


def _coerce_modifiers_seq(value: Any) -> tuple[str | int, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"modifiers must be a sequence, got {type(value).__name__}")
    return _validate_modifiers(tuple(value))


@dataclass(frozen=True)
class DesktopCapabilities:
    """Probed capabilities for the 3-tier DesktopMatrix runtime."""

    os: str
    windows_live: bool
    tier1_isolated_hdesk: bool
    tier2_watchable_os_desktop: bool
    tier3_foreground_copilot: bool
    uia_available: bool
    notes: tuple[str, ...] = ()
    ghost_hands_cli_path: str | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.os, "os")
        _require_bool(self.windows_live, "windows_live")
        _require_bool(self.tier1_isolated_hdesk, "tier1_isolated_hdesk")
        _require_bool(self.tier2_watchable_os_desktop, "tier2_watchable_os_desktop")
        _require_bool(self.tier3_foreground_copilot, "tier3_foreground_copilot")
        _require_bool(self.uia_available, "uia_available")
        if not isinstance(self.notes, tuple):
            raise ValueError(f"notes must be a tuple of strings, got {type(self.notes).__name__}")
        for idx, note in enumerate(self.notes):
            if not isinstance(note, str):
                raise ValueError(f"notes[{idx}] must be a str, got {note!r}")
        _require_opt_non_empty_str(self.ghost_hands_cli_path, "ghost_hands_cli_path")

    def to_dict(self) -> dict[str, Any]:
        return {
            "os": self.os,
            "windows_live": self.windows_live,
            "tier1_isolated_hdesk": self.tier1_isolated_hdesk,
            "tier2_watchable_os_desktop": self.tier2_watchable_os_desktop,
            "tier3_foreground_copilot": self.tier3_foreground_copilot,
            "uia_available": self.uia_available,
            "notes": list(self.notes),
            "ghost_hands_cli_path": self.ghost_hands_cli_path,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DesktopCapabilities:
        mapping = _require_mapping(data, "DesktopCapabilities")
        raw_notes = mapping.get("notes", ())
        notes = _coerce_str_seq(raw_notes, "notes")
        return cls(
            os=_require_non_empty_str(mapping["os"], "os"),
            windows_live=_require_bool(mapping["windows_live"], "windows_live"),
            tier1_isolated_hdesk=_require_bool(
                mapping["tier1_isolated_hdesk"], "tier1_isolated_hdesk"
            ),
            tier2_watchable_os_desktop=_require_bool(
                mapping["tier2_watchable_os_desktop"], "tier2_watchable_os_desktop"
            ),
            tier3_foreground_copilot=_require_bool(
                mapping["tier3_foreground_copilot"], "tier3_foreground_copilot"
            ),
            uia_available=_require_bool(mapping["uia_available"], "uia_available"),
            notes=notes,
            ghost_hands_cli_path=mapping.get("ghost_hands_cli_path"),
        )


@dataclass(frozen=True)
class DesktopLease:
    """Lease handle describing an isolated or scoped desktop instance."""

    desktop_name: str
    tier: DesktopTier = DesktopTier.ISOLATED_HDESK
    lease_id: str = ""
    reason: str = ""
    ttl_ms: int = 60_000
    expires_at_ms: int | None = None
    dry_run: bool = False

    def __post_init__(self) -> None:
        _require_non_empty_str(self.desktop_name, "desktop_name")
        object.__setattr__(self, "tier", normalize_desktop_tier(self.tier))
        if not isinstance(self.lease_id, str):
            raise ValueError(f"lease_id must be a str, got {self.lease_id!r}")
        if not isinstance(self.reason, str):
            raise ValueError(f"reason must be a str, got {self.reason!r}")
        _require_int(self.ttl_ms, "ttl_ms", min_value=1)
        _require_opt_int(self.expires_at_ms, "expires_at_ms", min_value=0)
        _require_bool(self.dry_run, "dry_run")

    def to_dict(self) -> dict[str, Any]:
        return {
            "desktop_name": self.desktop_name,
            "tier": self.tier.value,
            "lease_id": self.lease_id,
            "reason": self.reason,
            "ttl_ms": self.ttl_ms,
            "expires_at_ms": self.expires_at_ms,
            "dry_run": self.dry_run,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DesktopLease:
        mapping = _require_mapping(data, "DesktopLease")
        return cls(
            desktop_name=_require_non_empty_str(mapping["desktop_name"], "desktop_name"),
            tier=_coerce_desktop_tier(mapping.get("tier", DesktopTier.ISOLATED_HDESK)),
            lease_id=str(mapping.get("lease_id", "")),
            reason=str(mapping.get("reason", "")),
            ttl_ms=_require_int(mapping.get("ttl_ms", 60_000), "ttl_ms", min_value=1),
            expires_at_ms=_require_opt_int(
                mapping.get("expires_at_ms"), "expires_at_ms", min_value=0
            ),
            dry_run=_require_bool(mapping.get("dry_run", False), "dry_run"),
        )


@dataclass(frozen=True)
class DesktopWindow:
    """Metadata for a top-level window enumerated inside a desktop."""

    hwnd: int
    pid: int
    title: str
    class_name: str
    visible: bool
    bounds: dict[str, int]

    def __post_init__(self) -> None:
        _require_int(self.hwnd, "hwnd", min_value=0)
        _require_int(self.pid, "pid", min_value=0)
        if not isinstance(self.title, str):
            raise ValueError(f"title must be a str, got {self.title!r}")
        if not isinstance(self.class_name, str):
            raise ValueError(f"class_name must be a str, got {self.class_name!r}")
        _require_bool(self.visible, "visible")
        if not isinstance(self.bounds, dict):
            raise ValueError(f"bounds must be a dict, got {type(self.bounds).__name__}")
        for key, val in self.bounds.items():
            if not isinstance(key, str):
                raise ValueError(f"bounds key must be a str, got {key!r}")
            _require_int(val, f"bounds[{key!r}]")

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "title": self.title,
            "class_name": self.class_name,
            "visible": self.visible,
            "bounds": dict(self.bounds),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DesktopWindow:
        mapping = _require_mapping(data, "DesktopWindow")
        raw_bounds = _require_mapping(mapping["bounds"], "bounds")
        bounds = {
            str(key): _require_int(val, f"bounds[{key!r}]")
            for key, val in raw_bounds.items()
        }
        return cls(
            hwnd=_require_int(mapping["hwnd"], "hwnd", min_value=0),
            pid=_require_int(mapping["pid"], "pid", min_value=0),
            title=str(mapping["title"]),
            class_name=str(mapping["class_name"]),
            visible=_require_bool(mapping["visible"], "visible"),
            bounds=bounds,
        )


@dataclass(frozen=True)
class DesktopCapture:
    """Summary of an HWND-scoped window capture inside a desktop."""

    hwnd: int
    width: int
    height: int
    pixel_hash: str
    byte_len: int
    backend: str
    non_zero_pixels: int = 0
    non_black_rgb_pixels: int | None = None
    output_png_path: str | None = None

    def __post_init__(self) -> None:
        _require_int(self.hwnd, "hwnd", min_value=0)
        _require_int(self.width, "width", min_value=0)
        _require_int(self.height, "height", min_value=0)
        if not isinstance(self.pixel_hash, str):
            raise ValueError(f"pixel_hash must be a str, got {self.pixel_hash!r}")
        _require_int(self.byte_len, "byte_len", min_value=0)
        _require_non_empty_str(self.backend, "backend")
        _require_int(self.non_zero_pixels, "non_zero_pixels", min_value=0)
        _require_opt_int(self.non_black_rgb_pixels, "non_black_rgb_pixels", min_value=0)
        _require_opt_non_empty_str(self.output_png_path, "output_png_path")

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "width": self.width,
            "height": self.height,
            "pixel_hash": self.pixel_hash,
            "byte_len": self.byte_len,
            "backend": self.backend,
            "non_zero_pixels": self.non_zero_pixels,
            "non_black_rgb_pixels": self.non_black_rgb_pixels,
            "output_png_path": self.output_png_path,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DesktopCapture:
        mapping = _require_mapping(data, "DesktopCapture")
        return cls(
            hwnd=_require_int(mapping["hwnd"], "hwnd", min_value=0),
            width=_require_int(mapping["width"], "width", min_value=0),
            height=_require_int(mapping["height"], "height", min_value=0),
            pixel_hash=str(mapping["pixel_hash"]),
            byte_len=_require_int(mapping["byte_len"], "byte_len", min_value=0),
            backend=_require_non_empty_str(mapping["backend"], "backend"),
            non_zero_pixels=_require_int(
                mapping.get("non_zero_pixels", 0), "non_zero_pixels", min_value=0
            ),
            non_black_rgb_pixels=_require_opt_int(
                mapping.get("non_black_rgb_pixels"),
                "non_black_rgb_pixels",
                min_value=0,
            ),
            output_png_path=_require_opt_non_empty_str(
                mapping.get("output_png_path"), "output_png_path"
            ),
        )


@dataclass(frozen=True)
class WatchableDesktopStatus:
    """Status returned by Tier-2 ``IVirtualDesktopManager`` inspection."""

    supported: bool
    available_via: str
    window_desktop_guid: str | None = None
    on_current_desktop: bool = False
    watch_shortcut_forward: str = "Win+Ctrl+Right"
    watch_shortcut_back: str = "Win+Ctrl+Left"
    note: str | None = None

    def __post_init__(self) -> None:
        _require_bool(self.supported, "supported")
        if not isinstance(self.available_via, str):
            raise ValueError(f"available_via must be a str, got {self.available_via!r}")
        if self.window_desktop_guid is not None and not isinstance(
            self.window_desktop_guid, str
        ):
            raise ValueError(
                f"window_desktop_guid must be a str or None, got {self.window_desktop_guid!r}"
            )
        _require_bool(self.on_current_desktop, "on_current_desktop")
        if not isinstance(self.watch_shortcut_forward, str):
            raise ValueError(
                f"watch_shortcut_forward must be a str, got {self.watch_shortcut_forward!r}"
            )
        if not isinstance(self.watch_shortcut_back, str):
            raise ValueError(
                f"watch_shortcut_back must be a str, got {self.watch_shortcut_back!r}"
            )
        if self.note is not None and not isinstance(self.note, str):
            raise ValueError(f"note must be a str or None, got {self.note!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "supported": self.supported,
            "available_via": self.available_via,
            "window_desktop_guid": self.window_desktop_guid,
            "on_current_desktop": self.on_current_desktop,
            "watch_shortcut_forward": self.watch_shortcut_forward,
            "watch_shortcut_back": self.watch_shortcut_back,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WatchableDesktopStatus:
        mapping = _require_mapping(data, "WatchableDesktopStatus")
        return cls(
            supported=_require_bool(mapping["supported"], "supported"),
            available_via=str(mapping["available_via"]),
            window_desktop_guid=mapping.get("window_desktop_guid"),
            on_current_desktop=_require_bool(
                mapping.get("on_current_desktop", False), "on_current_desktop"
            ),
            watch_shortcut_forward=str(
                mapping.get("watch_shortcut_forward", "Win+Ctrl+Right")
            ),
            watch_shortcut_back=str(mapping.get("watch_shortcut_back", "Win+Ctrl+Left")),
            note=mapping.get("note"),
        )


@dataclass(frozen=True)
class UiaElement:
    """Bounded summary entry from a UI Automation or child-window probe."""

    name: str
    automation_id: str
    control_type: str
    hwnd: int

    def __post_init__(self) -> None:
        if not isinstance(self.name, str):
            raise ValueError(f"name must be a str, got {self.name!r}")
        if not isinstance(self.automation_id, str):
            raise ValueError(f"automation_id must be a str, got {self.automation_id!r}")
        if not isinstance(self.control_type, str):
            raise ValueError(f"control_type must be a str, got {self.control_type!r}")
        _require_int(self.hwnd, "hwnd", min_value=0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "automation_id": self.automation_id,
            "control_type": self.control_type,
            "hwnd": self.hwnd,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UiaElement:
        mapping = _require_mapping(data, "UiaElement")
        return cls(
            name=str(mapping["name"]),
            automation_id=str(mapping["automation_id"]),
            control_type=str(mapping["control_type"]),
            hwnd=_require_int(mapping["hwnd"], "hwnd", min_value=0),
        )


@dataclass(frozen=True)
class InputActionSpec:
    """Validated specification for a single universal input action."""

    action: InputActionKind
    hwnd: int | str
    tier: DesktopTier = DesktopTier.ISOLATED_HDESK
    mode: str | None = None
    desktop_name: str | None = None
    x: int | None = None
    y: int | None = None
    to_x: int | None = None
    to_y: int | None = None
    steps: int | None = None
    delta_x: int | None = None
    delta_y: int | None = None
    vk: int | str | None = None
    modifiers: tuple[str | int, ...] = ()
    text: str | None = None
    button: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.action, InputActionKind):
            raise ValueError(f"action must be an InputActionKind, got {self.action!r}")
        object.__setattr__(self, "tier", normalize_desktop_tier(self.tier))
        _validate_hwnd(self.hwnd, allow_owned_demo=True)

        if self.mode is not None and (
            not isinstance(self.mode, str) or self.mode not in _VALID_INPUT_MODES
        ):
            raise ValueError(
                f"mode must be one of {sorted(_VALID_INPUT_MODES)}, got {self.mode!r}"
            )
        _require_opt_non_empty_str(self.desktop_name, "desktop_name")

        if self.button is not None and (
            not isinstance(self.button, str) or self.button not in _VALID_MOUSE_BUTTONS
        ):
            raise ValueError(
                f"button must be one of {sorted(_VALID_MOUSE_BUTTONS)}, got {self.button!r}"
            )

        if self.steps is not None:
            _require_int(self.steps, "steps", min_value=1, max_value=_MAX_DRAG_STEPS)

        _require_opt_int(self.x, "x")
        _require_opt_int(self.y, "y")
        _require_opt_int(self.to_x, "to_x")
        _require_opt_int(self.to_y, "to_y")
        _require_opt_int(self.delta_x, "delta_x")
        _require_opt_int(self.delta_y, "delta_y")
        _validate_modifiers(self.modifiers)

        if self.action in {
            InputActionKind.MOVE,
            InputActionKind.LEFT_CLICK,
            InputActionKind.RIGHT_CLICK,
            InputActionKind.MIDDLE_CLICK,
            InputActionKind.DOUBLE_CLICK,
            InputActionKind.MOUSE_DOWN,
            InputActionKind.MOUSE_UP,
        }:
            if self.x is None or self.y is None:
                raise ValueError(f"{self.action.value} requires both x and y coordinates")
        elif self.action == InputActionKind.DRAG:
            if (
                self.x is None
                or self.y is None
                or self.to_x is None
                or self.to_y is None
            ):
                raise ValueError("drag requires x, y, to_x, and to_y coordinates")
        elif self.action == InputActionKind.WHEEL_SCROLL:
            if self.delta_x is None and self.delta_y is None:
                raise ValueError("scroll requires delta_x or delta_y")
        elif self.action in {
            InputActionKind.KEY_PRESS,
            InputActionKind.KEY_DOWN,
            InputActionKind.KEY_UP,
        }:
            _validate_vk(self.vk, name="vk")
        elif self.action == InputActionKind.KEY_CHORD:
            _validate_vk(self.vk, name="vk")
            if not self.modifiers:
                raise ValueError("key_chord requires non-empty modifiers")
        elif self.action == InputActionKind.TYPE_UNICODE:
            if not isinstance(self.text, str) or len(self.text) == 0:
                raise ValueError("type_unicode requires a non-empty text string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "hwnd": self.hwnd,
            "tier": self.tier.value,
            "mode": self.mode,
            "desktop_name": self.desktop_name,
            "x": self.x,
            "y": self.y,
            "to_x": self.to_x,
            "to_y": self.to_y,
            "steps": self.steps,
            "delta_x": self.delta_x,
            "delta_y": self.delta_y,
            "vk": self.vk,
            "modifiers": list(self.modifiers),
            "text": self.text,
            "button": self.button,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InputActionSpec:
        mapping = _require_mapping(data, "InputActionSpec")
        return cls(
            action=_coerce_action_kind(mapping["action"]),
            hwnd=mapping["hwnd"],
            tier=_coerce_desktop_tier(mapping.get("tier", DesktopTier.ISOLATED_HDESK)),
            mode=mapping.get("mode"),
            desktop_name=mapping.get("desktop_name"),
            x=mapping.get("x"),
            y=mapping.get("y"),
            to_x=mapping.get("to_x"),
            to_y=mapping.get("to_y"),
            steps=mapping.get("steps"),
            delta_x=mapping.get("delta_x"),
            delta_y=mapping.get("delta_y"),
            vk=mapping.get("vk"),
            modifiers=_coerce_modifiers_seq(mapping.get("modifiers", ())),
            text=mapping.get("text"),
            button=mapping.get("button"),
        )


@dataclass(frozen=True)
class DesktopActionReceipt:
    """Execution receipt returned after dispatching an input action."""

    ok: bool
    action: str
    mode: str
    hwnd: int | str
    dispatched: bool
    preempted: bool = False
    abstained: bool = False
    encoded_messages: int | None = None
    dry_run: bool = False
    tier: str | None = None

    def __post_init__(self) -> None:
        _require_bool(self.ok, "ok")
        _require_non_empty_str(self.action, "action")
        _require_non_empty_str(self.mode, "mode")
        _validate_hwnd(self.hwnd, allow_owned_demo=True)
        _require_bool(self.dispatched, "dispatched")
        _require_bool(self.preempted, "preempted")
        _require_bool(self.abstained, "abstained")
        _require_opt_int(self.encoded_messages, "encoded_messages", min_value=0)
        _require_bool(self.dry_run, "dry_run")
        _require_opt_non_empty_str(self.tier, "tier")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "action": self.action,
            "mode": self.mode,
            "hwnd": self.hwnd,
            "dispatched": self.dispatched,
            "preempted": self.preempted,
            "abstained": self.abstained,
            "encoded_messages": self.encoded_messages,
            "dry_run": self.dry_run,
            "tier": self.tier,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DesktopActionReceipt:
        mapping = _require_mapping(data, "DesktopActionReceipt")
        return cls(
            ok=_require_bool(mapping["ok"], "ok"),
            action=_require_non_empty_str(mapping["action"], "action"),
            mode=_require_non_empty_str(mapping["mode"], "mode"),
            hwnd=mapping["hwnd"],
            dispatched=_require_bool(mapping["dispatched"], "dispatched"),
            preempted=_require_bool(mapping.get("preempted", False), "preempted"),
            abstained=_require_bool(mapping.get("abstained", False), "abstained"),
            encoded_messages=_require_opt_int(
                mapping.get("encoded_messages"), "encoded_messages", min_value=0
            ),
            dry_run=_require_bool(mapping.get("dry_run", False), "dry_run"),
            tier=mapping.get("tier"),
        )


_CLI_CANDIDATE_FILENAMES: tuple[str, ...] = (
    "ghost-hands-cli.exe",
    "ghost-hands-cli",
    "ghost_hands_cli.exe",
    "ghost_hands_cli",
)
_DAEMON_CANDIDATE_FILENAMES: tuple[str, ...] = (
    "ghost-handsd.exe",
    "ghost-handsd",
    "ghost-hands-daemon.exe",
    "daemon",
)
_BINARY_WINDOWS_LIVE_CACHE: dict[tuple[str, int, int], bool] = {}


def clear_binary_probe_cache() -> None:
    """Clear the cached ``windows_live`` binary capability probe results."""
    _BINARY_WINDOWS_LIVE_CACHE.clear()


def _binary_env_var_names(name: str) -> tuple[str, ...]:
    base = name[:-4] if name.lower().endswith(".exe") else name
    if base in {"ghost-hands-cli", "ghost_hands_cli"}:
        return (
            "FRACTALPUS_GHOST_HANDS_CLI_PATH",
            "FRACTALPUS_GHOST_HANDS_BIN",
            "FRACTALPUS_GHOST_HANDS_CLI_PATH",
            "FRACTALPUS_GHOST_HANDS_BIN",
        )
    if base in {"ghost-handsd", "daemon"}:
        return ("FRACTALPUS_GHOST_HANDSD_PATH", "FRACTALPUS_DAEMON_PATH")
    return (f"FRACTALPUS_{base.upper()}_PATH",)


def _candidate_filenames(name: str) -> tuple[str, ...]:
    base = name[:-4] if name.lower().endswith(".exe") else name
    if base in {"ghost_hands_cli", "ghost-hands-cli"}:
        return _CLI_CANDIDATE_FILENAMES
    if base in {"daemon", "ghost-handsd"}:
        return _DAEMON_CANDIDATE_FILENAMES
    if name.lower().endswith(".exe"):
        return (name,)
    return (name, f"{name}.exe")


def _probe_binary_windows_live(path: Path, *, timeout: float = 5.0) -> bool:
    """Probe whether a Ghost Hands CLI or daemon binary reports ``windows_live == True``."""
    target = Path(path)
    if not target.is_file():
        return False

    try:
        resolved = target.resolve()
    except OSError:
        resolved = target

    try:
        stat_result = target.stat()
    except OSError:
        return False

    cache_key = (str(resolved), stat_result.st_mtime_ns, stat_result.st_size)
    cached = _BINARY_WINDOWS_LIVE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    stem_lower = target.stem.lower()
    if stem_lower in {"ghost-handsd", "daemon"}:
        result = False
        for sibling_name in _CLI_CANDIDATE_FILENAMES:
            sibling = target.parent / sibling_name
            if sibling.is_file():
                result = _probe_binary_windows_live(sibling, timeout=timeout)
                break
        _BINARY_WINDOWS_LIVE_CACHE[cache_key] = result
        return result

    result = False
    try:
        proc = subprocess.run(
            [str(target), "desktop-matrix", "capabilities", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **_subprocess_creation_kwargs(),
        )
        if proc.returncode == 0:
            data = json.loads(proc.stdout)
            result = isinstance(data, Mapping) and (data.get("windows_live") is True)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError, TypeError):
        result = False

    _BINARY_WINDOWS_LIVE_CACHE[cache_key] = result
    return result


def _cargo_target_roots(root: Path) -> list[Path]:
    target_roots: list[Path] = []
    cargo_target_dir = os.environ.get("CARGO_TARGET_DIR")
    if cargo_target_dir:
        target_roots.append(Path(cargo_target_dir))
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        target_roots.append(Path(local_app_data) / "fractalpus-cargo-target")
    target_roots.append(root / "crates" / "fractalpus-ghost_hands" / "target")
    return target_roots


def _select_cargo_candidate(
    profile: str,
    filenames: tuple[str, ...],
    root: Path,
    *,
    prefer_freshest: bool,
) -> Path | None:
    target_roots = _cargo_target_roots(root)

    seen: set[Path] = set()
    existing: list[tuple[int, int, Path]] = []
    order = 0
    for target_root in target_roots:
        profile_dir = target_root / profile
        for filename in filenames:
            candidate = profile_dir / filename
            if not candidate.is_file():
                continue
            try:
                resolved = candidate.resolve()
            except OSError:
                resolved = candidate
            if resolved in seen:
                continue
            seen.add(resolved)
            try:
                mtime_ns = candidate.stat().st_mtime_ns
            except OSError:
                mtime_ns = 0
            existing.append((mtime_ns, -order, candidate))
            order += 1

    if not existing:
        return None
    if not prefer_freshest:
        return existing[0][2]
    existing.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return existing[0][2]


def find_ghost_hands_binary(
    name: str = "ghost_hands_cli",
    *,
    explicit_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_freshest: bool = True,
    prefer_windows_live: bool = True,
) -> Path | None:
    """Locate a compiled ``ghost_hands_cli`` or ``daemon`` binary across standard paths."""
    _require_non_empty_str(name, "name")
    if "/" in name or "\\" in name:
        raise ValueError(f"binary name must not contain path separators, got {name!r}")

    if explicit_path is not None:
        candidate = Path(explicit_path)
        if candidate.is_file():
            return candidate

    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
    filenames = _candidate_filenames(name)
    target_roots = _cargo_target_roots(root)
    local_app_data = os.environ.get("LOCALAPPDATA")

    seen: set[Path] = set()
    candidates: list[tuple[int, int, int, Path]] = []
    order = 0

    def _add_candidate(candidate: Path, priority: int) -> None:
        nonlocal order
        if not candidate.is_file():
            return
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved in seen:
            return
        seen.add(resolved)
        try:
            mtime_ns = candidate.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        candidates.append((priority, mtime_ns, order, candidate))
        order += 1

    # Priority 0: explicit environment variable overrides
    for env_var in _binary_env_var_names(name):
        env_val = os.environ.get(env_var)
        if env_val:
            _add_candidate(Path(env_val), 0)

    # Priority 1: cargo release targets and %LOCALAPPDATA%\fractalpus\bin
    for target_root in target_roots:
        profile_dir = target_root / "release"
        for filename in filenames:
            _add_candidate(profile_dir / filename, 1)

    if local_app_data:
        install_dir = Path(local_app_data) / "fractalpus" / "bin"
        for filename in filenames:
            _add_candidate(install_dir / filename, 1)

    # Priority 2: cargo debug targets
    for target_root in target_roots:
        profile_dir = target_root / "debug"
        for filename in filenames:
            _add_candidate(profile_dir / filename, 2)

    # Priority 3: PATH lookup
    for filename in filenames:
        found = shutil.which(filename)
        if found:
            _add_candidate(Path(found), 3)

    if not candidates:
        return None

    probe_live = sys.platform == "win32" and prefer_windows_live
    scored: list[tuple[int, int, int, int, Path]] = []
    for priority, mtime_ns, cand_order, candidate in candidates:
        is_live = _probe_binary_windows_live(candidate) if probe_live else False
        live_rank = 0 if is_live else 1
        freshness_rank = -mtime_ns if (prefer_freshest and priority in {1, 2}) else 0
        scored.append((live_rank, priority, freshness_rank, cand_order, candidate))

    scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return scored[0][4]


def discover_ghost_hands_cli(
    *,
    explicit_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_freshest: bool = True,
    prefer_windows_live: bool = True,
) -> Path | None:
    """Discover the best available ``ghost-hands-cli`` / ``ghost_hands_cli`` binary."""
    return find_ghost_hands_binary(
        "ghost_hands_cli",
        explicit_path=explicit_path,
        repo_root=repo_root,
        prefer_freshest=prefer_freshest,
        prefer_windows_live=prefer_windows_live,
    )


def discover_daemon(
    *,
    explicit_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    prefer_freshest: bool = True,
    prefer_windows_live: bool = True,
) -> Path | None:
    """Discover the best available ``ghost-handsd`` / ``daemon`` daemon binary."""
    return find_ghost_hands_binary(
        "daemon",
        explicit_path=explicit_path,
        repo_root=repo_root,
        prefer_freshest=prefer_freshest,
        prefer_windows_live=prefer_windows_live,
    )


def compute_binary_sha256(path: str | Path) -> str:
    """Compute the lowercase hex SHA-256 digest of a binary file."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(
            _redact_user_paths(f"binary not found or not a file: {target}")
        )
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        while True:
            chunk = handle.read(65_536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


@dataclass(frozen=True)
class BinaryVerificationReceipt:
    """Integrity and version probe receipt for a ``ghost_hands_cli`` or ``daemon`` binary."""

    path: str
    ok: bool
    sha256: str | None = None
    version_output: str | None = None
    binary_name: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "ok": self.ok,
            "sha256": self.sha256,
            "version_output": self.version_output,
            "binary_name": self.binary_name,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BinaryVerificationReceipt:
        mapping = _require_mapping(data, "BinaryVerificationReceipt")
        return cls(
            path=_require_non_empty_str(mapping["path"], "path"),
            ok=_require_bool(mapping["ok"], "ok"),
            sha256=mapping.get("sha256"),
            version_output=mapping.get("version_output"),
            binary_name=mapping.get("binary_name"),
            error=mapping.get("error"),
        )


def verify_ghost_hands_binary(
    path: str | Path,
    *,
    expected_sha256: str | None = None,
    probe_version: bool = True,
    timeout: float = 5.0,
) -> BinaryVerificationReceipt:
    """Verify a Ghost Hands binary's existence, optional SHA-256 digest, and ``--version``."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError(f"timeout must be a positive number (not bool), got {timeout!r}")

    target = Path(path)
    if not target.is_file():
        return BinaryVerificationReceipt(
            path=str(target),
            ok=False,
            binary_name=target.stem or None,
            error=_redact_user_paths(f"binary not found or not a file: {target}"),
        )

    sha256 = compute_binary_sha256(target)
    if expected_sha256 is not None and sha256.lower() != expected_sha256.strip().lower():
        return BinaryVerificationReceipt(
            path=str(target),
            ok=False,
            sha256=sha256,
            binary_name=target.stem,
            error=_redact_user_paths(
                f"SHA-256 mismatch for {target}: expected {expected_sha256.strip().lower()}, got {sha256}"
            ),
        )

    out_redacted: str | None = None
    if probe_version:
        try:
            proc = subprocess.run(
                [str(target), "--version"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                **_subprocess_creation_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return BinaryVerificationReceipt(
                path=str(target),
                ok=False,
                sha256=sha256,
                binary_name=target.stem,
                error=_redact_user_paths(f"failed to run --version for {target}: {exc}"),
            )

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            detail = stderr or stdout
            suffix = f": {detail}" if detail else ""
            return BinaryVerificationReceipt(
                path=str(target),
                ok=False,
                sha256=sha256,
                binary_name=target.stem,
                error=_redact_user_paths(
                    f"--version exited with code {proc.returncode} for {target}{suffix}"
                ),
            )
        if not stdout or target.stem.lower() not in stdout.lower():
            return BinaryVerificationReceipt(
                path=str(target),
                ok=False,
                sha256=sha256,
                version_output=_redact_user_paths(stdout) if stdout else None,
                binary_name=target.stem,
                error=_redact_user_paths(
                    f"--version output did not contain binary name {target.stem!r}"
                ),
            )
        out_redacted = _redact_user_paths(stdout)

    return BinaryVerificationReceipt(
        path=str(target),
        ok=True,
        sha256=sha256,
        version_output=out_redacted,
        binary_name=target.stem,
    )


def _emit_ghost_hands_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.desktop_matrix"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _degraded_capabilities(
    plat: str,
    note: str,
    *,
    ghost_hands_cli_path: str | None = None,
) -> DesktopCapabilities:
    return DesktopCapabilities(
        os=plat,
        windows_live=False,
        tier1_isolated_hdesk=False,
        tier2_watchable_os_desktop=False,
        tier3_foreground_copilot=False,
        uia_available=False,
        notes=(_redact_user_paths(note),),
        ghost_hands_cli_path=ghost_hands_cli_path,
    )


def detect_desktop_capabilities(
    *,
    ghost_hands_cli_path: str | Path | None = None,
    platform_name: str | None = None,
    kill_switch_path: str | Path | None = None,
    transport_runner: Callable[[Sequence[str]], dict[str, Any]] | None = None,
) -> DesktopCapabilities:
    """Probe DesktopMatrix capabilities cleanly on both Windows and non-Windows."""
    plat = sys.platform if platform_name is None else platform_name
    _require_non_empty_str(plat, "platform_name")

    def _finish(caps: DesktopCapabilities) -> DesktopCapabilities:
        _emit_ghost_hands_decision_effect(
            action="detect_desktop_capabilities",
            consumer_id="ghost_hands.desktop_matrix.capabilities_consumer",
            activation_mechanism="fractalpus/ghost_hands/desktop_matrix.py:detect_desktop_capabilities",
            before=f"platform:{plat}",
            after=f"windows_live:{caps.windows_live},t1:{caps.tier1_isolated_hdesk}",
            receipt_id=f"caps:{plat}:{caps.windows_live}",
            effective=bool(caps.windows_live),
        )
        return caps

    if plat != "win32":
        return _finish(
            _degraded_capabilities(
                plat,
                f"Non-Windows platform ({plat}): Win32 DesktopMatrix tiers unavailable.",
            )
        )

    resolved_cli = find_ghost_hands_binary("ghost_hands_cli", explicit_path=ghost_hands_cli_path)
    if transport_runner is not None:
        cli_str = (
            str(resolved_cli)
            if resolved_cli is not None
            else (str(ghost_hands_cli_path) if ghost_hands_cli_path is not None else "ghost_hands_cli")
        )
        cmd = [cli_str, "desktop-matrix", "capabilities", "--json"]
        if kill_switch_path is not None:
            cmd.extend(["--kill-switch-path", str(kill_switch_path)])
        try:
            data = transport_runner(cmd)
            parsed = DesktopCapabilities.from_dict(data)
        except (GhostHandsError, OSError, ValueError, TypeError, KeyError) as exc:
            return _finish(
                _degraded_capabilities(
                    plat,
                    f"Failed to probe DesktopMatrix capabilities: {exc}",
                    ghost_hands_cli_path=str(resolved_cli) if resolved_cli is not None else None,
                )
            )
        if parsed.ghost_hands_cli_path is None:
            preserved = (
                str(resolved_cli)
                if resolved_cli is not None
                else (str(ghost_hands_cli_path) if ghost_hands_cli_path is not None else None)
            )
            return _finish(
                DesktopCapabilities(
                    os=parsed.os,
                    windows_live=parsed.windows_live,
                    tier1_isolated_hdesk=parsed.tier1_isolated_hdesk,
                    tier2_watchable_os_desktop=parsed.tier2_watchable_os_desktop,
                    tier3_foreground_copilot=parsed.tier3_foreground_copilot,
                    uia_available=parsed.uia_available,
                    notes=parsed.notes,
                    ghost_hands_cli_path=preserved,
                )
            )
        return _finish(parsed)

    if resolved_cli is None:
        return _finish(
            _degraded_capabilities(
                plat,
                "ghost_hands_cli binary not found; Win32 DesktopMatrix capabilities unavailable.",
            )
        )

    cmd = [str(resolved_cli), "desktop-matrix", "capabilities", "--json"]
    if kill_switch_path is not None:
        cmd.extend(["--kill-switch-path", str(kill_switch_path)])

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_DEFAULT_PROBE_TIMEOUT_SECONDS,
            check=False,
            **_subprocess_creation_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _finish(
            _degraded_capabilities(
                plat,
                f"Failed to execute ghost_hands_cli capability probe: {exc}",
                ghost_hands_cli_path=str(resolved_cli),
            )
        )

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        return _finish(
            _degraded_capabilities(
                plat,
                f"ghost_hands_cli capabilities exited with code {proc.returncode}{suffix}",
                ghost_hands_cli_path=str(resolved_cli),
            )
        )

    try:
        payload = json.loads(proc.stdout)
        parsed = DesktopCapabilities.from_dict(payload)
    except (json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
        return _finish(
            _degraded_capabilities(
                plat,
                f"Invalid JSON from ghost_hands_cli capabilities probe: {exc}",
                ghost_hands_cli_path=str(resolved_cli),
            )
        )

    if parsed.ghost_hands_cli_path is None:
        return _finish(
            DesktopCapabilities(
                os=parsed.os,
                windows_live=parsed.windows_live,
                tier1_isolated_hdesk=parsed.tier1_isolated_hdesk,
                tier2_watchable_os_desktop=parsed.tier2_watchable_os_desktop,
                tier3_foreground_copilot=parsed.tier3_foreground_copilot,
                uia_available=parsed.uia_available,
                notes=parsed.notes,
                ghost_hands_cli_path=str(resolved_cli),
            )
        )
    return _finish(parsed)


def _map_daemon_error(op: str, error_text: str) -> GhostHandsError:
    redacted = _redact_user_paths(error_text)
    lowered = redacted.lower()
    if "kill_switch" in lowered or "kill switch" in lowered:
        return KillSwitchError(redacted, details={"op": op})
    if any(
        token in lowered
        for token in (
            "foreground_copilot_not_armed",
            "not_armed",
            "unarmed",
            "permission",
            "denied",
        )
    ):
        return PermissionDeniedError(redacted, details={"op": op})
    return GhostHandsError(redacted, details={"op": op})


def _resolve_kill_switch_path(kill_switch_path: str | Path | None) -> Path:
    if kill_switch_path is not None:
        return Path(kill_switch_path)
    env_path = os.environ.get("FRACTALPUS_GHOST_HANDS_KILL_SWITCH") or os.environ.get("FRACTALPUS_GHOST_HANDS_KILL_SWITCH")
    if env_path:
        return Path(env_path)
    return _DEFAULT_KILL_SWITCH_RELATIVE_PATH


class DesktopMatrix:
    """Context-managed facade for isolated desktops, watchable desktops, and input."""

    def __init__(
        self,
        *,
        ghost_hands_cli_path: str | Path | None = None,
        daemon_host: str | None = None,
        daemon_port: int | None = None,
        daemon_pipe_path: str | None = None,
        daemon_client: DaemonClient | None = None,
        kill_switch_path: str | Path | None = None,
        transport_runner: Callable[[Sequence[str]], dict[str, Any]] | None = None,
        timeout: float = 30.0,
        platform_name: str | None = None,
        repo_root: str | Path | None = None,
        daemon_binary_path: str | Path | None = None,
        auto_start_daemon: bool = True,
        human_input_probe: AtomicHumanInputYieldProbe | None = None,
        desktop1_snapshot_fn: Callable[[], Desktop1Snapshot] | None = None,
        enforce_canon_law_1: bool = True,
    ) -> None:
        self._ghost_hands_cli_path = Path(ghost_hands_cli_path) if ghost_hands_cli_path is not None else None
        self._repo_root = Path(repo_root) if repo_root is not None else None
        self._transport_runner = transport_runner
        self._timeout = timeout
        self._platform_name = platform_name
        self.kill_switch_path = _resolve_kill_switch_path(kill_switch_path)
        self._tracked_desktops: list[str] = []
        self._next_rpc_id = 1
        self._daemon_binary_path = daemon_binary_path
        self._auto_start_daemon = auto_start_daemon
        self._daemon_supervisor: Any = None
        self.human_input_probe = human_input_probe or AtomicHumanInputYieldProbe()
        self._desktop1_snapshot_fn = desktop1_snapshot_fn
        self._enforce_canon_law_1 = bool(enforce_canon_law_1)
        self.last_yield_telemetry: HumanInputYieldTelemetry | None = None
        self.last_focus_audit: FocusStealAuditResult | None = None

        if daemon_client is not None:
            self._daemon_client: DaemonClient | None = daemon_client
            self._owns_daemon_client = False
        elif daemon_pipe_path is not None or daemon_port is not None:
            host = daemon_host if daemon_host is not None else "127.0.0.1"
            port = 0 if daemon_port is None else daemon_port
            self._daemon_client = DaemonClient(
                host=host,
                port=port,
                timeout=timeout,
                pipe_path=daemon_pipe_path,
            )
            self._owns_daemon_client = True
        else:
            self._daemon_client = None
            self._owns_daemon_client = False

    def __enter__(self) -> DesktopMatrix:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _check_kill_switch(self, operation: str) -> None:
        if self.kill_switch_path.exists():
            raise KillSwitchError(
                _redact_user_paths(
                    f"Ghost Hands kill switch active at {self.kill_switch_path}; blocking {operation}"
                ),
                details={"operation": operation, "kill_switch_path": str(self.kill_switch_path)},
            )

    def _resolve_cli_path(self) -> Path | None:
        return find_ghost_hands_binary(
            "ghost_hands_cli",
            explicit_path=self._ghost_hands_cli_path,
            repo_root=self._repo_root,
        )

    def _require_cli_str(self) -> str:
        resolved = self._resolve_cli_path()
        if resolved is not None:
            return str(resolved)
        if self._transport_runner is not None:
            return str(self._ghost_hands_cli_path) if self._ghost_hands_cli_path is not None else "ghost_hands_cli"
        raise GhostHandsError("ghost_hands_cli binary not found")

    def _require_daemon(self, operation: str) -> DaemonClient:
        if self._daemon_client is None:
            if self._auto_start_daemon and self._transport_runner is None:
                from fractalpus.ghost_hands.daemon_supervisor import (
                    GhostHandsDaemonError,
                    GhostHandsDaemonSupervisor,
                )

                supervisor = GhostHandsDaemonSupervisor(
                    binary_path=self._daemon_binary_path,
                    repo_root=self._repo_root,
                    kill_switch_path=self.kill_switch_path,
                    timeout=self._timeout,
                )
                try:
                    self._daemon_supervisor = supervisor
                    self._daemon_client = supervisor.start()
                    self._owns_daemon_client = True
                except GhostHandsDaemonError as exc:
                    raise GhostHandsError(
                        _redact_user_paths(f"{operation} failed to start ghost-handsd: {exc}")
                    ) from exc
            else:
                raise GhostHandsError(f"{operation} requires a persistent daemon connection")
        return self._daemon_client

    def _call_daemon(self, op: str, params: Mapping[str, Any]) -> dict[str, Any]:
        client = self._require_daemon(op)
        if hasattr(client, "call_v1"):
            try:
                result = client.call_v1(op, dict(params))
            except DaemonError as exc:
                raise _map_daemon_error(op, _redact_user_paths(str(exc))) from exc
            if not isinstance(result, dict):
                raise GhostHandsError(
                    _redact_user_paths(
                        f"expected dict result from daemon for {op}, got {type(result).__name__}"
                    ),
                    details={"op": op},
                )
            return result

        req_id = self._next_rpc_id
        self._next_rpc_id += 1
        envelope = {
            "v": _DAEMON_RPC_VERSION,
            "id": req_id,
            "op": op,
            "params": dict(params),
        }
        line = json.dumps(envelope, separators=(",", ":"))
        try:
            raw_reply = client.send_command(line)
        except DaemonError as exc:
            raise GhostHandsError(
                _redact_user_paths(f"daemon transport error for {op}: {exc}"),
                details={"op": op},
            ) from exc

        try:
            reply = json.loads(raw_reply)
        except json.JSONDecodeError as exc:
            raise GhostHandsError(
                _redact_user_paths(f"invalid JSON reply from daemon for {op}: {exc}"),
                details={"op": op},
            ) from exc

        if not isinstance(reply, dict):
            raise GhostHandsError(
                _redact_user_paths(
                    f"expected JSON object reply from daemon for {op}, got {type(reply).__name__}"
                ),
                details={"op": op},
            )
        if reply.get("id") != req_id:
            raise GhostHandsError(
                _redact_user_paths(
                    f"mismatched daemon reply id for {op}: expected {req_id!r}, got {reply.get('id')!r}"
                ),
                details={"op": op},
            )
        if reply.get("ok") is not True:
            error_text = str(reply.get("error") or f"daemon op {op!r} failed")
            raise _map_daemon_error(op, _redact_user_paths(error_text))

        result = reply.get("result")
        if not isinstance(result, dict):
            raise GhostHandsError(
                _redact_user_paths(
                    f"expected dict result from daemon for {op}, got {type(result).__name__}"
                ),
                details={"op": op},
            )
        return result

    def _run_cli(self, cmd: Sequence[str]) -> dict[str, Any]:
        if self._transport_runner is not None:
            data = self._transport_runner(cmd)
            if not isinstance(data, dict):
                raise GhostHandsError(
                    _redact_user_paths(
                        f"transport_runner returned {type(data).__name__}, expected dict"
                    )
                )
            return data

        try:
            proc = subprocess.run(
                list(cmd),
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
                **_subprocess_creation_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise GhostHandsError(_redact_user_paths(f"failed to execute ghost_hands_cli: {exc}")) from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            msg = f"ghost_hands_cli exited with code {proc.returncode}"
            if detail:
                msg = f"{msg}: {detail}"
            msg = _redact_user_paths(msg)
            lowered = msg.lower()
            if "kill_switch" in lowered or "kill switch" in lowered:
                raise KillSwitchError(msg)
            if "foreground_copilot_not_armed" in lowered or "not_armed" in lowered:
                raise PermissionDeniedError(msg)
            raise GhostHandsError(msg)

        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise GhostHandsError(
                _redact_user_paths(f"invalid JSON output from ghost_hands_cli: {exc}")
            ) from exc
        if not isinstance(payload, dict):
            raise GhostHandsError(
                _redact_user_paths(
                    f"expected JSON object from ghost_hands_cli, got {type(payload).__name__}"
                )
            )
        return payload

    def capabilities(self) -> DesktopCapabilities:
        """Return runtime capabilities via ``daemon`` if attached or ``ghost_hands_cli`` probe."""
        if self._daemon_client is not None:
            result = self._call_daemon("desktop_capabilities", {})
            return DesktopCapabilities.from_dict(result)
        return detect_desktop_capabilities(
            ghost_hands_cli_path=self._resolve_cli_path() or self._ghost_hands_cli_path,
            platform_name=self._platform_name,
            kill_switch_path=self.kill_switch_path,
            transport_runner=self._transport_runner,
        )

    def create_isolated_desktop(
        self,
        lease_id: str,
        reason: str,
        ttl_ms: int = 60_000,
    ) -> DesktopLease:
        """Create and track a Tier-1 isolated desktop via ``daemon``."""
        self._check_kill_switch("create_isolated_desktop")
        _require_non_empty_str(lease_id, "lease_id")
        _require_non_empty_str(reason, "reason")
        _require_int(ttl_ms, "ttl_ms", min_value=1)

        result = self._call_daemon(
            "desktop_create",
            {"lease_id": lease_id, "reason": reason, "ttl_ms": ttl_ms},
        )
        lease = DesktopLease.from_dict(
            {
                "desktop_name": result["desktop_name"],
                "tier": result.get("tier", DesktopTier.ISOLATED_HDESK.value),
                "lease_id": result.get("lease_id", lease_id),
                "reason": result.get("reason", reason),
                "ttl_ms": result.get("ttl_ms", ttl_ms),
                "expires_at_ms": result.get("expires_at_ms"),
                "dry_run": result.get("dry_run", False),
            }
        )
        if lease.desktop_name not in self._tracked_desktops:
            self._tracked_desktops.append(lease.desktop_name)
        _emit_ghost_hands_decision_effect(
            action="create_isolated_desktop",
            consumer_id="ghost_hands.desktop_matrix.lease_consumer",
            activation_mechanism="fractalpus/ghost_hands/desktop_matrix.py:DesktopMatrix.create_isolated_desktop",
            before="no_desktop",
            after=f"desktop:{lease.desktop_name}",
            receipt_id=f"lease:{lease.lease_id or lease.desktop_name}",
            effective=bool(lease.desktop_name),
        )
        return lease

    def spawn_in_desktop(
        self,
        desktop_name: str,
        executable: str,
        args: Sequence[str] = (),
        *,
        working_dir: str | None = None,
        wait_for_window_ms: int = 5_000,
    ) -> dict[str, Any]:
        """Spawn a process inside an isolated desktop via ``daemon``."""
        self._check_kill_switch("spawn_in_desktop")
        _require_non_empty_str(desktop_name, "desktop_name")
        _require_non_empty_str(executable, "executable")
        arg_tuple = _coerce_str_seq(args, "args")
        _require_opt_non_empty_str(working_dir, "working_dir")
        _require_int(wait_for_window_ms, "wait_for_window_ms", min_value=0)

        params: dict[str, Any] = {
            "desktop_name": desktop_name,
            "executable": executable,
            "args": list(arg_tuple),
            "wait_for_window_ms": wait_for_window_ms,
        }
        if working_dir is not None:
            params["working_dir"] = working_dir
        return dict(self._call_daemon("desktop_spawn", params))

    def list_desktop_windows(self, desktop_name: str) -> list[DesktopWindow]:
        """Enumerate top-level windows on an isolated desktop via ``daemon``."""
        _require_non_empty_str(desktop_name, "desktop_name")
        result = self._call_daemon("desktop_windows", {"desktop_name": desktop_name})
        raw_windows = result.get("windows", ())
        if isinstance(raw_windows, (str, bytes)) or not isinstance(raw_windows, Sequence):
            raise GhostHandsError("desktop_windows result field 'windows' must be a sequence")
        return [DesktopWindow.from_dict(item) for item in raw_windows]

    def find_windows(
        self,
        *,
        desktop_name: str | None = None,
        title_contains: str | None = None,
        pid: int | None = None,
        tier: DesktopTier | str | None = None,
    ) -> list[DesktopWindow]:
        """Discover top-level windows across an isolated or active desktop."""
        if tier is not None:
            normalize_desktop_tier(tier)
        _require_opt_non_empty_str(desktop_name, "desktop_name")
        _require_opt_non_empty_str(title_contains, "title_contains")
        _require_opt_int(pid, "pid", min_value=1)

        if desktop_name is not None:
            if self._daemon_client is not None:
                windows = self.list_desktop_windows(desktop_name)
            else:
                cmd = [
                    self._require_cli_str(),
                    "desktop-matrix",
                    "windows",
                    "--desktop-name",
                    desktop_name,
                    "--json",
                    "--kill-switch-path",
                    str(self.kill_switch_path),
                ]
                if title_contains is not None:
                    cmd.extend(["--title-contains", title_contains])
                if pid is not None:
                    cmd.extend(["--pid", str(pid)])
                data = self._run_cli(cmd)
                raw_windows = data.get("windows")
                if raw_windows is None:
                    windows = []
                elif isinstance(raw_windows, (str, bytes)) or not isinstance(
                    raw_windows, Sequence
                ):
                    raise GhostHandsError("windows result field 'windows' must be a sequence")
                else:
                    windows = [DesktopWindow.from_dict(item) for item in raw_windows]
        elif self._daemon_client is not None:
            params: dict[str, Any] = {}
            if title_contains is not None:
                params["title_contains"] = title_contains
            if pid is not None:
                params["pid"] = pid
            result = self._call_daemon("active_windows", params)
            raw_windows = result.get("windows")
            if raw_windows is None:
                windows = []
            elif isinstance(raw_windows, (str, bytes)) or not isinstance(
                raw_windows, Sequence
            ):
                raise GhostHandsError(
                    "active_windows result field 'windows' must be a sequence"
                )
            else:
                windows = [DesktopWindow.from_dict(item) for item in raw_windows]
        else:
            cmd = [
                self._require_cli_str(),
                "desktop-matrix",
                "windows",
                "--json",
                "--kill-switch-path",
                str(self.kill_switch_path),
            ]
            if title_contains is not None:
                cmd.extend(["--title-contains", title_contains])
            if pid is not None:
                cmd.extend(["--pid", str(pid)])
            data = self._run_cli(cmd)
            raw_windows = data.get("windows")
            if raw_windows is None:
                windows = []
            elif isinstance(raw_windows, (str, bytes)) or not isinstance(
                raw_windows, Sequence
            ):
                raise GhostHandsError("windows result field 'windows' must be a sequence")
            else:
                windows = [DesktopWindow.from_dict(item) for item in raw_windows]

        if title_contains is not None:
            needle = title_contains.lower()
            windows = [w for w in windows if needle in w.title.lower()]
        if pid is not None:
            windows = [w for w in windows if w.pid == pid]
        return windows

    def capture_desktop_window(
        self,
        desktop_name: str,
        hwnd: int,
        *,
        output_png_path: str | Path | None = None,
    ) -> DesktopCapture:
        """Capture an HWND-scoped window summary inside an isolated desktop."""
        _require_non_empty_str(desktop_name, "desktop_name")
        _require_int(hwnd, "hwnd", min_value=1)
        params: dict[str, Any] = {"desktop_name": desktop_name, "hwnd": hwnd}
        if output_png_path is not None:
            path_str = _require_non_empty_str(str(output_png_path), "output_png_path")
            params["output_png_path"] = path_str
        result = self._call_daemon("desktop_capture", params)
        capture = DesktopCapture.from_dict(result)
        _emit_ghost_hands_decision_effect(
            action="capture_desktop_window",
            consumer_id="ghost_hands.desktop_matrix.capture_consumer",
            activation_mechanism="fractalpus/ghost_hands/desktop_matrix.py:DesktopMatrix.capture_desktop_window",
            before=f"hwnd:{hwnd}",
            after=f"captured:{capture.width}x{capture.height}",
            receipt_id=f"cap:{capture.pixel_hash[:12]}",
            effective=bool(capture.byte_len > 0),
        )
        return capture

    def probe_desktop_uia_with_metadata(
        self,
        desktop_name: str,
        hwnd: int,
        *,
        max_elements: int | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Probe bounded UI Automation elements and return fallback metadata."""
        _require_non_empty_str(desktop_name, "desktop_name")
        _require_int(hwnd, "hwnd", min_value=1)
        _require_opt_int(max_elements, "max_elements", min_value=1)
        _require_opt_int(timeout_ms, "timeout_ms", min_value=1)
        params: dict[str, Any] = {"desktop_name": desktop_name, "hwnd": hwnd}
        if max_elements is not None:
            params["max_elements"] = max_elements
        if timeout_ms is not None:
            params["timeout_ms"] = timeout_ms
        result = self._call_daemon("desktop_uia_probe", params)
        raw_elements = result.get("elements")
        if raw_elements is None:
            elements: list[UiaElement] = []
        elif isinstance(raw_elements, (str, bytes)) or not isinstance(raw_elements, Sequence):
            raise GhostHandsError("desktop_uia_probe result field 'elements' must be a sequence")
        else:
            elements = [UiaElement.from_dict(item) for item in raw_elements]
        return {
            "elements": elements,
            "uia_fallback_used": bool(result.get("uia_fallback_used", False)),
            "uia_fallback_reason": result.get("uia_fallback_reason"),
            "uia_timeout_ms": result.get("uia_timeout_ms"),
        }

    def probe_desktop_uia(
        self,
        desktop_name: str,
        hwnd: int,
        *,
        max_elements: int | None = None,
        timeout_ms: int | None = None,
    ) -> list[UiaElement]:
        """Probe bounded UI Automation elements inside an isolated desktop."""
        return self.probe_desktop_uia_with_metadata(
            desktop_name,
            hwnd,
            max_elements=max_elements,
            timeout_ms=timeout_ms,
        )["elements"]

    def close_desktop(self, desktop_name: str) -> dict[str, Any]:
        """Close an isolated desktop lease and stop tracking it."""
        self._check_kill_switch("close_desktop")
        _require_non_empty_str(desktop_name, "desktop_name")
        result = self._call_daemon("desktop_close", {"desktop_name": desktop_name})
        self._tracked_desktops = [d for d in self._tracked_desktops if d != desktop_name]
        return dict(result)

    def run_isolated_proof(
        self,
        *,
        executable: str | None = None,
        args: Sequence[str] = (),
        lease_id: str = "e2e",
        ttl_ms: int = 30_000,
        wait_ms: int = 5_000,
        text: str = "GhostHands",
    ) -> dict[str, Any]:
        """Execute the ``ghost_hands_cli desktop-matrix proof --json`` end-to-end check."""
        self._check_kill_switch("run_isolated_proof")
        _require_opt_non_empty_str(executable, "executable")
        arg_tuple = _coerce_str_seq(args, "args")
        _require_non_empty_str(lease_id, "lease_id")
        _require_int(ttl_ms, "ttl_ms", min_value=1)
        _require_int(wait_ms, "wait_ms", min_value=0)
        if not isinstance(text, str):
            raise ValueError(f"text must be a str, got {text!r}")

        cmd = [
            self._require_cli_str(),
            "desktop-matrix",
            "proof",
            "--json",
            "--kill-switch-path",
            str(self.kill_switch_path),
            "--lease-id",
            lease_id,
            "--ttl-ms",
            str(ttl_ms),
            "--wait-ms",
            str(wait_ms),
            "--text",
            text,
        ]
        if executable is not None:
            cmd.extend(["--executable", executable])
        for arg in arg_tuple:
            cmd.extend(["--arg", arg])
        res = dict(self._run_cli(cmd))
        _emit_ghost_hands_decision_effect(
            action="run_isolated_proof",
            consumer_id="ghost_hands.desktop_matrix.proof_consumer",
            activation_mechanism="fractalpus/ghost_hands/desktop_matrix.py:DesktopMatrix.run_isolated_proof",
            before=f"lease:{lease_id}",
            after=f"ok:{bool(res.get('ok'))}",
            receipt_id=f"proof:{lease_id}",
            effective=bool(res.get("ok")),
        )
        return res

    def inspect_watchable_desktop(self, hwnd: int) -> WatchableDesktopStatus:
        """Inspect Tier-2 watchable virtual desktop membership for ``hwnd``."""
        _require_int(hwnd, "hwnd", min_value=1)
        if self._daemon_client is not None:
            result = self._call_daemon("watchable_inspect", {"hwnd": hwnd})
            return WatchableDesktopStatus.from_dict(result)

        cmd = [
            self._require_cli_str(),
            "desktop-matrix",
            "watchable-inspect",
            "--hwnd",
            str(hwnd),
            "--json",
            "--kill-switch-path",
            str(self.kill_switch_path),
        ]
        data = self._run_cli(cmd)
        payload = data.get("watchable_desktop", data)
        return WatchableDesktopStatus.from_dict(payload)

    def move_to_watchable_desktop(self, hwnd: int, desktop_guid: str) -> dict[str, Any]:
        """Move ``hwnd`` onto the watchable OS virtual desktop ``desktop_guid``."""
        self._check_kill_switch("move_to_watchable_desktop")
        _require_int(hwnd, "hwnd", min_value=1)
        _require_non_empty_str(desktop_guid, "desktop_guid")
        if self._daemon_client is not None:
            return dict(
                self._call_daemon(
                    "watchable_move",
                    {"hwnd": hwnd, "desktop_guid": desktop_guid},
                )
            )

        cmd = [
            self._require_cli_str(),
            "desktop-matrix",
            "watchable-move",
            "--hwnd",
            str(hwnd),
            "--desktop-guid",
            desktop_guid,
            "--json",
            "--kill-switch-path",
            str(self.kill_switch_path),
        ]
        return dict(self._run_cli(cmd))

    def check_human_input_yield(
        self,
        *,
        action: str = "hardware_input",
        raise_on_yield: bool = False,
    ) -> HumanInputYieldTelemetry:
        """Probe for human input yield and optionally raise on active takeover."""
        telemetry = self.human_input_probe.check_yield_fast_path()
        self.last_yield_telemetry = telemetry
        if raise_on_yield and telemetry.yield_triggered:
            raise HumanTakeoverActiveError(
                f"Human takeover active; preempted {action!r} in {telemetry.elapsed_us:.2f}us",
                details={
                    "action": action,
                    "elapsed_us": telemetry.elapsed_us,
                },
            )
        return telemetry

    def validate_canon_law_1(
        self,
        command_or_action: Sequence[str] | str,
        *,
        action_kind: str = "hardware_input",
        surface: str = "desktop",
    ) -> Any:
        """Validate a command or input payload against hardened Canon Law 1 rules."""
        return enforce_canon_law_1_hardened(
            command_or_action,
            action_kind=action_kind,
            surface=surface,
        )

    def verify_desktop1_focus_invariance(
        self,
        before_snapshot: Desktop1Snapshot,
        after_snapshot: Desktop1Snapshot,
        *,
        tracked_pids: Sequence[int] = (),
        suspect_title_substrings: Sequence[str] = (),
        raise_on_violation: bool = True,
    ) -> FocusStealAuditResult:
        """Audit Desktop-1 snapshots for window leaks or focus steals."""
        leak_report = detect_desktop1_leaks(
            before_snapshot,
            after_snapshot,
            tracked_pids=tracked_pids,
            suspect_title_substrings=suspect_title_substrings,
        )
        audit = verify_zero_px_desktop1_invariance(
            before_snapshot,
            after_snapshot,
            tracked_pids=tracked_pids,
            suspect_title_substrings=suspect_title_substrings,
            leak_report=leak_report,
        )
        self.last_focus_audit = audit
        if raise_on_violation and not audit.invariant_held:
            raise DesktopLeakError(
                "Desktop-1 focus invariance violated during dispatch",
                details={
                    "leaked_hwnds": [w.hwnd for w in leak_report.leaked_windows],
                    "foreground_stolen_by_pid": leak_report.foreground_stolen_by_pid,
                    "tracked_pids": sorted(leak_report.tracked_pids),
                },
            )
        return audit

    def dispatch_input(
        self,
        spec: InputActionSpec,
        *,
        arm_foreground_copilot: bool = False,
        raise_on_human_yield: bool = False,
    ) -> DesktopActionReceipt:
        """Dispatch a validated input action with fail-closed safety guards."""
        self._check_kill_switch("dispatch_input")
        if not isinstance(spec, InputActionSpec):
            raise ValueError(f"spec must be an InputActionSpec, got {type(spec).__name__}")
        _require_bool(arm_foreground_copilot, "arm_foreground_copilot")

        if (
            spec.tier == DesktopTier.FOREGROUND_COPILOT
            or spec.mode == "foreground_copilot"
        ) and not arm_foreground_copilot:
            raise PermissionDeniedError(
                "foreground_copilot_not_armed",
                code="foreground_copilot_not_armed",
                details={"action": spec.action.value, "hwnd": spec.hwnd},
            )

        if spec.mode is not None:
            effective_mode = spec.mode
        elif spec.tier == DesktopTier.FOREGROUND_COPILOT:
            effective_mode = "foreground_copilot"
        elif spec.desktop_name is not None and self._daemon_client is not None:
            effective_mode = "isolated_desktop"
        else:
            effective_mode = "window_message"

        telemetry = self.check_human_input_yield(
            action=spec.action.value,
            raise_on_yield=raise_on_human_yield,
        )
        if telemetry.yield_triggered:
            return DesktopActionReceipt(
                ok=False,
                action=spec.action.value,
                mode=effective_mode,
                hwnd=spec.hwnd,
                dispatched=False,
                preempted=True,
                abstained=True,
                tier=spec.tier.value,
            )

        if self._enforce_canon_law_1:
            if spec.text is not None:
                self.validate_canon_law_1(
                    spec.text,
                    action_kind="hardware_input",
                    surface="desktop",
                )
            if spec.desktop_name is not None:
                self.validate_canon_law_1(
                    spec.desktop_name,
                    action_kind="hardware_input",
                    surface="desktop",
                )

        before_snap: Desktop1Snapshot | None = None
        if self._desktop1_snapshot_fn is not None:
            before_snap = self._desktop1_snapshot_fn()

        if self._daemon_client is not None:
            params: dict[str, Any] = {
                "hwnd": spec.hwnd,
                "action": spec.action.value,
                "mode": effective_mode,
                "arm_foreground_copilot": arm_foreground_copilot,
            }
            if spec.desktop_name is not None:
                params["desktop_name"] = spec.desktop_name
            if spec.x is not None:
                params["x"] = spec.x
            if spec.y is not None:
                params["y"] = spec.y
            if spec.to_x is not None:
                params["to_x"] = spec.to_x
            if spec.to_y is not None:
                params["to_y"] = spec.to_y
            if spec.steps is not None:
                params["steps"] = spec.steps
            if spec.delta_x is not None:
                params["delta_x"] = spec.delta_x
            if spec.delta_y is not None:
                params["delta_y"] = spec.delta_y
            if spec.vk is not None:
                params["vk"] = spec.vk
            if spec.modifiers:
                params["modifiers"] = list(spec.modifiers)
            if spec.text is not None:
                params["text"] = spec.text
            if spec.button is not None:
                params["button"] = spec.button
            result = self._call_daemon("input_dispatch", params)
            if before_snap is not None and self._desktop1_snapshot_fn is not None:
                after_snap = self._desktop1_snapshot_fn()
                self.verify_desktop1_focus_invariance(
                    before_snap,
                    after_snap,
                    raise_on_violation=True,
                )
            merged = dict(result)
            merged.setdefault("tier", spec.tier.value)
            receipt = DesktopActionReceipt.from_dict(merged)
            _emit_ghost_hands_decision_effect(
                action="dispatch_input",
                consumer_id="ghost_hands.desktop_matrix.input_receipt_consumer",
                activation_mechanism="fractalpus/ghost_hands/desktop_matrix.py:DesktopMatrix.dispatch_input",
                before=f"action:{spec.action.value}",
                after=f"ok:{receipt.ok},dispatched:{receipt.dispatched}",
                receipt_id=f"input:{spec.action.value}:{spec.hwnd}",
                effective=bool(receipt.ok and receipt.dispatched),
            )
            return receipt

        if effective_mode == "isolated_desktop":
            raise GhostHandsError("mode='isolated_desktop' requires a persistent daemon connection")

        cmd = [
            self._require_cli_str(),
            "input",
            "--hwnd",
            str(spec.hwnd),
            "--action",
            spec.action.value,
            "--mode",
            effective_mode,
            "--json",
            "--kill-switch-path",
            str(self.kill_switch_path),
        ]
        if spec.x is not None:
            cmd.extend(["--x", str(spec.x)])
        if spec.y is not None:
            cmd.extend(["--y", str(spec.y)])
        if spec.to_x is not None:
            cmd.extend(["--to-x", str(spec.to_x)])
        if spec.to_y is not None:
            cmd.extend(["--to-y", str(spec.to_y)])
        if spec.steps is not None:
            cmd.extend(["--steps", str(spec.steps)])
        if spec.delta_x is not None:
            cmd.extend(["--delta-x", str(spec.delta_x)])
        if spec.delta_y is not None:
            cmd.extend(["--delta-y", str(spec.delta_y)])
        if spec.vk is not None:
            cmd.extend(["--vk", str(spec.vk)])
        if spec.modifiers:
            cmd.extend(["--modifiers", ",".join(str(m) for m in spec.modifiers)])
        if spec.text is not None:
            cmd.extend(["--text", spec.text])
        if spec.button is not None:
            cmd.extend(["--button", spec.button])
        if arm_foreground_copilot:
            cmd.append("--arm-foreground-copilot")

        data = self._run_cli(cmd)
        if before_snap is not None and self._desktop1_snapshot_fn is not None:
            after_snap = self._desktop1_snapshot_fn()
            self.verify_desktop1_focus_invariance(
                before_snap,
                after_snap,
                raise_on_violation=True,
            )
        merged = dict(data)
        merged.setdefault("tier", spec.tier.value)
        receipt = DesktopActionReceipt.from_dict(merged)
        _emit_ghost_hands_decision_effect(
            action="dispatch_input",
            consumer_id="ghost_hands.desktop_matrix.input_receipt_consumer",
            activation_mechanism="fractalpus/ghost_hands/desktop_matrix.py:DesktopMatrix.dispatch_input",
            before=f"action:{spec.action.value}",
            after=f"ok:{receipt.ok},dispatched:{receipt.dispatched}",
            receipt_id=f"input:{spec.action.value}:{spec.hwnd}",
            effective=bool(receipt.ok and receipt.dispatched),
        )
        return receipt

    def dispatch_input_batch(
        self,
        specs: Sequence[InputActionSpec],
        *,
        channel: str = "post_message",
        arm_foreground_copilot: bool = False,
        binary: bool = True,
    ) -> dict[str, Any]:
        """Dispatch a batch of validated input actions directly through ``daemon``."""
        self._check_kill_switch("dispatch_input_batch")
        _require_non_empty_str(channel, "channel")
        _require_bool(arm_foreground_copilot, "arm_foreground_copilot")
        _require_bool(binary, "binary")
        if isinstance(specs, (str, bytes)) or not isinstance(specs, Sequence):
            raise ValueError(
                f"specs must be a sequence of InputActionSpec, got {type(specs).__name__}"
            )

        telemetry = self.check_human_input_yield(
            action="input_batch",
            raise_on_yield=False,
        )
        if telemetry.yield_triggered:
            return {
                "ok": False,
                "dispatched": 0,
                "preempted": True,
                "abstained": True,
                "yield_elapsed_us": telemetry.elapsed_us,
            }

        actions: list[dict[str, Any]] = []
        for idx, spec in enumerate(specs):
            if not isinstance(spec, InputActionSpec):
                raise ValueError(
                    f"specs[{idx}] must be an InputActionSpec, got {type(spec).__name__}"
                )
            if (
                spec.tier == DesktopTier.FOREGROUND_COPILOT
                or spec.mode == "foreground_copilot"
            ) and not arm_foreground_copilot:
                raise PermissionDeniedError(
                    "foreground_copilot_not_armed",
                    code="foreground_copilot_not_armed",
                    details={"action": spec.action.value, "hwnd": spec.hwnd},
                )
            if self._enforce_canon_law_1:
                if spec.text is not None:
                    self.validate_canon_law_1(
                        spec.text,
                        action_kind="hardware_input",
                        surface="desktop",
                    )
                if spec.desktop_name is not None:
                    self.validate_canon_law_1(
                        spec.desktop_name,
                        action_kind="hardware_input",
                        surface="desktop",
                    )
            actions.append(spec.to_dict())

        if self._daemon_client is None:
            raise GhostHandsError("dispatch_input_batch requires a persistent daemon connection")

        try:
            result = self._daemon_client.input_batch(
                actions,
                channel=channel,
                binary=binary,
            )
        except DaemonError as exc:
            raise _map_daemon_error("input_batch", _redact_user_paths(str(exc))) from exc

        if not isinstance(result, dict):
            raise GhostHandsError(
                _redact_user_paths(
                    f"expected dict result from daemon for input_batch, got {type(result).__name__}"
                ),
                details={"op": "input_batch"},
            )
        return dict(result)

    def move(
        self,
        hwnd: int | str,
        x: int,
        y: int,
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.MOVE,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                x=x,
                y=y,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def left_click(
        self,
        hwnd: int | str,
        x: int,
        y: int,
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.LEFT_CLICK,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                x=x,
                y=y,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def right_click(
        self,
        hwnd: int | str,
        x: int,
        y: int,
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.RIGHT_CLICK,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                x=x,
                y=y,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def middle_click(
        self,
        hwnd: int | str,
        x: int,
        y: int,
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.MIDDLE_CLICK,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                x=x,
                y=y,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def double_click(
        self,
        hwnd: int | str,
        x: int,
        y: int,
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.DOUBLE_CLICK,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                x=x,
                y=y,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def drag(
        self,
        hwnd: int | str,
        x: int,
        y: int,
        to_x: int,
        to_y: int,
        *,
        steps: int = 10,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.DRAG,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                x=x,
                y=y,
                to_x=to_x,
                to_y=to_y,
                steps=steps,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def scroll(
        self,
        hwnd: int | str,
        *,
        delta_x: int | None = None,
        delta_y: int | None = None,
        x: int | None = None,
        y: int | None = None,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.WHEEL_SCROLL,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                x=x,
                y=y,
                delta_x=delta_x,
                delta_y=delta_y,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def key_press(
        self,
        hwnd: int | str,
        vk: int | str,
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.KEY_PRESS,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                vk=vk,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def key_down(
        self,
        hwnd: int | str,
        vk: int | str,
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.KEY_DOWN,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                vk=vk,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def key_up(
        self,
        hwnd: int | str,
        vk: int | str,
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.KEY_UP,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                vk=vk,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def mouse_down(
        self,
        hwnd: int | str,
        x: int,
        y: int,
        button: str = "left",
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.MOUSE_DOWN,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                x=x,
                y=y,
                button=button,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def mouse_up(
        self,
        hwnd: int | str,
        x: int,
        y: int,
        button: str = "left",
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.MOUSE_UP,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                x=x,
                y=y,
                button=button,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def key_chord(
        self,
        hwnd: int | str,
        vk: int | str,
        modifiers: Sequence[str | int],
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.KEY_CHORD,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                vk=vk,
                modifiers=_coerce_modifiers_seq(modifiers),
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def type_unicode(
        self,
        hwnd: int | str,
        text: str,
        *,
        tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
        mode: str | None = None,
        desktop_name: str | None = None,
        arm_foreground_copilot: bool = False,
    ) -> DesktopActionReceipt:
        return self.dispatch_input(
            InputActionSpec(
                action=InputActionKind.TYPE_UNICODE,
                hwnd=hwnd,
                tier=normalize_desktop_tier(tier),
                mode=mode,
                desktop_name=desktop_name,
                text=text,
            ),
            arm_foreground_copilot=arm_foreground_copilot,
        )

    def close(self) -> None:
        """Best-effort close tracked isolated desktops and any owned ``daemon`` client."""
        tracked = list(reversed(self._tracked_desktops))
        self._tracked_desktops.clear()
        if self._daemon_client is not None:
            for desktop_name in tracked:
                try:
                    self._call_daemon("desktop_close", {"desktop_name": desktop_name})
                except Exception:
                    pass
        if self._owns_daemon_client and self._daemon_client is not None:
            try:
                self._daemon_client.close()
            except Exception:
                pass
        if self._daemon_supervisor is not None:
            try:
                self._daemon_supervisor.stop()
            except Exception:
                pass
            self._daemon_supervisor = None


__all__ = [
    "DesktopTier",
    "normalize_desktop_tier",
    "InputActionKind",
    "normalize_input_action_kind",
    "DesktopCapabilities",
    "DesktopLease",
    "DesktopWindow",
    "DesktopCapture",
    "WatchableDesktopStatus",
    "UiaElement",
    "InputActionSpec",
    "DesktopActionReceipt",
    "BinaryVerificationReceipt",
    "compute_binary_sha256",
    "verify_ghost_hands_binary",
    "clear_binary_probe_cache",
    "find_ghost_hands_binary",
    "discover_ghost_hands_cli",
    "discover_daemon",
    "detect_desktop_capabilities",
    "DesktopMatrix",
]
