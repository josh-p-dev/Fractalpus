"""macOS Ghost Hands backend: AXUIElement, CoreGraphics CGEvent & screencapture.

Pure Python 3.10+ stdlib + internal Fractalpus imports only. Provides fail-closed
kill-switch/privacy/TierPolicy guards, TCC permission preflight, Retina HiDPI
backing-scale normalization, AXUIElement JSON/text parsing, non-focus-stealing
``screencapture -x -l <cgWindowID>`` command construction, and CGEvent action
planning with safe JXA fallback.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import platform
import re
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.backends import (
    AccessibilityNode, AccessibilityTreeSnapshot, ActuationReceipt,
    BackendSelfTestResult, CaptureReceipt, IsolatedSessionPlan,
    PlatformCapabilityReport, RunnerFn, SubprocessResult, WhichFn,
    check_kill_switch_fail_closed, emit_backend_decision_event,
    enforce_action_policy, invoke_runner_safe, resolve_kill_switch_path,
    utc_now_iso, validate_capture_output, validate_no_leading_dash,
    verify_capture_artifact,
)
from fractalpus.ghost_hands.desktop_matrix import DesktopTier, InputActionKind
from fractalpus.ghost_hands.gta1_grounding_judge import (
    MonitorDpiGeometry, RoiNormMilli,
    px_box_to_roi_norm_milli, roi_norm_milli_to_px_box,
)
from fractalpus.ghost_hands.tier_policy import TierPolicy

ORGAN_ID: str = "fractalpus.ghost_hands.backends.macos_ax_screencapture"
MACOS_PROBE_TOOLS: tuple[str, ...] = ("screencapture", "osascript", "swift", "open", "system_profiler")

_APP_SERVICES_FW = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
_CORE_GRAPHICS_FW = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
_HINT_AX = "Enable Accessibility permission in System Settings -> Privacy & Security -> Accessibility."
_HINT_SC = "Enable Screen Recording permission in System Settings -> Privacy & Security -> Screen Recording."
_HINT_NON_DARWIN = "Run on macOS to verify TCC Accessibility and Screen Recording permissions."

_AX_LINE_RE = re.compile(r"^\s*(?P<role>AX[A-Za-z0-9_]+|[A-Za-z][A-Za-z0-9_]*)\b(?P<rest>.*)$")
_AX_KV_RE = re.compile(
    r'(?P<key>[A-Za-z_][A-Za-z0-9_]*)=(?:"(?P<dq>(?:\\.|[^"\\])*)"|\'(?P<sq>(?:\\.|[^\'\\])*)\'|\((?P<paren>[^)]*)\)|(?P<bare>\S+))'
)

_CGEVENT_MAP: dict[str, tuple[str, str | None]] = {
    InputActionKind.MOVE.value: ("kCGEventMouseMoved", None),
    InputActionKind.LEFT_CLICK.value: ("kCGEventLeftMouseDownUp", "left"),
    InputActionKind.RIGHT_CLICK.value: ("kCGEventRightMouseDownUp", "right"),
    InputActionKind.MIDDLE_CLICK.value: ("kCGEventOtherMouseDownUp", "middle"),
    InputActionKind.DOUBLE_CLICK.value: ("kCGEventLeftMouseDoubleClick", "left"),
    InputActionKind.MOUSE_DOWN.value: ("kCGEventLeftMouseDown", "left"),
    InputActionKind.MOUSE_UP.value: ("kCGEventLeftMouseUp", "left"),
    InputActionKind.DRAG.value: ("kCGEventLeftMouseDragged", "left"),
    InputActionKind.WHEEL_SCROLL.value: ("kCGEventScrollWheel", None),
    InputActionKind.KEY_PRESS.value: ("kCGEventKeyDownUp", None),
    InputActionKind.KEY_DOWN.value: ("kCGEventKeyDown", None),
    InputActionKind.KEY_UP.value: ("kCGEventKeyUp", None),
    InputActionKind.KEY_CHORD.value: ("kCGEventKeyChord", None),
    InputActionKind.TYPE_UNICODE.value: ("kCGEventKeyUnicode", None),
}

_NODE_RESERVED_KEYS = frozenset({
    "AXRole", "role", "AXTitle", "AXDescription", "title", "name",
    "AXPosition", "position", "AXSize", "size", "AXEnabled", "enabled",
    "AXFocused", "focused", "pid", "children", "AXChildren",
})

__all__ = [
    "ORGAN_ID", "MACOS_PROBE_TOOLS", "TccPreflightReport",
    "points_to_backing_pixels", "backing_pixels_to_points",
    "normalize_roi_milli", "denormalize_roi_milli",
    "parse_ax_hierarchy", "build_ax_jxa_command",
    "build_screencapture_command", "build_cgevent_action_plan",
    "MacOsAxScreenCaptureBackend",
]


@dataclass(frozen=True)
class TccPreflightReport:
    """macOS Transparency, Consent, and Control (TCC) permission status."""

    is_darwin: bool
    accessibility_trusted: bool | None
    screen_capture_allowed: bool | None
    all_granted: bool
    method: str
    remediation_hints: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_darwin": self.is_darwin, "accessibility_trusted": self.accessibility_trusted,
            "screen_capture_allowed": self.screen_capture_allowed, "all_granted": self.all_granted,
            "method": self.method, "remediation_hints": list(self.remediation_hints), "errors": list(self.errors),
        }


# ---------------------------------------------------------------------------
# Validation & Retina HiDPI Backing-Scale Helpers
# ---------------------------------------------------------------------------


def _require_backing_scale(backing_scale: float) -> float:
    if isinstance(backing_scale, bool) or not isinstance(backing_scale, (int, float)):
        raise ValueError(f"backing_scale must be a positive finite number, got {backing_scale!r}")
    scale = float(backing_scale)
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError(f"backing_scale must be finite and > 0, got {backing_scale!r}")
    return scale


def _scale_tuple(value_or_box: Sequence[int | float], factor: float) -> tuple[int, int] | tuple[int, int, int, int]:
    if not isinstance(value_or_box, (tuple, list)) or len(value_or_box) not in (2, 4):
        raise ValueError(f"Expected 2-tuple (x, y) or 4-tuple (x, y, w, h), got {value_or_box!r}")
    coords: list[float] = []
    for idx, item in enumerate(value_or_box):
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError(f"coordinate[{idx}] must be numeric (not bool), got {item!r}")
        fval = float(item)
        if not math.isfinite(fval):
            raise ValueError(f"coordinate[{idx}] must be finite, got {item!r}")
        coords.append(fval)
    if len(coords) == 2:
        return (int(round(coords[0] * factor)), int(round(coords[1] * factor)))
    x, y = int(round(coords[0] * factor)), int(round(coords[1] * factor))
    w, h = int(round(coords[2] * factor)), int(round(coords[3] * factor))
    return (x, y, max(1, w) if coords[2] > 0.0 else w, max(1, h) if coords[3] > 0.0 else h)


def points_to_backing_pixels(value_or_box: Sequence[int | float], backing_scale: float) -> tuple[int, int] | tuple[int, int, int, int]:
    """Convert macOS logical point ``(x, y)`` or ``(x, y, w, h)`` to backing pixels."""
    return _scale_tuple(value_or_box, _require_backing_scale(backing_scale))

def backing_pixels_to_points(value_or_box: Sequence[int | float], backing_scale: float) -> tuple[int, int] | tuple[int, int, int, int]:
    """Convert physical backing pixels ``(x, y)`` or ``(x, y, w, h)`` to logical points."""
    return _scale_tuple(value_or_box, 1.0 / _require_backing_scale(backing_scale))

def normalize_roi_milli(box: Sequence[int | float], monitor: MonitorDpiGeometry, *, space: str = "physical", box_format: str = "xywh") -> RoiNormMilli:
    """Normalize a pixel/point box to DPI-invariant :class:`RoiNormMilli`."""
    return px_box_to_roi_norm_milli(box, monitor, space=space, box_format=box_format)

def denormalize_roi_milli(roi: RoiNormMilli, monitor: MonitorDpiGeometry, *, space: str = "physical", box_format: str = "xywh") -> tuple[int, int, int, int]:
    """Denormalize a :class:`RoiNormMilli` box back to monitor pixel coordinates."""
    return roi_norm_milli_to_px_box(roi, monitor, space=space, box_format=box_format)


def _require_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int (not bool), got {value!r}")
    return value

def _parse_macos_version_tuple(version: str | None) -> tuple[int, ...]:
    if not version or not isinstance(version, str):
        return ()
    parts: list[int] = []
    for token in version.strip().split("."):
        if not token.isdigit():
            break
        parts.append(int(token))
    return tuple(parts)

def _coerce_opt_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        return True if low in ("true", "1", "yes") else (False if low in ("false", "0", "no") else None)
    return None

def _is_darwin_platform(platform_override: str | None) -> bool:
    raw = (platform_override if platform_override is not None else sys.platform).strip().lower()
    return raw in ("darwin", "mac", "macos", "osx") or raw.startswith("darwin")


# ---------------------------------------------------------------------------
# AXUIElement Hierarchy Parser & JXA Command Builder
# ---------------------------------------------------------------------------


def _extract_pair(raw: Any, key_a: str, key_b: str) -> tuple[float, float]:
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        try:
            return (float(raw[0]), float(raw[1]))
        except (TypeError, ValueError):
            return (0.0, 0.0)
    if isinstance(raw, Mapping):
        a = raw.get(key_a) if raw.get(key_a) is not None else (raw.get("w") if key_a == "width" else None)
        b = raw.get(key_b) if raw.get(key_b) is not None else (raw.get("h") if key_b == "height" else None)
        try:
            return (float(0.0 if a is None else a), float(0.0 if b is None else b))
        except (TypeError, ValueError):
            return (0.0, 0.0)
    return (0.0, 0.0)


_MACOS_ACTION_ALIASES: dict[str, str] = {
    "wheel_scroll": InputActionKind.WHEEL_SCROLL.value,
    "wheel": InputActionKind.WHEEL_SCROLL.value,
    "scroll": InputActionKind.WHEEL_SCROLL.value,
    "click": InputActionKind.LEFT_CLICK.value,
    "mouse_move": InputActionKind.MOVE.value,
    "drag_drop": InputActionKind.DRAG.value,
    "type_text": InputActionKind.TYPE_UNICODE.value,
    "text_input": InputActionKind.TYPE_UNICODE.value,
    "type": InputActionKind.TYPE_UNICODE.value,
    "input": InputActionKind.TYPE_UNICODE.value,
    "press_key": InputActionKind.KEY_PRESS.value,
    "press": InputActionKind.KEY_PRESS.value,
    "hotkey": InputActionKind.KEY_CHORD.value,
    "shortcut": InputActionKind.KEY_CHORD.value,
}
_MACOS_MODIFIERS: dict[str, str] = {
    "cmd": "command down", "command": "command down", "super": "command down", "meta": "command down",
    "ctrl": "control down", "control": "control down",
    "alt": "option down", "opt": "option down", "option": "option down",
    "shift": "shift down", "fn": "fn down",
}
_MACOS_KEYCODES: dict[str, int] = {
    "return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51, "backspace": 51,
    "escape": 53, "esc": 53, "left": 123, "right": 124, "down": 125, "up": 126,
}
_TEXT_ACTIONS = frozenset({InputActionKind.TYPE_UNICODE.value})
_KEY_ACTIONS = frozenset({
    InputActionKind.KEY_PRESS.value, InputActionKind.KEY_CHORD.value,
    InputActionKind.KEY_DOWN.value, InputActionKind.KEY_UP.value,
})
_POINTER_ACTIONS = frozenset({
    InputActionKind.MOVE.value, InputActionKind.LEFT_CLICK.value,
    InputActionKind.RIGHT_CLICK.value, InputActionKind.MIDDLE_CLICK.value,
    InputActionKind.DOUBLE_CLICK.value, InputActionKind.MOUSE_DOWN.value,
    InputActionKind.MOUSE_UP.value, InputActionKind.DRAG.value,
    InputActionKind.WHEEL_SCROLL.value,
})


def _compute_node_bounds_and_roi(
    logical: tuple[float, float, float, float],
    backing_scale: float,
    monitor: MonitorDpiGeometry | None,
) -> tuple[tuple[int, int, int, int], RoiNormMilli | None]:
    if monitor is not None:
        ox_pt, oy_pt = monitor.eff_logical_origin_x, monitor.eff_logical_origin_y
        sc = monitor.dpi_scale
        bx = monitor.origin_x + int(round((logical[0] - ox_pt) * sc))
        by = monitor.origin_y + int(round((logical[1] - oy_pt) * sc))
        bw = max(1, int(round(logical[2] * sc))) if logical[2] > 0.0 else 0
        bh = max(1, int(round(logical[3] * sc))) if logical[3] > 0.0 else 0
        bounds_px = (bx, by, bw, bh)
        roi: RoiNormMilli | None = None
        if logical[2] > 0.0 and logical[3] > 0.0:
            try:
                roi = px_box_to_roi_norm_milli(logical, monitor, space="logical", box_format="xywh")
            except ValueError:
                roi = None
        return bounds_px, roi
    s = points_to_backing_pixels(logical, backing_scale)
    return (int(s[0]), int(s[1]), int(s[2]), int(s[3])), None


def _build_node_from_mapping(
    raw: Mapping[str, Any], *, path_id: str, backing_scale: float, monitor: MonitorDpiGeometry | None,
) -> AccessibilityNode:
    pos_x, pos_y = _extract_pair(raw.get("AXPosition") or raw.get("position"), "x", "y")
    size_w, size_h = _extract_pair(raw.get("AXSize") or raw.get("size"), "width", "height")
    logical = (pos_x, pos_y, max(0.0, size_w), max(0.0, size_h))
    bounds_px, roi = _compute_node_bounds_and_roi(logical, backing_scale, monitor)
    enabled_raw = raw.get("AXEnabled", raw.get("enabled", True))
    focused_raw = raw.get("AXFocused", raw.get("focused", False))
    enabled = bool(enabled_raw) if not isinstance(enabled_raw, str) else (_coerce_opt_bool(enabled_raw) is not False)
    focused = bool(focused_raw) if not isinstance(focused_raw, str) else (_coerce_opt_bool(focused_raw) is True)
    pid_raw = raw.get("pid")
    pid = pid_raw if isinstance(pid_raw, int) and not isinstance(pid_raw, bool) else None
    raw_children = raw.get("children") or raw.get("AXChildren") or ()
    children = tuple(
        _build_node_from_mapping(c, path_id=f"{path_id}.{i}", backing_scale=backing_scale, monitor=monitor)
        for i, c in enumerate(raw_children) if isinstance(c, Mapping)
    ) if isinstance(raw_children, (list, tuple)) else ()
    attrs = {k: v for k, v in raw.items() if k not in _NODE_RESERVED_KEYS}
    attrs["logical_bounds_pt"] = logical
    return AccessibilityNode(
        node_id=str(raw.get("node_id") or f"ax-{path_id}"),
        role=str(raw.get("AXRole") or raw.get("role") or "AXUnknown"),
        name=str(raw.get("AXTitle") or raw.get("AXDescription") or raw.get("title") or raw.get("name") or ""),
        bounds_px=bounds_px, roi_norm_milli=roi,
        enabled=enabled, focused=focused, pid=pid, attributes=attrs, children=children,
    )


def _parse_ax_text_line(
    line: str, *, index: int, backing_scale: float, monitor: MonitorDpiGeometry | None,
) -> AccessibilityNode | None:
    match = _AX_LINE_RE.match(line)
    if not match:
        return None
    kv: dict[str, str] = {}
    for m in _AX_KV_RE.finditer(match.group("rest") or ""):
        val = next((m.group(g) for g in ("dq", "sq", "paren", "bare") if m.group(g) is not None), None)
        if val is not None:
            kv[m.group("key").lower()] = val.replace('\\"', '"')

    def _pair(token: str | None) -> tuple[float, float]:
        parts = [p.strip() for p in token.split(",")] if token else []
        if len(parts) < 2:
            return (0.0, 0.0)
        try:
            return (float(parts[0]), float(parts[1]))
        except ValueError:
            return (0.0, 0.0)

    px, py = _pair(kv.get("position") or kv.get("pos"))
    pw, ph = _pair(kv.get("size"))
    logical = (px, py, max(0.0, pw), max(0.0, ph))
    bounds_px, roi = _compute_node_bounds_and_roi(logical, backing_scale, monitor)
    enabled, focused = _coerce_opt_bool(kv.get("enabled")), _coerce_opt_bool(kv.get("focused"))
    pid_str = kv.get("pid")
    return AccessibilityNode(
        node_id=f"ax-{index}",
        role=match.group("role"),
        name=kv.get("title") or kv.get("description") or kv.get("desc") or kv.get("name") or "",
        bounds_px=bounds_px, roi_norm_milli=roi,
        enabled=True if enabled is None else enabled,
        focused=False if focused is None else focused,
        pid=int(pid_str) if pid_str and pid_str.isdigit() else None,
        attributes={"logical_bounds_pt": logical},
        children=(),
    )


def parse_ax_hierarchy(
    raw_output: str, *, monitor: MonitorDpiGeometry | None = None,
    backing_scale: float = 1.0, root_name: str = "ax_root",
) -> AccessibilityTreeSnapshot:
    """Parse macOS AXUIElement JSON or textual dump into an :class:`AccessibilityTreeSnapshot`.

    ``AXPosition``/``AXSize`` are reported in macOS logical points, so
    ``points_to_backing_pixels((x, y, w, h), backing_scale)`` converts them to
    physical backing pixels for ``bounds_px`` / ``roi_norm_milli``. When
    ``monitor.dpi_scale == backing_scale``, ``px_box_to_roi_norm_milli(logical,
    monitor, space="logical")`` equals the physical-space result.
    """
    scale = _require_backing_scale(backing_scale)
    text, captured = (raw_output or "").strip(), utc_now_iso()
    if not text:
        return AccessibilityTreeSnapshot(
            platform="macos", backend_name="macos_ax_screencapture", root_name=root_name,
            nodes=(), raw_format="empty", captured_utc=captured, metadata={"backing_scale": scale},
        )
    if text[0] in ("{", "["):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if payload is not None:
            resolved_root = root_name
            if isinstance(payload, list):
                raw_nodes: list[Any] = payload
            elif isinstance(payload, Mapping):
                resolved_root = str(payload.get("root_name") or payload.get("AXTitle") or payload.get("app") or root_name)
                if isinstance(payload.get("nodes"), list):
                    raw_nodes = payload["nodes"]
                elif isinstance(payload.get("children"), list):
                    raw_nodes = payload["children"]
                elif isinstance(payload.get("AXChildren"), list):
                    raw_nodes = payload["AXChildren"]
                else:
                    raw_nodes = [payload] if ("AXRole" in payload or "role" in payload) else []
            else:
                raw_nodes = []
            nodes = tuple(
                _build_node_from_mapping(item, path_id=str(i), backing_scale=scale, monitor=monitor)
                for i, item in enumerate(raw_nodes) if isinstance(item, Mapping)
            )
            return AccessibilityTreeSnapshot(
                platform="macos", backend_name="macos_ax_screencapture", root_name=resolved_root,
                nodes=nodes, raw_format="json", captured_utc=captured, metadata={"backing_scale": scale},
            )
    text_nodes = tuple(
        n for i, line in enumerate(text.splitlines())
        if line.strip() and (n := _parse_ax_text_line(line.strip(), index=i, backing_scale=scale, monitor=monitor)) is not None
    )
    return AccessibilityTreeSnapshot(
        platform="macos", backend_name="macos_ax_screencapture", root_name=root_name,
        nodes=text_nodes, raw_format="text", captured_utc=captured, metadata={"backing_scale": scale},
    )


def build_ax_jxa_command(app_name: str | int | None = None) -> tuple[str, ...]:
    """Build a safe ``osascript -l JavaScript -e ...`` command to query AXUIElement tree."""
    if isinstance(app_name, bool):
        raise ValueError(f"app_name must be str, int pid, or None, got bool {app_name!r}")
    if isinstance(app_name, int):
        selector = f"se.processes.whose({{unixId: {app_name}}})()"
    elif isinstance(app_name, str) and app_name.strip():
        selector = f"se.processes.whose({{name: {json.dumps(app_name)}}})()"
    else:
        selector = "se.processes.whose({frontmost: true})()"
    script = (
        "const se = Application('System Events');"
        "const attr = (el, k) => { try { return el.attributes.byName(k).value(); } catch (_) { return null; } };"
        f"const procs = {selector};"
        "const out = procs.map(p => ({AXRole: 'AXApplication', AXTitle: p.name(), pid: p.unixId(), "
        "children: p.windows().map(w => ({AXRole: 'AXWindow', AXTitle: w.title(), "
        "AXPosition: w.position(), AXSize: w.size(), "
        "AXEnabled: attr(w, 'AXEnabled'), AXFocused: attr(w, 'AXFocused')}))}));"
        "JSON.stringify({nodes: out});"
    )
    return ("osascript", "-l", "JavaScript", "-e", script)


# ---------------------------------------------------------------------------
# screencapture & CGEvent Command / Plan Builders
# ---------------------------------------------------------------------------


def build_screencapture_command(
    output_path: str, *, cg_window_id: int | None = None,
    region: tuple[int, int, int, int] | None = None,
    silent: bool = True, include_shadow: bool = False,
) -> tuple[str, ...]:
    """Build a safe ``screencapture`` argv tuple for non-focus-stealing capture."""
    if not isinstance(output_path, str) or not output_path.strip():
        raise ValueError(f"output_path must be a non-empty string, got {output_path!r}")
    validate_no_leading_dash(output_path, "output_path")
    if cg_window_id is not None and region is not None:
        raise ValueError("Specify either cg_window_id or region, not both.")
    argv: list[str] = ["screencapture"]
    if silent:
        argv.append("-x")
    if not include_shadow:
        argv.append("-o")
    if cg_window_id is not None:
        argv.extend(["-l", str(_require_positive_int(cg_window_id, "cg_window_id"))])
    elif region is not None:
        if not isinstance(region, (tuple, list)) or len(region) != 4:
            raise ValueError(f"region must be a 4-tuple (x, y, w, h), got {region!r}")
        rx, ry, rw, rh = region
        if any(isinstance(v, bool) or not isinstance(v, int) for v in (rx, ry, rw, rh)):
            raise ValueError(f"region values must be ints (not bool), got {region!r}")
        if rw <= 0 or rh <= 0:
            raise ValueError(f"region width and height must be > 0, got {region!r}")
        argv.extend(["-R", f"{rx},{ry},{rw},{rh}"])
    argv.append(output_path)
    return tuple(argv)


def _normalize_macos_action(action: str | InputActionKind) -> str:
    raw = action.value if isinstance(action, InputActionKind) else str(action).strip().lower()
    return _MACOS_ACTION_ALIASES.get(raw, raw)


def build_cgevent_action_plan(
    action: str, *, x: int | None = None, y: int | None = None,
    text: str | None = None, keys: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a structured CoreGraphics CGEvent descriptor + strict JXA argv (never widens intent)."""
    action_key = _normalize_macos_action(action)
    event_type, button = _CGEVENT_MAP.get(action_key, ("kCGEventCustom", None))
    cg_point: tuple[int, int] | None = None
    if x is not None and y is not None:
        if any(isinstance(v, bool) or not isinstance(v, int) for v in (x, y)):
            raise ValueError(f"x and y must be ints (not bool), got ({x!r}, {y!r})")
        cg_point = (x, y)
    keycode_names = [str(k).strip() for k in keys if str(k).strip()]

    supported_jxa = False
    jxa_argv: tuple[str, ...] = ()
    if action_key in _TEXT_ACTIONS:
        if keycode_names:
            raise ValueError(f"Action {action_key!r} rejects keys payload")
        jxa = f"const se = Application('System Events'); se.keystroke({json.dumps(str(text or ''))});"
        jxa_argv = ("osascript", "-l", "JavaScript", "-e", jxa)
        supported_jxa = True
    elif action_key in _KEY_ACTIONS:
        if action_key in {InputActionKind.KEY_DOWN.value, InputActionKind.KEY_UP.value}:
            supported_jxa = False
        else:
            mods: list[str] = []
            primary = ""
            if keycode_names:
                for tok in keycode_names[:-1]:
                    mapped = _MACOS_MODIFIERS.get(tok.lower())
                    if mapped is None:
                        raise ValueError(f"Unsupported macOS modifier in key_chord: {tok!r}")
                    if mapped not in mods:
                        mods.append(mapped)
                primary = keycode_names[-1]
            elif text:
                primary = str(text)
            else:
                raise ValueError(f"Action {action_key!r} requires key name or text")
            opts = f", {{using: {json.dumps(mods)}}}" if mods else ""
            keycode = _MACOS_KEYCODES.get(primary.lower())
            if keycode is not None:
                jxa = f"const se = Application('System Events'); se.keyCode({keycode}{opts});"
            else:
                jxa = f"const se = Application('System Events'); se.keystroke({json.dumps(primary)}{opts});"
            jxa_argv = ("osascript", "-l", "JavaScript", "-e", jxa)
            supported_jxa = True
    elif action_key in _POINTER_ACTIONS:
        if text is not None or keycode_names:
            raise ValueError(f"Pointer action {action_key!r} rejects text/keys payloads")
        supported_jxa = False
    else:
        if text is not None or keycode_names:
            raise ValueError(f"Non-keyboard action {action_key!r} rejects text/keys payloads")
        supported_jxa = False

    return {
        "action": action_key, "event_type": event_type, "cg_point": cg_point,
        "button": button, "unicode_text": text, "keycode_names": keycode_names,
        "supported_jxa": supported_jxa, "jxa_argv": jxa_argv,
    }


