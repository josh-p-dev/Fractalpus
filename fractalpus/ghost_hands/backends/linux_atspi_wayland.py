"""Linux AT-SPI2 / Wayland / X11 Ghost Hands platform backend.

Pure Python 3.10+ stdlib + internal Fractalpus imports only.
Provides display-server probing (Wayland, X11, headless), PipeWire ScreenCast
portal introspection, AT-SPI2 tree parsing (JSON and textual ``gdbus``/``busctl``
output), argv-only capture and actuation command builders, isolated
``weston``/``Xvfb`` session planning, ``xrandr`` monitor parsing,
fractional-DPI ``RoiNormMilli`` scaling, and fail-closed kill-switch,
privacy-rail, and Tier-A/Tier-B policy enforcement.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.backends import (
    AccessibilityNode, AccessibilityTreeSnapshot, ActuationReceipt,
    BackendSelfTestResult, CaptureReceipt, IsolatedSessionPlan,
    PlatformCapabilityReport, RunnerFn, SubprocessResult, WhichFn,
    check_kill_switch_fail_closed, emit_backend_decision_event,
    enforce_action_policy, invoke_runner_safe, resolve_kill_switch_path,
    utc_now_iso, validate_capture_output, validate_capture_window_id,
    validate_no_leading_dash, verify_capture_artifact,
)
from fractalpus.ghost_hands.desktop_matrix import DesktopTier, InputActionKind
from fractalpus.ghost_hands.gta1_grounding_judge import (
    MonitorDpiGeometry, RoiNormMilli,
    px_box_to_roi_norm_milli, roi_norm_milli_to_px_box,
)
from fractalpus.ghost_hands.tier_policy import TierPolicy

ORGAN_ID: str = "fractalpus.ghost_hands.backends.linux_atspi_wayland"
BACKEND_NAME: str = "linux_atspi_wayland"
PLATFORM_NAME: str = "linux"

LINUX_PROBE_TOOLS: tuple[str, ...] = (
    "gdbus", "busctl", "grim", "ydotool", "wtype",
    "xrandr", "xdotool", "import", "Xvfb", "weston",
)

_PORTAL_DEST = "org.freedesktop.portal.Desktop"
_PORTAL_PATH = "/org/freedesktop/portal/desktop"
_PORTAL_SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
_ATSPI_BUS_DEST = "org.a11y.Bus"
_ATSPI_BUS_PATH = "/org/a11y/bus"
_ATSPI_ACCESSIBLE_IFACE = "org.a11y.atspi.Accessible"
_PORTAL_INTROSPECT_ARGV: tuple[str, ...] = (
    "gdbus", "introspect", "--session", "--dest", _PORTAL_DEST, "--object-path", _PORTAL_PATH,
)

_XRANDR_LINE_RE = re.compile(
    r"^(?P<name>\S+)\s+connected\s+(?:primary\s+)?(?P<w>\d+)x(?P<h>\d+)(?P<ox>[+-]\d+)(?P<oy>[+-]\d+)",
)
_TEXT_NODE_RE = re.compile(
    r"node=(?P<node_id>\S+)(?:\s+role=(?P<role>.*?))?(?=\s+(?:name|extents|bounds|enabled|focused|pid)=|$)",
)
_KV_NAME_RE = re.compile(r'\bname=(?:"(?P<dq>[^"]*)"|\'(?P<sq>[^\']*)\'|(?P<bare>\S+))')
_KV_EXTENTS_RE = re.compile(r"\b(?:extents|bounds)=[\(\[]\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*[\)\]]")
_KV_PID_RE = re.compile(r"\bpid=(\d+)\b")
_FALLBACK_EXTENTS_RE = re.compile(r"[\(\[]\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*[\)\]]")

_WAYLAND_BUTTON_CODES: dict[str, tuple[str, ...]] = {
    InputActionKind.LEFT_CLICK.value: ("ydotool", "click", "0xC0"),
    InputActionKind.RIGHT_CLICK.value: ("ydotool", "click", "0xC1"),
    InputActionKind.MIDDLE_CLICK.value: ("ydotool", "click", "0xC2"),
    InputActionKind.DOUBLE_CLICK.value: ("ydotool", "click", "--repeat", "2", "0xC0"),
    InputActionKind.MOUSE_DOWN.value: ("ydotool", "click", "0x40"),
    InputActionKind.MOUSE_UP.value: ("ydotool", "click", "0x80"),
}
_X11_BUTTON_CODES: dict[str, tuple[str, ...]] = {
    InputActionKind.LEFT_CLICK.value: ("xdotool", "click", "1"),
    InputActionKind.RIGHT_CLICK.value: ("xdotool", "click", "3"),
    InputActionKind.MIDDLE_CLICK.value: ("xdotool", "click", "2"),
    InputActionKind.DOUBLE_CLICK.value: ("xdotool", "click", "--repeat", "2", "1"),
    InputActionKind.MOUSE_DOWN.value: ("xdotool", "mousedown", "1"),
    InputActionKind.MOUSE_UP.value: ("xdotool", "mouseup", "1"),
}

__all__ = [
    "ORGAN_ID", "LINUX_PROBE_TOOLS", "detect_display_server",
    "parse_xrandr_monitors", "build_atspi_probe_command", "parse_atspi_tree",
    "build_capture_command", "build_actuation_command", "LinuxAtSpiWaylandBackend",
]


def detect_display_server(env: Mapping[str, str] | None = None) -> str:
    """Detect Linux display server (``"wayland"``, ``"x11"``, or ``"headless"``)."""
    source = env if env is not None else os.environ
    xdg_type = str(source.get("XDG_SESSION_TYPE", "") or "").strip().lower()
    if str(source.get("WAYLAND_DISPLAY", "") or "").strip() or xdg_type == "wayland":
        return "wayland"
    if str(source.get("DISPLAY", "") or "").strip() or xdg_type == "x11":
        return "x11"
    return "headless"


def _validate_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def _validate_geometry(geometry: tuple[int, int, int, int] | None) -> tuple[int, int, int, int] | None:
    if geometry is None:
        return None
    if len(geometry) != 4:
        raise ValueError(f"geometry must be a 4-tuple (x, y, w, h), got {geometry!r}")
    x, y, w, h = geometry
    for label, val in (("x", x), ("y", y), ("w", w), ("h", h)):
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError(f"geometry.{label} must be an int, got {val!r}")
    if w <= 0 or h <= 0:
        raise ValueError(f"geometry width and height must be > 0, got {w}x{h}")
    return (x, y, w, h)


def parse_xrandr_monitors(
    output: str, *, scale_overrides: Mapping[str, float] | None = None,
) -> list[MonitorDpiGeometry]:
    """Parse ``xrandr --query`` output into :class:`MonitorDpiGeometry` objects."""
    monitors: list[MonitorDpiGeometry] = []
    overrides = scale_overrides or {}
    for raw_line in (output or "").splitlines():
        match = _XRANDR_LINE_RE.match(raw_line.strip())
        if not match:
            continue
        name = match.group("name")
        w, h = int(match.group("w")), int(match.group("h"))
        if w <= 0 or h <= 0:
            continue
        monitors.append(MonitorDpiGeometry(
            monitor_id=name, origin_x=int(match.group("ox")), origin_y=int(match.group("oy")),
            width_px=w, height_px=h, dpi_scale=float(overrides.get(name, 1.0)),
        ))
    return monitors


def _extract_bounds(raw: Any) -> tuple[int, int, int, int]:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
    if isinstance(raw, Mapping):
        return (
            int(raw.get("x", raw.get("left", 0))), int(raw.get("y", raw.get("top", 0))),
            int(raw.get("w", raw.get("width", 0))), int(raw.get("h", raw.get("height", 0))),
        )
    return (0, 0, 0, 0)


def _compute_roi_or_none(bounds: tuple[int, int, int, int], monitor: MonitorDpiGeometry | None) -> RoiNormMilli | None:
    if monitor is None or bounds[2] <= 0 or bounds[3] <= 0:
        return None
    try:
        return px_box_to_roi_norm_milli(bounds, monitor, space="physical", box_format="xywh")
    except ValueError:
        return None


def _extract_name_kv(text: str) -> str:
    m = _KV_NAME_RE.search(text)
    if not m:
        return ""
    for grp in ("dq", "sq", "bare"):
        if m.group(grp) is not None:
            return m.group(grp)
    return ""


def _parse_json_node(data: Mapping[str, Any], *, index: int, monitor: MonitorDpiGeometry | None) -> AccessibilityNode:
    bounds = _extract_bounds(data.get("bounds", data.get("extents", (0, 0, 0, 0))))
    raw_pid = data.get("pid")
    pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
    raw_attrs = data.get("attributes")
    raw_children = data.get("children")
    children = tuple(
        _parse_json_node(c, index=ci, monitor=monitor)
        for ci, c in enumerate(raw_children) if isinstance(c, Mapping)
    ) if isinstance(raw_children, list) else ()
    return AccessibilityNode(
        node_id=str(data.get("node_id", data.get("id", f"node_{index}"))),
        role=str(data.get("role", "unknown")),
        name=str(data.get("name", "")),
        bounds_px=bounds,
        roi_norm_milli=_compute_roi_or_none(bounds, monitor),
        enabled=bool(data.get("enabled", True)),
        focused=bool(data.get("focused", False)),
        pid=pid,
        attributes=dict(raw_attrs) if isinstance(raw_attrs, Mapping) else {},
        children=children,
    )


def _parse_text_atspi_line(line: str, *, index: int, monitor: MonitorDpiGeometry | None) -> AccessibilityNode | None:
    stripped = line.strip()
    if not stripped:
        return None
    node_m = _TEXT_NODE_RE.search(stripped)
    if node_m:
        ext_m = _KV_EXTENTS_RE.search(stripped)
        bounds = tuple(int(ext_m.group(i)) for i in range(1, 5)) if ext_m else (0, 0, 0, 0)
        en_m = re.search(r"\benabled=(true|false|1|0)\b", stripped, re.IGNORECASE)
        fo_m = re.search(r"\bfocused=(true|false|1|0)\b", stripped, re.IGNORECASE)
        pid_m = _KV_PID_RE.search(stripped)
        return AccessibilityNode(
            node_id=node_m.group("node_id"),
            role=(node_m.group("role") or "unknown").strip() or "unknown",
            name=_extract_name_kv(stripped),
            bounds_px=bounds,  # type: ignore[arg-type]
            roi_norm_milli=_compute_roi_or_none(bounds, monitor),  # type: ignore[arg-type]
            enabled=(en_m.group(1).lower() in {"true", "1"}) if en_m else True,
            focused=(fo_m.group(1).lower() in {"true", "1"}) if fo_m else False,
            pid=int(pid_m.group(1)) if pid_m else None,
        )
    fb_m = _FALLBACK_EXTENTS_RE.search(stripped)
    if fb_m:
        bounds = (int(fb_m.group(1)), int(fb_m.group(2)), int(fb_m.group(3)), int(fb_m.group(4)))
        role_m = re.search(r"\brole=([A-Za-z0-9_.:-]+)", stripped)
        return AccessibilityNode(
            node_id=f"atspi_extents_{index}",
            role=role_m.group(1) if role_m else "unknown",
            name=_extract_name_kv(stripped),
            bounds_px=bounds,
            roi_norm_milli=_compute_roi_or_none(bounds, monitor),
        )
    return None


def parse_atspi_tree(
    raw_output: str, *, monitor: MonitorDpiGeometry | None = None, root_name: str = "atspi_root",
) -> AccessibilityTreeSnapshot:
    """Parse AT-SPI2 JSON or textual ``gdbus``/``busctl`` output into a snapshot."""
    text = (raw_output or "").strip()
    captured = utc_now_iso()
    if not text:
        return AccessibilityTreeSnapshot(
            platform=PLATFORM_NAME, backend_name=BACKEND_NAME, root_name=root_name,
            nodes=(), raw_format="empty", captured_utc=captured, notes=("empty AT-SPI2 output",),
        )
    if text[0] in "{[":
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if payload is not None:
            resolved_root = root_name
            metadata: dict[str, Any] = {}
            if isinstance(payload, dict):
                if isinstance(payload.get("root_name"), str) and payload["root_name"].strip():
                    resolved_root = payload["root_name"].strip()
                raw_nodes = payload["nodes"] if isinstance(payload.get("nodes"), list) else (
                    [payload] if any(k in payload for k in ("role", "name", "node_id", "id")) else []
                )
                if isinstance(payload.get("metadata"), Mapping):
                    metadata = dict(payload["metadata"])
            else:
                raw_nodes = payload if isinstance(payload, list) else []
            nodes = tuple(_parse_json_node(x, index=i, monitor=monitor) for i, x in enumerate(raw_nodes) if isinstance(x, Mapping))
            return AccessibilityTreeSnapshot(
                platform=PLATFORM_NAME, backend_name=BACKEND_NAME, root_name=resolved_root,
                nodes=nodes, raw_format="json", captured_utc=captured, metadata=metadata,
            )
    parsed = tuple(
        n for i, line in enumerate(text.splitlines())
        if (n := _parse_text_atspi_line(line, index=i, monitor=monitor)) is not None
    )
    return AccessibilityTreeSnapshot(
        platform=PLATFORM_NAME, backend_name=BACKEND_NAME, root_name=root_name,
        nodes=parsed, raw_format="text", captured_utc=captured,
        notes=() if parsed else ("no AT-SPI2 nodes matched textual output",),
    )


_DBUS_OBJECT_PATH_RE = re.compile(r"^/[A-Za-z0-9_/]+$")


def _validate_dbus_object_path(path: str) -> str:
    if not _DBUS_OBJECT_PATH_RE.match(path):
        raise ValueError(f"invalid D-Bus object path: {path!r}")
    return path


def build_atspi_probe_command(tool: str = "gdbus", target: str | int | None = None) -> tuple[str, ...]:
    """Build an argv-only AT-SPI2 probe command targeting ``org.a11y.Bus``/``org.a11y.atspi``."""
    selected = tool.strip().lower()
    if target is not None and isinstance(target, str) and target.strip():
        obj_path = _validate_dbus_object_path(target.strip())
    else:
        obj_path = None
    if selected == "gdbus":
        if obj_path is not None:
            return ("gdbus", "introspect", "--session", "--dest", _ATSPI_BUS_DEST, "--object-path", obj_path)
        return (
            "gdbus", "call", "--session", "--dest", _ATSPI_BUS_DEST,
            "--object-path", _ATSPI_BUS_PATH, "--method", f"{_ATSPI_BUS_DEST}.GetAddress",
        )
    if selected == "busctl":
        return ("busctl", "--user", "introspect", _ATSPI_BUS_DEST, obj_path or _ATSPI_BUS_PATH, _ATSPI_ACCESSIBLE_IFACE)
    raise ValueError(f"unsupported AT-SPI2 probe tool: {tool!r}; expected 'gdbus' or 'busctl'")


def build_capture_command(
    output_path: str, *, display_server: str, window_id: int | str | None = None,
    geometry: tuple[int, int, int, int] | None = None, use_portal: bool = False,
) -> tuple[str, tuple[str, ...]]:
    """Build a Wayland/X11 screen capture argv tuple (no shell invocation)."""
    validate_no_leading_dash(output_path, "output_path")
    safe_win_id = validate_capture_window_id(window_id)
    geom = _validate_geometry(geometry)
    server = display_server.strip().lower()
    if server in {"wayland", "headless"}:
        if safe_win_id is not None:
            raise ValueError("Wayland grim capture does not support window_id scoping; refusing to widen capture to full display")
        if use_portal:
            return ("pipewire_screencast", (
                "gdbus", "call", "--session", "--dest", _PORTAL_DEST, "--object-path", _PORTAL_PATH,
                "--method", f"{_PORTAL_SCREENCAST_IFACE}.CreateSession",
                "{'session_handle_token': <'fractalpus_capture'>}",
            ))
        if geom is not None:
            x, y, w, h = geom
            return ("grim", ("grim", "-g", f"{x},{y} {w}x{h}", output_path))
        return ("grim", ("grim", output_path))
    if server == "x11":
        win = str(safe_win_id) if safe_win_id is not None else "root"
        if geom is not None:
            x, y, w, h = geom
            return ("import", ("import", "-window", win, "-crop", f"{w}x{h}{x:+d}{y:+d}", output_path))
        return ("import", ("import", "-window", win, output_path))
    raise ValueError(f"unsupported display_server: {display_server!r}")


_ACTION_ALIASES: dict[str, str] = {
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


def _normalize_action_name(action: str | InputActionKind) -> str:
    if isinstance(action, InputActionKind):
        return action.value
    cleaned = str(action).strip().lower()
    return _ACTION_ALIASES.get(cleaned, cleaned)


def build_actuation_command(
    action: str, *, display_server: str, x: int | None = None, y: int | None = None,
    to_x: int | None = None, to_y: int | None = None,
    text: str | None = None, keys: Sequence[str] = (), which_map: Mapping[str, bool] | None = None,
) -> tuple[str, ...]:
    """Build a Wayland (``wtype``/``ydotool``) or X11 (``xdotool``) actuation argv tuple."""
    act = _normalize_action_name(action)
    server = display_server.strip().lower()
    kt = tuple(str(k) for k in keys if str(k))

    if server in {"wayland", "headless"}:
        prefer_wtype = True if which_map is None else bool(which_map.get("wtype", False))
        if act in _WAYLAND_BUTTON_CODES:
            click_cmd = _WAYLAND_BUTTON_CODES[act]
            if x is not None and y is not None:
                return ("ydotool", "mousemove", "--absolute", "-x", str(int(x)), "-y", str(int(y)), *click_cmd[1:])
            return click_cmd
        if act == InputActionKind.TYPE_UNICODE.value:
            return ("wtype" if prefer_wtype else "ydotool", *(("--", text or "") if prefer_wtype else ("type", "--", text or "")))
        if act in {InputActionKind.KEY_PRESS.value, InputActionKind.KEY_CHORD.value}:
            if prefer_wtype:
                argv: list[str] = ["wtype"]
                if kt:
                    for k in kt[:-1]:
                        validate_no_leading_dash(k, "key")
                        argv.extend(["-M", k])
                    validate_no_leading_dash(kt[-1], "key")
                    argv.extend(["-k", kt[-1]])
                    for k in reversed(kt[:-1]):
                        argv.extend(["-m", k])
                elif text:
                    validate_no_leading_dash(text, "key")
                    argv.extend(["-k", text])
                return tuple(argv)
            key_operands = kt if kt else ((text,) if text else ())
            for k in key_operands:
                validate_no_leading_dash(k, "key")
            return ("ydotool", "key", *key_operands)
        if act == InputActionKind.MOVE.value:
            if x is None or y is None:
                raise ValueError("move action requires x and y coordinates")
            return ("ydotool", "mousemove", "--absolute", "-x", str(int(x)), "-y", str(int(y)))
        if act == InputActionKind.DRAG.value:
            if x is None or y is None:
                raise ValueError("drag action requires x and y coordinates")
            if to_x is not None and to_y is not None:
                return (
                    "ydotool", "mousemove", "--absolute", "-x", str(int(x)), "-y", str(int(y)),
                    "click", "0x40",
                    "mousemove", "--absolute", "-x", str(int(to_x)), "-y", str(int(to_y)),
                    "click", "0x80",
                )
            return ("ydotool", "click", "0x40", "mousemove", "--absolute", "-x", str(int(x)), "-y", str(int(y)), "click", "0x80")
        if act == InputActionKind.WHEEL_SCROLL.value:
            return ("ydotool", "mousemove", "--wheel", "-y", str(int(y if y is not None else -3)))
        if act in {InputActionKind.KEY_DOWN.value, InputActionKind.KEY_UP.value}:
            key_name = kt[0] if kt else (text or "")
            validate_no_leading_dash(key_name, "key")
            return ("wtype", "-M" if act == InputActionKind.KEY_DOWN.value else "-m", key_name) if prefer_wtype else ("ydotool", "key", key_name)
        raise ValueError(f"unsupported Linux Wayland actuation action: {act!r}")

    if server == "x11":
        if act in _X11_BUTTON_CODES:
            click_cmd = _X11_BUTTON_CODES[act]
            if x is not None and y is not None:
                return ("xdotool", "mousemove", "--sync", "--", str(int(x)), str(int(y)), *click_cmd[1:])
            return click_cmd
        if act == InputActionKind.MOVE.value:
            if x is None or y is None:
                raise ValueError("move action requires x and y coordinates")
            return ("xdotool", "mousemove", "--sync", "--", str(int(x)), str(int(y)))
        if act == InputActionKind.DRAG.value:
            if x is None or y is None:
                raise ValueError("drag action requires x and y coordinates")
            if to_x is not None and to_y is not None:
                return (
                    "xdotool", "mousemove", "--sync", "--", str(int(x)), str(int(y)),
                    "mousedown", "1", "mousemove", "--sync", "--", str(int(to_x)), str(int(to_y)), "mouseup", "1",
                )
            return ("xdotool", "mousedown", "1", "mousemove", "--sync", "--", str(int(x)), str(int(y)), "mouseup", "1")
        if act == InputActionKind.TYPE_UNICODE.value:
            return ("xdotool", "type", "--clearmodifiers", "--", text or "")
        combo = "+".join(kt) if kt else (text or "")
        if act in {InputActionKind.KEY_PRESS.value, InputActionKind.KEY_CHORD.value}:
            return ("xdotool", "key", "--", combo)
        if act == InputActionKind.KEY_DOWN.value:
            return ("xdotool", "keydown", "--", combo)
        if act == InputActionKind.KEY_UP.value:
            return ("xdotool", "keyup", "--", combo)
        if act == InputActionKind.WHEEL_SCROLL.value:
            return ("xdotool", "click", "4" if (y is not None and y > 0) else "5")
        raise ValueError(f"unsupported Linux X11 actuation action: {act!r}")

    raise ValueError(f"unsupported display_server: {display_server!r}")


class LinuxAtSpiWaylandBackend:
    """Ghost Hands backend for Linux using AT-SPI2, Wayland (PipeWire/grim), and X11."""

    def __init__(
        self, *, env: Mapping[str, str] | None = None, which_fn: WhichFn | None = None,
        runner_fn: RunnerFn | None = None, kill_switch_path: str | Path | None = None,
        repo_root: str | Path | None = None, policy: TierPolicy | None = None,
        ops_dir: str | Path | None = None, platform_override: str | None = None,
    ) -> None:
        self._env: dict[str, str] = dict(env) if env is not None else dict(os.environ)
        self._which_fn: WhichFn = which_fn if which_fn is not None else shutil.which
        self._runner_fn: RunnerFn | None = runner_fn
        self.kill_switch_path: Path = resolve_kill_switch_path(repo_root=repo_root, kill_switch_path=kill_switch_path)
        self.repo_root: Path | None = Path(repo_root) if repo_root is not None else None
        self.policy: TierPolicy = policy if policy is not None else TierPolicy(kill_switch_path=self.kill_switch_path)
        self.ops_dir: Path | str | None = ops_dir
        self._platform_override: str | None = platform_override

    @property
    def platform(self) -> str:
        return PLATFORM_NAME

    @property
    def backend_name(self) -> str:
        return BACKEND_NAME

    def _effective_linux(self) -> bool:
        if self._platform_override is not None:
            return self._platform_override.strip().lower() in {"linux", "linux2"}
        return sys.platform.startswith("linux")

    def _probe_tools(self) -> dict[str, bool]:
        return {tool: bool(self._which_fn(tool)) for tool in LINUX_PROBE_TOOLS}

    def _probe_pipewire_portal(self, tools: Mapping[str, bool]) -> tuple[bool, list[str]]:
        if self._runner_fn is None and not (self._effective_linux() and tools.get("gdbus", False)):
            return False, ["PipeWire ScreenCast portal probe skipped (non-Linux or gdbus unavailable)"]
        try:
            res: SubprocessResult = invoke_runner_safe(_PORTAL_INTROSPECT_ARGV, runner_fn=self._runner_fn, env=self._env)
        except Exception as exc:
            return False, [f"PipeWire ScreenCast portal probe failed: {type(exc).__name__}: {exc}"]
        if res.returncode == 0 and _PORTAL_SCREENCAST_IFACE in (res.stdout or ""):
            return True, []
        return False, [f"PipeWire ScreenCast portal not advertised (rc={res.returncode})"]

    def probe_capabilities(self) -> PlatformCapabilityReport:
        display_server = detect_display_server(self._env)
        xdg_type = str(self._env.get("XDG_SESSION_TYPE", "") or "").strip()
        tool_map = self._probe_tools()
        pipewire_portal, notes = self._probe_pipewire_portal(tool_map)
        a11y_ok = bool(tool_map["gdbus"] or tool_map["busctl"])
        if display_server == "wayland":
            cap_ok, act_ok = bool(tool_map["grim"] or pipewire_portal), bool(tool_map["ydotool"] or tool_map["wtype"])
        elif display_server == "x11":
            cap_ok, act_ok = bool(tool_map["import"]), bool(tool_map["xdotool"])
        else:
            cap_ok = bool(tool_map["grim"] or tool_map["import"])
            act_ok = bool(tool_map["ydotool"] or tool_map["wtype"] or tool_map["xdotool"])
        iso_ok = bool(tool_map["Xvfb"] or tool_map["weston"])
        tools_report = {**tool_map, "pipewire_screencast": pipewire_portal}
        return PlatformCapabilityReport(
            platform=PLATFORM_NAME, backend_name=BACKEND_NAME,
            session_type=xdg_type or display_server,
            available=self._effective_linux() and (a11y_ok or cap_ok or act_ok or iso_ok),
            display_server=display_server, accessibility_available=a11y_ok,
            capture_available=cap_ok, actuation_available=act_ok, isolated_session_available=iso_ok,
            tools=tools_report, notes=tuple(notes),
            metadata={
                "wayland_display": str(self._env.get("WAYLAND_DISPLAY", "") or ""),
                "display": str(self._env.get("DISPLAY", "") or ""),
                "xdg_session_type": xdg_type, "pipewire_screencast": pipewire_portal,
            },
        )

    def inspect_accessibility_tree(
        self, target: str | int | None = None, *, monitor: MonitorDpiGeometry | None = None,
    ) -> AccessibilityTreeSnapshot:
        check_kill_switch_fail_closed(self.kill_switch_path, "linux.inspect_accessibility_tree")
        tool_map = self._probe_tools()
        tool = "gdbus" if tool_map.get("gdbus") else ("busctl" if tool_map.get("busctl") else "")
        if not tool and self._runner_fn is None:
            return AccessibilityTreeSnapshot(
                platform=PLATFORM_NAME, backend_name=BACKEND_NAME, root_name="atspi_root",
                nodes=(), raw_format="unavailable", captured_utc=utc_now_iso(),
                notes=("neither gdbus nor busctl is available for AT-SPI2 inspection",),
            )
        if not self._effective_linux() and self._runner_fn is None:
            return AccessibilityTreeSnapshot(
                platform=PLATFORM_NAME, backend_name=BACKEND_NAME, root_name="atspi_root",
                nodes=(), raw_format="unavailable", captured_utc=utc_now_iso(),
                notes=("AT-SPI2 live inspection skipped on non-Linux host",),
            )
        argv = build_atspi_probe_command(tool=tool or "gdbus", target=target)
        try:
            res = invoke_runner_safe(argv, runner_fn=self._runner_fn, env=self._env)
        except Exception as exc:
            return AccessibilityTreeSnapshot(
                platform=PLATFORM_NAME, backend_name=BACKEND_NAME, root_name="atspi_root",
                nodes=(), raw_format="error", captured_utc=utc_now_iso(),
                notes=(f"AT-SPI2 probe failed: {type(exc).__name__}: {exc}",),
            )
        if res.returncode != 0:
            detail = (res.stderr or "").strip() or f"rc={res.returncode}"
            return AccessibilityTreeSnapshot(
                platform=PLATFORM_NAME, backend_name=BACKEND_NAME, root_name="atspi_root",
                nodes=(), raw_format="error", captured_utc=utc_now_iso(),
                notes=(f"AT-SPI2 probe returned non-zero: {detail}",),
            )
        is_addr_discovery = "GetAddress" in " ".join(argv)
        snap = parse_atspi_tree(res.stdout, monitor=monitor, root_name=str(target or "atspi_root"))
        if is_addr_discovery and not snap.nodes:
            return AccessibilityTreeSnapshot(
                platform=PLATFORM_NAME, backend_name=BACKEND_NAME, root_name=snap.root_name,
                nodes=(), raw_format="address_only", captured_utc=snap.captured_utc,
                notes=("org.a11y.Bus.GetAddress returned bus address without node tree traversal",),
                metadata={"raw_address": (res.stdout or "").strip()},
            )
        return snap

    def plan_isolated_session(
        self, *, display_id: str | None = None, width_px: int = 1920,
        height_px: int = 1080, tier: DesktopTier | str = DesktopTier.ISOLATED_HDESK,
    ) -> IsolatedSessionPlan:
        w, h = _validate_positive_int(width_px, "width_px"), _validate_positive_int(height_px, "height_px")
        if display_id is not None:
            cleaned_disp = str(display_id).strip()
            validate_no_leading_dash(cleaned_disp, "display_id")
            if any(ch.isspace() for ch in cleaned_disp):
                raise ValueError(f"display_id must not contain whitespace: {display_id!r}")
        else:
            cleaned_disp = None
        tier_str = tier.value if isinstance(tier, DesktopTier) else str(tier)
        display_server = detect_display_server(self._env)
        tool_map = self._probe_tools()
        explicit_x11 = cleaned_disp is not None and cleaned_disp.startswith(":")
        use_weston = (not explicit_x11) and (
            (display_server == "wayland" and (tool_map["weston"] or not tool_map["Xvfb"]))
            or (tool_map["weston"] and not tool_map["Xvfb"])
        )
        if use_weston:
            sock = cleaned_disp or "fractalpus-wl-99"
            return IsolatedSessionPlan(
                platform=PLATFORM_NAME, backend_name=BACKEND_NAME, tier=tier_str,
                strategy="weston_headless", display_id=sock,
                command=("weston", "--backend=headless", f"--width={w}", f"--height={h}", f"--socket={sock}"),
                env_overrides={"WAYLAND_DISPLAY": sock}, available=bool(tool_map["weston"]),
                notes=("virtual Wayland compositor isolated session",),
            )
        xvfb_disp = cleaned_disp or ":99"
        return IsolatedSessionPlan(
            platform=PLATFORM_NAME, backend_name=BACKEND_NAME, tier=tier_str,
            strategy="xvfb", display_id=xvfb_disp,
            command=("Xvfb", xvfb_disp, "-screen", "0", f"{w}x{h}x24", "-nolisten", "tcp"),
            env_overrides={"DISPLAY": xvfb_disp}, available=bool(tool_map["Xvfb"]),
            notes=("Xvfb virtual X11 framebuffer isolated session",),
        )

    def normalize_roi_milli(
        self, box: Sequence[int | float], monitor: MonitorDpiGeometry,
        *, space: str = "physical", box_format: str = "xywh",
    ) -> RoiNormMilli:
        return px_box_to_roi_norm_milli(box, monitor, space=space, box_format=box_format)

    def denormalize_roi_milli(
        self, roi: RoiNormMilli, monitor: MonitorDpiGeometry,
        *, space: str = "physical", box_format: str = "xywh",
    ) -> tuple[int, int, int, int]:
        return roi_norm_milli_to_px_box(roi, monitor, space=space, box_format=box_format)

    def capture_screen(
        self, output_path: str | Path, *, window_id: int | str | None = None,
        monitor: MonitorDpiGeometry | None = None, execute: bool = False,
    ) -> CaptureReceipt:
        check_kill_switch_fail_closed(self.kill_switch_path, "linux.capture_screen")
        validated = validate_capture_output(output_path, repo_root=self.repo_root)
        safe_win_id = validate_capture_window_id(window_id)
        display_server = detect_display_server(self._env)
        tool_map = self._probe_tools()
        geometry: tuple[int, int, int, int] | None = None
        if monitor is not None and safe_win_id is None:
            if display_server == "wayland":
                geometry = (monitor.eff_logical_origin_x, monitor.eff_logical_origin_y, monitor.logical_width, monitor.logical_height)
            else:
                geometry = (monitor.origin_x, monitor.origin_y, monitor.width_px, monitor.height_px)
        strategy, command = build_capture_command(
            str(validated), display_server=display_server, window_id=safe_win_id,
            geometry=geometry, use_portal=(display_server == "wayland" and not tool_map.get("grim", False)),
        )
        w_px, h_px = (None, None) if safe_win_id is not None else ((monitor.width_px, monitor.height_px) if monitor else (None, None))
        kwargs: dict[str, Any] = {
            "platform": PLATFORM_NAME, "backend_name": BACKEND_NAME, "output_path": str(validated),
            "command": command, "strategy": strategy, "window_id": safe_win_id,
            "width_px": w_px, "height_px": h_px,
            "backing_scale": monitor.dpi_scale if monitor else 1.0,
        }
        if not execute:
            return CaptureReceipt(**kwargs, ok=False, dry_run=True, error="NOT_IMPLEMENTED_ON_OS", metadata={"display_server": display_server})
        if strategy == "pipewire_screencast":
            return CaptureReceipt(
                **kwargs, ok=False, dry_run=False,
                notes=("PipeWire ScreenCast CreateSession alone does not produce a capture file; interactive portal stream setup required",),
                metadata={"display_server": display_server, "portal_only": True},
            )
        res = invoke_runner_safe(command, runner_fn=self._runner_fn, env=self._env)
        ok = res.returncode == 0
        notes: list[str] = [] if ok else [(res.stderr or "").strip() or f"capture exited with rc={res.returncode}"]
        if ok:
            art_ok, art_note = verify_capture_artifact(validated)
            if not art_ok:
                ok = False
                notes.append(art_note)
        return CaptureReceipt(**kwargs, ok=ok, dry_run=False, notes=tuple(notes), metadata={"display_server": display_server, "returncode": res.returncode})

    def perform_action(
        self, action: str | InputActionKind, target: str = "", *, surface: str = "desktop",
        context: Mapping[str, Any] | None = None, x: int | None = None, y: int | None = None,
        text: str | None = None, keys: Sequence[str] = (), monitor: MonitorDpiGeometry | None = None,
        execute: bool = False, arm_foreground_copilot: bool | None = None,
    ) -> ActuationReceipt:
        action_str = _normalize_action_name(action)
        decision = enforce_action_policy(
            self.policy, self.kill_switch_path, action_str, target,
            surface=surface, context=context, arm_foreground_copilot=arm_foreground_copilot,
        )
        display_server = detect_display_server(self._env)
        meta: dict[str, Any] = {"display_server": display_server}
        if monitor is not None:
            meta.update({"monitor_id": monitor.monitor_id, "dpi_scale": monitor.dpi_scale})
        if decision.rule_id == "TIER_A_DESKTOP_PROBE":
            if text is not None or keys:
                raise ValueError(f"Read-only probe action {action_str!r} rejects text/keys payloads")
            meta["read_only_probe"] = True
            return ActuationReceipt(
                platform=PLATFORM_NAME, backend_name=BACKEND_NAME, action=action_str,
                target=target, tier=decision.tier, allowed=decision.allowed,
                command=(), policy_rule_id=decision.rule_id,
                ok=False, dispatched=False, dry_run=not execute,
                reason="read-only probe action cannot execute via perform_action; use capture_screen() or inspect_accessibility_tree()",
                metadata=meta,
            )
        command = build_actuation_command(
            action_str, display_server=display_server, x=x, y=y, text=text, keys=keys, which_map=self._probe_tools(),
        )
        base = {
            "platform": PLATFORM_NAME, "backend_name": BACKEND_NAME, "action": action_str,
            "target": target, "tier": decision.tier, "allowed": decision.allowed,
            "command": command, "policy_rule_id": decision.rule_id,
        }
        if not execute:
            return ActuationReceipt(**base, ok=False, dispatched=False, dry_run=True, error="NOT_IMPLEMENTED_ON_OS", reason=decision.reason, metadata=meta)
        res = invoke_runner_safe(command, runner_fn=self._runner_fn, env=self._env)
        ok = res.returncode == 0
        meta["returncode"] = res.returncode
        return ActuationReceipt(
            **base, ok=ok, dispatched=ok, dry_run=False,
            reason=decision.reason if ok else ((res.stderr or "").strip() or f"rc={res.returncode}"), metadata=meta,
        )

    def self_test(self) -> BackendSelfTestResult:
        check_kill_switch_fail_closed(self.kill_switch_path, "linux.self_test")
        checks: dict[str, bool] = {}
        errors: list[str] = []
        cap_report: PlatformCapabilityReport | None = None
        session_plan: IsolatedSessionPlan | None = None
        try:
            cap_report = self.probe_capabilities()
            checks["probe_capabilities"] = cap_report.platform == PLATFORM_NAME
        except Exception as exc:
            checks["probe_capabilities"] = False
            errors.append(f"probe_capabilities: {type(exc).__name__}: {exc}")
        try:
            session_plan = self.plan_isolated_session(width_px=1920, height_px=1080)
            checks["plan_isolated_session"] = bool(session_plan.command) and bool(session_plan.env_overrides)
        except Exception as exc:
            checks["plan_isolated_session"] = False
            errors.append(f"plan_isolated_session: {type(exc).__name__}: {exc}")
        try:
            dpi_ok = True
            for scale in (1.25, 1.5, 2.0):
                mon = MonitorDpiGeometry(
                    monitor_id=f"test-{scale}", origin_x=1920, origin_y=0,
                    width_px=2560, height_px=1440, dpi_scale=scale,
                )
                sample_box = (2120, 144, 640, 360)
                roi = self.normalize_roi_milli(sample_box, mon, space="physical", box_format="xywh")
                recovered = self.denormalize_roi_milli(roi, mon, space="physical", box_format="xywh")
                if any(abs(a - b) > 3 for a, b in zip(sample_box, recovered)):
                    dpi_ok = False
                    errors.append(f"dpi_roundtrip mismatch at scale={scale}: {sample_box} vs {recovered}")
            checks["dpi_roundtrip"] = dpi_ok
        except Exception as exc:
            checks["dpi_roundtrip"] = False
            errors.append(f"dpi_roundtrip: {type(exc).__name__}: {exc}")
        try:
            sample = (
                'node=/org/a11y/atspi/accessible/1 role=push button '
                'name="Submit" extents=(10,20,100,40) enabled=true focused=false pid=42'
            )
            snap = parse_atspi_tree(sample, monitor=MonitorDpiGeometry())
            checks["atspi_parser"] = len(snap.nodes) == 1 and snap.nodes[0].name == "Submit" and snap.nodes[0].roi_norm_milli is not None
        except Exception as exc:
            checks["atspi_parser"] = False
            errors.append(f"atspi_parser: {type(exc).__name__}: {exc}")
        ok = all(checks.values()) and not errors
        live_avail = bool(cap_report is not None and cap_report.available)
        contract, effect = emit_backend_decision_event(
            action="self_test", consumer_id="fractalpus.ghost_hands.backends",
            activation_mechanism="LinuxAtSpiWaylandBackend.self_test",
            before="untested", after="ok" if ok else "degraded",
            receipt_id=f"linux_selftest_{utc_now_iso()}", organ_id=ORGAN_ID,
            effective=(ok and live_avail),
            provenance="live_execution" if live_avail else "dry_run",
            ops_dir=self.ops_dir, detail={"checks": checks, "error_count": len(errors), "available": live_avail},
        )
        return BackendSelfTestResult(
            platform=PLATFORM_NAME, backend_name=BACKEND_NAME, ok=ok, checks=checks,
            errors=tuple(errors), capability_report=cap_report, isolated_session_plan=session_plan,
            decision_contract=contract, decision_effect=effect,
        )