# ---------------------------------------------------------------------------
# Backend Implementation
# ---------------------------------------------------------------------------


class MacOsAxScreenCaptureBackend:
    """macOS Ghost Hands backend backed by AXUIElement, CGEvent & screencapture."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        which_fn: WhichFn | None = None,
        runner_fn: RunnerFn | None = None,
        tcc_probe_fn: Callable[[], Mapping[str, bool | None]] | None = None,
        kill_switch_path: str | Path | None = None,
        repo_root: str | Path | None = None,
        policy: TierPolicy | None = None,
        ops_dir: str | Path | None = None,
        platform_override: str | None = None,
        macos_version: str | None = None,
    ) -> None:
        self._env = dict(env) if env is not None else dict(os.environ)
        self._which_fn: WhichFn = which_fn if which_fn is not None else shutil.which
        self._runner_fn: RunnerFn | None = runner_fn
        self._tcc_probe_fn = tcc_probe_fn
        self.repo_root: Path | None = Path(repo_root) if repo_root is not None else None
        self.kill_switch_path: Path = resolve_kill_switch_path(repo_root=self.repo_root, kill_switch_path=kill_switch_path)
        self.policy: TierPolicy = policy if policy is not None else TierPolicy(kill_switch_path=self.kill_switch_path)
        self.ops_dir: Path | None = Path(ops_dir) if ops_dir is not None else None
        self._platform_override = platform_override
        self._macos_version_override = macos_version

    @property
    def platform(self) -> str:
        return "macos"

    @property
    def backend_name(self) -> str:
        return "macos_ax_screencapture"

    @property
    def _is_darwin(self) -> bool:
        return _is_darwin_platform(self._platform_override)

    def _effective_macos_version(self) -> str:
        if self._macos_version_override is not None:
            return self._macos_version_override
        if self._is_darwin:
            try:
                return platform.mac_ver()[0] or ""
            except Exception:
                return ""
        return ""

    def tcc_preflight(
        self, *, tcc_probe_fn: Callable[[], Mapping[str, bool | None]] | None = None,
    ) -> TccPreflightReport:
        """Check macOS TCC Accessibility and Screen Recording permissions."""
        probe = tcc_probe_fn if tcc_probe_fn is not None else self._tcc_probe_fn
        is_darwin = self._is_darwin
        hints: list[str] = []
        errors: list[str] = []

        if probe is not None:
            try:
                result = probe()
                ax_ok = _coerce_opt_bool(result.get("accessibility_trusted"))
                sc_ok = _coerce_opt_bool(result.get("screen_capture_allowed"))
            except Exception as exc:
                return TccPreflightReport(
                    is_darwin=is_darwin, accessibility_trusted=None, screen_capture_allowed=None,
                    all_granted=False, method="injected_probe",
                    remediation_hints=(_HINT_AX, _HINT_SC), errors=(f"injected_probe_error: {exc}",),
                )
            method = "injected_probe"
        elif not is_darwin:
            return TccPreflightReport(
                is_darwin=False, accessibility_trusted=None, screen_capture_allowed=None,
                all_granted=False, method="non_darwin_skipped", remediation_hints=(_HINT_NON_DARWIN,),
            )
        else:
            ax_ok = sc_ok = None
            method = "ctypes_coregraphics_applicationservices"
            for fw_path, symbol, label in (
                (_APP_SERVICES_FW, "AXIsProcessTrusted", "ax"),
                (_CORE_GRAPHICS_FW, "CGPreflightScreenCaptureAccess", "sc"),
            ):
                try:
                    lib = ctypes.cdll.LoadLibrary(fw_path)
                    fn = getattr(lib, symbol)
                    fn.restype = ctypes.c_bool
                    if label == "ax":
                        ax_ok = bool(fn())
                    else:
                        sc_ok = bool(fn())
                except (OSError, AttributeError) as exc:
                    errors.append(f"{symbol}: {exc}")
        if ax_ok is False:
            hints.append(_HINT_AX)
        if sc_ok is False:
            hints.append(_HINT_SC)
        return TccPreflightReport(
            is_darwin=is_darwin, accessibility_trusted=ax_ok, screen_capture_allowed=sc_ok,
            all_granted=(ax_ok is True and sc_ok is True), method=method,
            remediation_hints=tuple(hints), errors=tuple(errors),
        )

    def probe_capabilities(self) -> PlatformCapabilityReport:
        """Probe macOS tools, TCC permissions, and ScreenCaptureKit support."""
        tools = {name: bool(self._which_fn(name)) for name in MACOS_PROBE_TOOLS}
        macos_ver = self._effective_macos_version()
        sck = bool((self._is_darwin or self._macos_version_override is not None) and _parse_macos_version_tuple(macos_ver) >= (12, 3))
        tools["screencapturekit"] = sck
        tcc = self.tcc_preflight()
        is_darwin = self._is_darwin
        notes = list(tcc.remediation_hints)
        if not is_darwin:
            notes.append("Running off-macOS host; native AX/CGEvent/screencapture execution unavailable.")
        return PlatformCapabilityReport(
            platform=self.platform, backend_name=self.backend_name,
            session_type="quartz_window_server" if is_darwin else "unavailable",
            available=bool(is_darwin and tools["screencapture"] and tcc.screen_capture_allowed is True),
            display_server="coregraphics_quartz" if is_darwin else "none",
            accessibility_available=bool(is_darwin and tcc.accessibility_trusted is True),
            capture_available=bool(is_darwin and (tools["screencapture"] or sck) and tcc.screen_capture_allowed is True),
            actuation_available=bool(is_darwin and tools["osascript"] and tcc.accessibility_trusted is True),
            isolated_session_available=bool(is_darwin and tools["screencapture"] and tcc.screen_capture_allowed is True),
            tools=tools, notes=tuple(notes),
            metadata={"macos_version": macos_ver, "screencapturekit_supported": sck, "tcc": tcc.to_dict()},
        )

    def normalize_roi_milli(
        self, box: Sequence[int | float], monitor: MonitorDpiGeometry,
        *, space: str = "physical", box_format: str = "xywh",
    ) -> RoiNormMilli:
        return normalize_roi_milli(box, monitor, space=space, box_format=box_format)

    def denormalize_roi_milli(
        self, roi: RoiNormMilli, monitor: MonitorDpiGeometry,
        *, space: str = "physical", box_format: str = "xywh",
    ) -> tuple[int, int, int, int]:
        return denormalize_roi_milli(roi, monitor, space=space, box_format=box_format)

    def inspect_accessibility_tree(
        self, target: str | int | None = None, *, monitor: MonitorDpiGeometry | None = None,
    ) -> AccessibilityTreeSnapshot:
        """Inspect AXUIElement tree via safe JXA ``osascript`` probe."""
        check_kill_switch_fail_closed(self.kill_switch_path, "macos.inspect_accessibility_tree")
        if isinstance(target, bool) or isinstance(target, float):
            raise ValueError(f"target must be str, int pid, or None, got {target!r}")
        selector_target: str | int | None = target if isinstance(target, int) else (
            target.strip() if isinstance(target, str) and target.strip() else None
        )
        scale = monitor.dpi_scale if monitor is not None else 1.0
        root_name = str(selector_target) if selector_target is not None else "ax_root"
        cmd = build_ax_jxa_command(selector_target)
        if self._runner_fn is None and not (self._is_darwin and bool(self._which_fn("osascript"))):
            return AccessibilityTreeSnapshot(
                platform=self.platform, backend_name=self.backend_name, root_name=root_name,
                nodes=(), raw_format="unavailable", captured_utc=utc_now_iso(),
                notes=("osascript unavailable on non-darwin host without injected runner_fn.",),
                metadata={"command": list(cmd), "backing_scale": scale},
            )
        res: SubprocessResult = invoke_runner_safe(cmd, runner_fn=self._runner_fn, env=self._env)
        if res.returncode != 0:
            return AccessibilityTreeSnapshot(
                platform=self.platform, backend_name=self.backend_name, root_name=root_name,
                nodes=(), raw_format="error", captured_utc=utc_now_iso(),
                notes=(res.stderr.strip() or f"osascript exited with code {res.returncode}",),
                metadata={"command": list(cmd), "returncode": res.returncode, "backing_scale": scale},
            )
        return parse_ax_hierarchy(res.stdout, monitor=monitor, backing_scale=scale, root_name=root_name)

    def plan_isolated_session(
        self, *, display_id: str | None = None, width_px: int = 1920,
        height_px: int = 1080, tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
    ) -> IsolatedSessionPlan:
        """Plan non-focus-stealing macOS window-scoped capture or virtual display session."""
        tier_str = tier.value if isinstance(tier, DesktopTier) else str(tier)
        strategy = "macos_virtual_display" if (display_id and "virtual" in display_id.lower()) else "macos_window_scoped_capture"
        return IsolatedSessionPlan(
            platform=self.platform, backend_name=self.backend_name, tier=tier_str,
            strategy=strategy, display_id=display_id or "cg-main-display",
            command=("screencapture", "-x", "-o", "-l", "<cg_window_id>", "<private_capture.png>"),
            env_overrides={}, available=bool(self._is_darwin and self._which_fn("screencapture")),
            notes=(f"Target geometry {width_px}x{height_px}; non-focus-stealing capture via screencapture -x -l / ScreenCaptureKit.",),
        )

    def capture_screen(
        self, output_path: str | Path, *, window_id: int | str | None = None,
        monitor: MonitorDpiGeometry | None = None, execute: bool = False,
    ) -> CaptureReceipt:
        """Capture screen or CGWindowID with fail-closed kill-switch & privacy rail."""
        check_kill_switch_fail_closed(self.kill_switch_path, "macos.capture_screen")
        validated = validate_capture_output(output_path, repo_root=self.repo_root)
        cg_window_id: int | None = None
        if window_id is not None:
            if isinstance(window_id, bool) or isinstance(window_id, float):
                raise ValueError(f"window_id must be a positive int, got {window_id!r}")
            if isinstance(window_id, str):
                stripped = window_id.strip()
                if not stripped.isdigit():
                    raise ValueError(f"window_id must be a positive int, got {window_id!r}")
                cg_window_id = _require_positive_int(int(stripped), "window_id")
            elif isinstance(window_id, int):
                cg_window_id = _require_positive_int(window_id, "window_id")
            else:
                raise ValueError(f"window_id must be a positive int, got {window_id!r}")
        cmd = build_screencapture_command(str(validated), cg_window_id=cg_window_id, silent=True)
        strategy = "macos_window_scoped_capture" if cg_window_id is not None else "macos_full_display_capture"
        scale = monitor.dpi_scale if monitor is not None else 1.0
        w_px, h_px = (None, None) if cg_window_id is not None else ((monitor.width_px, monitor.height_px) if monitor is not None else (None, None))
        if not execute:
            return CaptureReceipt(
                platform=self.platform, backend_name=self.backend_name, ok=False,
                output_path=str(validated), command=cmd, strategy=strategy, window_id=cg_window_id,
                dry_run=True, width_px=w_px, height_px=h_px, backing_scale=scale,
                notes=("Dry-run capture plan generated without executing screencapture.",),
                metadata={}, error="NOT_IMPLEMENTED_ON_OS",
            )
        res = invoke_runner_safe(cmd, runner_fn=self._runner_fn, env=self._env)
        ok = res.returncode == 0
        notes: list[str] = [res.stderr.strip()] if res.stderr.strip() else []
        if ok:
            art_ok, art_note = verify_capture_artifact(validated)
            if not art_ok:
                ok = False
                notes.append(art_note)
        return CaptureReceipt(
            platform=self.platform, backend_name=self.backend_name, ok=ok,
            output_path=str(validated), command=cmd, strategy=strategy, window_id=cg_window_id,
            dry_run=False, width_px=w_px, height_px=h_px, backing_scale=scale,
            notes=tuple(notes), metadata={"returncode": res.returncode},
        )

    def perform_action(
        self, action: str | InputActionKind, target: str = "", *,
        surface: str = "desktop", context: Mapping[str, Any] | None = None,
        x: int | None = None, y: int | None = None, text: str | None = None,
        keys: Sequence[str] = (), monitor: MonitorDpiGeometry | None = None,
        execute: bool = False, arm_foreground_copilot: bool | None = None,
    ) -> ActuationReceipt:
        """Enforce fail-closed kill-switch & TierPolicy, then plan or dispatch strict CGEvent action."""
        action_str = _normalize_macos_action(action)
        decision = enforce_action_policy(
            self.policy, self.kill_switch_path, action_str, target,
            surface=surface, context=context, arm_foreground_copilot=arm_foreground_copilot,
        )
        if decision.rule_id == "TIER_A_DESKTOP_PROBE":
            if text is not None or keys:
                raise ValueError(f"Read-only probe action {action_str!r} rejects text/keys payloads")
            return ActuationReceipt(
                platform=self.platform, backend_name=self.backend_name, ok=False,
                action=action_str, target=target, tier=decision.tier, allowed=decision.allowed,
                dispatched=False, dry_run=not execute, command=(),
                policy_rule_id=decision.rule_id,
                reason="read-only probe action cannot execute via perform_action; use capture_screen() or inspect_accessibility_tree()",
                metadata={"read_only_probe": True},
            )
        plan = build_cgevent_action_plan(action_str, x=x, y=y, text=text, keys=keys)
        cmd: tuple[str, ...] = tuple(plan["jxa_argv"])
        meta: dict[str, Any] = {
            "event_type": plan["event_type"], "cg_point": plan["cg_point"],
            "button": plan["button"], "supported_jxa": plan["supported_jxa"],
            "backing_scale": monitor.dpi_scale if monitor is not None else 1.0,
        }
        if not plan["supported_jxa"]:
            if not execute:
                return ActuationReceipt(
                    platform=self.platform, backend_name=self.backend_name, ok=False,
                    action=action_str, target=target, tier=decision.tier, allowed=decision.allowed,
                    dispatched=False, dry_run=True, command=(), policy_rule_id=decision.rule_id,
                    reason="CGEvent plan generated (dry-run); native CoreGraphics/Swift dispatcher required for execution",
                    metadata=meta, error="NOT_IMPLEMENTED_ON_OS",
                )
            return ActuationReceipt(
                platform=self.platform, backend_name=self.backend_name, ok=False,
                action=action_str, target=target, tier=decision.tier, allowed=decision.allowed,
                dispatched=False, dry_run=False, command=(), policy_rule_id=decision.rule_id,
                reason="CGEvent pointer/gesture dispatch is not implemented via JXA stub; native CoreGraphics/Swift dispatcher required",
                metadata=meta, error="NOT_IMPLEMENTED_ON_OS",
            )
        if not execute:
            return ActuationReceipt(
                platform=self.platform, backend_name=self.backend_name, ok=False,
                action=action_str, target=target, tier=decision.tier, allowed=decision.allowed,
                dispatched=False, dry_run=True, command=cmd, policy_rule_id=decision.rule_id,
                reason=decision.reason, metadata=meta, error="NOT_IMPLEMENTED_ON_OS",
            )
        res = invoke_runner_safe(cmd, runner_fn=self._runner_fn, env=self._env)
        meta["returncode"] = res.returncode
        ok = res.returncode == 0
        return ActuationReceipt(
            platform=self.platform, backend_name=self.backend_name, ok=ok,
            action=action_str, target=target, tier=decision.tier, allowed=decision.allowed,
            dispatched=ok, dry_run=False, command=cmd, policy_rule_id=decision.rule_id,
            reason=decision.reason if ok else (res.stderr.strip() or f"exit {res.returncode}"),
            metadata=meta,
        )

    def self_test(self) -> BackendSelfTestResult:
        """Run non-destructive capability, TCC, Retina, AX parser, and command checks."""
        check_kill_switch_fail_closed(self.kill_switch_path, "macos.self_test")
        checks: dict[str, bool] = {}
        errors: list[str] = []
        cap = self.probe_capabilities()
        checks["probe_capabilities"] = isinstance(cap, PlatformCapabilityReport)
        checks["tcc_preflight"] = isinstance(self.tcc_preflight(), TccPreflightReport)
        plan = self.plan_isolated_session()
        checks["plan_isolated_session"] = isinstance(plan, IsolatedSessionPlan)

        try:
            retina_ok = True
            for scale in (2.0, 3.0):
                mon = MonitorDpiGeometry(
                    monitor_id=f"retina-{int(scale)}x", origin_x=0, origin_y=0,
                    width_px=int(1440 * scale), height_px=int(900 * scale), dpi_scale=scale,
                )
                pt_box = (100, 200, 80, 40)
                px_box = points_to_backing_pixels(pt_box, scale)
                if backing_pixels_to_points(px_box, scale) != pt_box:
                    retina_ok = False
                roi_px = self.normalize_roi_milli(px_box, mon, space="physical")
                roi_pt = self.normalize_roi_milli(pt_box, mon, space="logical")
                if roi_px != roi_pt or len(self.denormalize_roi_milli(roi_px, mon, space="physical")) != 4:
                    retina_ok = False
            checks["retina_backing_scale_roundtrip"] = retina_ok
        except Exception as exc:
            checks["retina_backing_scale_roundtrip"] = False
            errors.append(f"retina_backing_scale_roundtrip: {exc}")

        try:
            snap = parse_ax_hierarchy(
                'AXButton title="OK" position=(100,200) size=(80,30) enabled=true focused=false',
                backing_scale=2.0,
            )
            checks["parse_ax_hierarchy_smoke"] = (
                len(snap.nodes) == 1 and snap.nodes[0].role == "AXButton"
                and snap.nodes[0].name == "OK" and snap.nodes[0].bounds_px == (200, 400, 160, 60)
            )
        except Exception as exc:
            checks["parse_ax_hierarchy_smoke"] = False
            errors.append(f"parse_ax_hierarchy_smoke: {exc}")

        try:
            cmd = build_screencapture_command("capture.png", cg_window_id=42, silent=True)
            rejected = False
            try:
                build_screencapture_command("capture.png", cg_window_id=0)
            except ValueError:
                rejected = True
            checks["screencapture_command_validation"] = (
                cmd == ("screencapture", "-x", "-o", "-l", "42", "capture.png") and rejected
            )
        except Exception as exc:
            checks["screencapture_command_validation"] = False
            errors.append(f"screencapture_command_validation: {exc}")

        ok = all(checks.values()) and not errors
        live_avail = bool(cap.available)
        contract, effect = emit_backend_decision_event(
            action="macos_backend_self_test", consumer_id="fractalpus.ghost_hands.backends",
            activation_mechanism="self_test", before="unverified",
            after="verified" if ok else "degraded",
            receipt_id=f"macos-selftest-{utc_now_iso()}", organ_id=ORGAN_ID,
            effective=(ok and live_avail),
            provenance="live_execution" if live_avail else "dry_run",
            ops_dir=self.ops_dir,
            detail={"checks": checks, "error_count": len(errors), "available": live_avail},
        )
        return BackendSelfTestResult(
            platform=self.platform, backend_name=self.backend_name, ok=ok,
            checks=checks, errors=tuple(errors), capability_report=cap,
            isolated_session_plan=plan, decision_contract=contract, decision_effect=effect,
        )
