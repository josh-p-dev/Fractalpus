"""Native Linux Ghost Hands backend (Wayland/X11 + AT-SPI2 + PipeWire Portal).

Provides cross-platform testable session auto-detection, full actuation parity,
AT-SPI2 accessibility tree normalization into ``AXNode``, and Hard Privacy Rail
screen capture for Linux desktops. On non-Linux hosts (Windows/macOS CI), the
backend honestly reports ``available=False`` with ``reason="platform_mismatch"``
while keeping all command builders, AT-SPI2 normalization, fail-closed checks,
and privacy rails exercisable via injectable runners and probes.

Pure Python 3.10+ standard library plus internal SSOT imports from
``fractalpus.cul.errors``, ``fractalpus.cul.grounding_cascade``, and
``fractalpus.cul.jev_vision_pyramid``.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.cul.errors import PermissionDeniedError, TerminalUIError
from fractalpus.cul.grounding_cascade import AXNode
from fractalpus.cul.jev_vision_pyramid import redact_png_regions

__all__ = [
    "BACKEND_NAME",
    "DEFAULT_CAPTURE_SUBDIR",
    "PRIVACY_REDACTION_RGB",
    "CommandResult",
    "LinuxSessionInfo",
    "LinuxWindow",
    "ActuationReceipt",
    "CaptureResult",
    "detect_linux_session",
    "validate_private_capture_path",
    "normalize_atspi_node",
    "collect_atspi_tree",
    "build_click_command",
    "build_drag_command",
    "build_scroll_command",
    "build_type_text_command",
    "build_hotkey_command",
    "build_capture_command",
    "build_focus_window_command",
    "LinuxNativeBackend",
    "self_register_backend",
]

BACKEND_NAME: str = "linux"
DEFAULT_CAPTURE_SUBDIR: tuple[str, ...] = (".ops", "captures")
PRIVACY_REDACTION_RGB: tuple[int, int, int] = (0, 0, 0)
_UINPUT_DEVICE_PATH: str = "/dev/uinput"
_PNG_SIGNATURE: bytes = b"\x89PNG\r\n\x1a\n"

_BUTTON_MAP_X11: dict[str, int] = {
    "left": 1,
    "middle": 2,
    "right": 3,
}

# Linux evdev button codes used by ydotool (BTN_LEFT=0x110, BTN_RIGHT=0x111, BTN_MIDDLE=0x112).
_BUTTON_MAP_YDOTOOL: dict[str, str] = {
    "left": "0xC0",
    "right": "0xC1",
    "middle": "0xC2",
}

_BUTTON_HOLD_YDOTOOL: dict[str, tuple[str, str]] = {
    "left": ("0x40", "0x80"),
    "right": ("0x41", "0x81"),
    "middle": ("0x42", "0x82"),
}

_MODIFIER_MAP_X11: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "shift": "shift",
    "super": "super",
    "meta": "super",
    "win": "super",
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "delete": "Delete",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pagedown": "Next",
}

_MODIFIER_MAP_WTYPE: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "shift": "shift",
    "super": "logo",
    "meta": "logo",
    "win": "logo",
}

_KEY_MAP_WTYPE: dict[str, str] = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "delete": "Delete",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pagedown": "Next",
}

_KEY_CODE_YDOTOOL: dict[str, str] = {
    "esc": "1",
    "escape": "1",
    "backspace": "14",
    "tab": "15",
    "enter": "28",
    "return": "28",
    "ctrl": "29",
    "control": "29",
    "shift": "42",
    "alt": "56",
    "space": "57",
    "home": "102",
    "up": "103",
    "pageup": "104",
    "left": "105",
    "right": "106",
    "end": "107",
    "down": "108",
    "pagedown": "109",
    "delete": "111",
    "super": "125",
    "meta": "125",
    "win": "125",
    "a": "30",
    "b": "48",
    "c": "46",
    "d": "32",
    "e": "18",
    "f": "33",
    "g": "34",
    "h": "35",
    "i": "23",
    "j": "36",
    "k": "37",
    "l": "38",
    "m": "50",
    "n": "49",
    "o": "24",
    "p": "25",
    "q": "16",
    "r": "19",
    "s": "31",
    "t": "20",
    "u": "22",
    "v": "47",
    "w": "17",
    "x": "45",
    "y": "21",
    "z": "44",
    "0": "11",
    "1": "2",
    "2": "3",
    "3": "4",
    "4": "5",
    "5": "6",
    "6": "7",
    "7": "8",
    "8": "9",
    "9": "10",
}

_WMCTRL_LINE_RE = re.compile(
    r"^(?P<id>0x[0-9a-fA-F]+)\s+(?P<desktop>-?\d+)\s+(?P<pid>\d+)\s+"
    r"(?P<x>-?\d+)\s+(?P<y>-?\d+)\s+(?P<w>\d+)\s+(?P<h>\d+)\s+"
    r"(?P<host>\S+)\s+(?P<title>.*)$"
)

_WINDOW_ID_RE = re.compile(r"^[0-9a-zA-Z_:.\-]+$")


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommandResult:
    """Result returned by an injectable command runner."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class LinuxSessionInfo:
    """Detected Linux display protocol, tooling, and permission posture."""

    platform_name: str
    is_linux: bool
    protocol: str  # "wayland" | "x11" | "headless" | "unsupported"
    available: bool
    reason: str | None = None
    wayland_display: str | None = None
    x11_display: str | None = None
    xdg_session_type: str | None = None
    input_tool: str | None = None
    capture_tool: str | None = None
    window_tool: str | None = None
    atspi_available: bool = False
    atspi_backend: str | None = None  # "gi" | "dbus" | None
    uinput_writable: bool = False
    portal_available: bool = False
    tools: dict[str, bool] = field(default_factory=dict)
    diagnostics: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform_name": self.platform_name,
            "is_linux": self.is_linux,
            "protocol": self.protocol,
            "available": self.available,
            "reason": self.reason,
            "wayland_display": self.wayland_display,
            "x11_display": self.x11_display,
            "xdg_session_type": self.xdg_session_type,
            "input_tool": self.input_tool,
            "capture_tool": self.capture_tool,
            "window_tool": self.window_tool,
            "atspi_available": self.atspi_available,
            "atspi_backend": self.atspi_backend,
            "uinput_writable": self.uinput_writable,
            "portal_available": self.portal_available,
            "tools": dict(self.tools),
            "diagnostics": list(self.diagnostics),
        }


@dataclass(frozen=True)
class LinuxWindow:
    """Normalized top-level window descriptor."""

    window_id: str
    title: str
    bbox: tuple[int, int, int, int] = (0, 0, 0, 0)
    pid: int | None = None
    desktop: int | None = None
    focused: bool = False
    app_id: str = ""
    protocol: str = "x11"


@dataclass(frozen=True)
class ActuationReceipt:
    """Auditable receipt emitted for each Linux actuation call."""

    action: str
    protocol: str
    tool: str
    command: tuple[str, ...]
    ok: bool
    returncode: int
    stdout: str = ""
    stderr: str = ""
    stdin_payload: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CaptureResult:
    """Receipt returned after a privacy-checked Linux screen capture."""

    path: Path
    sha256: str
    protocol: str
    tool: str
    size_bytes: int
    redacted_regions_count: int = 0
    is_private: bool = True
    region: tuple[int, int, int, int] | None = None


CommandRunner = Callable[..., CommandResult]
WhichFn = Callable[[str], str | None]


# ---------------------------------------------------------------------------
# Default host probes & safe subprocess runner
# ---------------------------------------------------------------------------


def _default_run_command(
    command: Sequence[str],
    *,
    input_text: str | None = None,
    timeout: float = 15.0,
) -> CommandResult:
    proc = subprocess.run(
        list(command),
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    return CommandResult(
        returncode=int(proc.returncode),
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
    )


def _invoke_runner(
    runner: CommandRunner,
    command: Sequence[str],
    *,
    input_text: str | None = None,
) -> CommandResult:
    if input_text is not None:
        try:
            return runner(list(command), input_text=input_text)
        except TypeError:
            return runner(list(command))
    return runner(list(command))


def _default_probe_atspi(which: WhichFn) -> str | None:
    """Return ``'gi'``, ``'dbus'``, or ``None`` if AT-SPI2 is unavailable."""
    try:
        gi_mod = importlib.import_module("gi")
        if hasattr(gi_mod, "require_version"):
            gi_mod.require_version("Atspi", "2.0")
        importlib.import_module("gi.repository.Atspi")
        return "gi"
    except Exception:
        pass
    if which("gdbus") or which("busctl"):
        return "dbus"
    return None


def _default_probe_portal(which: WhichFn, env: Mapping[str, str]) -> bool:
    """Best-effort check for XDG Desktop Portal ScreenCast availability."""
    if not (env.get("DBUS_SESSION_BUS_ADDRESS") or which("gdbus")):
        return False
    return bool(which("gdbus") or which("pw-dump") or which("pw-record"))


def _default_probe_xtest() -> bool:
    """Check if python-xlib XTest extension is importable."""
    try:
        importlib.import_module("Xlib.ext.xtest")
        return True
    except Exception:
        return False


def _default_path_writable(path: str) -> bool:
    try:
        return os.path.exists(path) and os.access(path, os.W_OK)
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Session & Display Protocol Auto-Detection
# ---------------------------------------------------------------------------


def detect_linux_session(
    *,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    which: WhichFn | None = None,
    path_writable: Callable[[str], bool] | None = None,
    atspi_probe: Callable[[], str | bool | None] | None = None,
    portal_probe: Callable[[], bool] | None = None,
    xtest_probe: Callable[[], bool] | None = None,
) -> LinuxSessionInfo:
    """Detect Linux display protocol, available native tooling, and permissions.

    On non-Linux platforms (e.g. Windows/macOS CI), honestly reports
    ``available=False`` and ``reason="platform_mismatch"``.
    """
    resolved_platform = sys.platform if platform_name is None else platform_name
    resolved_env = os.environ if env is None else env
    resolved_which = shutil.which if which is None else which
    resolved_writable = _default_path_writable if path_writable is None else path_writable

    is_linux = resolved_platform.startswith("linux")
    wayland_display = resolved_env.get("WAYLAND_DISPLAY") or None
    x11_display = resolved_env.get("DISPLAY") or None
    xdg_session_type = (resolved_env.get("XDG_SESSION_TYPE") or "").strip().lower() or None

    if not is_linux:
        return LinuxSessionInfo(
            platform_name=resolved_platform,
            is_linux=False,
            protocol="unsupported",
            available=False,
            reason="platform_mismatch",
            wayland_display=wayland_display,
            x11_display=x11_display,
            xdg_session_type=xdg_session_type,
            diagnostics=(
                f"Linux native backend requires a Linux host (got platform={resolved_platform!r}).",
            ),
        )

    probe_names = (
        "ydotool",
        "wtype",
        "dotool",
        "grim",
        "xdotool",
        "scrot",
        "import",
        "xwd",
        "wmctrl",
        "xprop",
        "swaymsg",
        "hyprctl",
        "gdbus",
        "busctl",
        "pw-dump",
        "pw-record",
    )
    tools: dict[str, bool] = {name: bool(resolved_which(name)) for name in probe_names}

    xtest_ok = bool(xtest_probe() if xtest_probe is not None else _default_probe_xtest())
    tools["xtest"] = xtest_ok

    uinput_writable = bool(resolved_writable(_UINPUT_DEVICE_PATH))
    portal_available = bool(
        portal_probe()
        if portal_probe is not None
        else _default_probe_portal(resolved_which, resolved_env)
    )
    tools["pipewire_portal"] = portal_available

    raw_atspi = atspi_probe() if atspi_probe is not None else _default_probe_atspi(resolved_which)
    if isinstance(raw_atspi, str) and raw_atspi:
        atspi_backend: str | None = raw_atspi
        atspi_available = True
    elif raw_atspi:
        atspi_backend = "gi"
        atspi_available = True
    else:
        atspi_backend = None
        atspi_available = False

    # Protocol selection: explicit XDG_SESSION_TYPE wins when matching display exists,
    # otherwise infer from WAYLAND_DISPLAY / DISPLAY.
    if xdg_session_type == "wayland" and (wayland_display or not x11_display):
        protocol = "wayland"
    elif xdg_session_type == "x11" and (x11_display or not wayland_display):
        protocol = "x11"
    elif wayland_display:
        protocol = "wayland"
    elif x11_display:
        protocol = "x11"
    else:
        protocol = "headless"

    diagnostics: list[str] = []

    if protocol == "headless":
        diagnostics.append("Neither WAYLAND_DISPLAY nor DISPLAY is set.")
        return LinuxSessionInfo(
            platform_name=resolved_platform,
            is_linux=True,
            protocol="headless",
            available=False,
            reason="missing_display",
            wayland_display=None,
            x11_display=None,
            xdg_session_type=xdg_session_type,
            atspi_available=atspi_available,
            atspi_backend=atspi_backend,
            uinput_writable=uinput_writable,
            portal_available=portal_available,
            tools=tools,
            diagnostics=tuple(diagnostics),
        )

    if protocol == "wayland":
        input_tool: str | None = None
        if tools["ydotool"]:
            input_tool = "ydotool"
            if not uinput_writable:
                diagnostics.append(
                    "ydotool detected but /dev/uinput is not writable; grant uinput group/udev access."
                )
        elif tools["wtype"]:
            input_tool = "wtype"
        elif tools["dotool"]:
            input_tool = "dotool"
        else:
            diagnostics.append("No Wayland input tool found (expected ydotool, wtype, or dotool).")

        if tools["grim"]:
            capture_tool: str | None = "grim"
        elif portal_available:
            capture_tool = "pipewire_portal"
        else:
            capture_tool = None
            diagnostics.append(
                "No Wayland capture backend found (expected grim or XDG Desktop Portal/PipeWire)."
            )

        if tools["swaymsg"]:
            window_tool: str | None = "swaymsg"
        elif tools["hyprctl"]:
            window_tool = "hyprctl"
        elif tools["wmctrl"] and x11_display:
            window_tool = "wmctrl"
        else:
            window_tool = None

        if not wayland_display:
            return LinuxSessionInfo(
                platform_name=resolved_platform,
                is_linux=True,
                protocol="wayland",
                available=False,
                reason="missing_display",
                wayland_display=None,
                x11_display=x11_display,
                xdg_session_type=xdg_session_type,
                input_tool=input_tool,
                capture_tool=capture_tool,
                window_tool=window_tool,
                atspi_available=atspi_available,
                atspi_backend=atspi_backend,
                uinput_writable=uinput_writable,
                portal_available=portal_available,
                tools=tools,
                diagnostics=tuple(diagnostics) + ("WAYLAND_DISPLAY is missing.",),
            )

        if input_tool == "ydotool" and not uinput_writable:
            return LinuxSessionInfo(
                platform_name=resolved_platform,
                is_linux=True,
                protocol="wayland",
                available=False,
                reason="uinput_permission_denied",
                wayland_display=wayland_display,
                x11_display=x11_display,
                xdg_session_type=xdg_session_type,
                input_tool=input_tool,
                capture_tool=capture_tool,
                window_tool=window_tool,
                atspi_available=atspi_available,
                atspi_backend=atspi_backend,
                uinput_writable=False,
                portal_available=portal_available,
                tools=tools,
                diagnostics=tuple(diagnostics),
            )

        available = input_tool is not None
        reason = None if available else "missing_wayland_tooling"
        return LinuxSessionInfo(
            platform_name=resolved_platform,
            is_linux=True,
            protocol="wayland",
            available=available,
            reason=reason,
            wayland_display=wayland_display,
            x11_display=x11_display,
            xdg_session_type=xdg_session_type,
            input_tool=input_tool,
            capture_tool=capture_tool,
            window_tool=window_tool,
            atspi_available=atspi_available,
            atspi_backend=atspi_backend,
            uinput_writable=uinput_writable,
            portal_available=portal_available,
            tools=tools,
            diagnostics=tuple(diagnostics),
        )

    # X11 session
    if tools["xdotool"]:
        input_tool = "xdotool"
    elif xtest_ok:
        input_tool = "xtest"
    else:
        input_tool = None
        diagnostics.append("No X11 input tool found (expected xdotool or python-xlib XTest).")

    if tools["scrot"]:
        capture_tool = "scrot"
    elif tools["import"]:
        capture_tool = "import"
    elif tools["xwd"]:
        capture_tool = "xwd"
    else:
        capture_tool = None
        diagnostics.append("No X11 capture tool found (expected scrot, import, or xwd).")

    window_tool = "wmctrl" if tools["wmctrl"] else ("xdotool" if tools["xdotool"] else None)

    if not x11_display:
        return LinuxSessionInfo(
            platform_name=resolved_platform,
            is_linux=True,
            protocol="x11",
            available=False,
            reason="missing_display",
            wayland_display=wayland_display,
            x11_display=None,
            xdg_session_type=xdg_session_type,
            input_tool=input_tool,
            capture_tool=capture_tool,
            window_tool=window_tool,
            atspi_available=atspi_available,
            atspi_backend=atspi_backend,
            uinput_writable=uinput_writable,
            portal_available=portal_available,
            tools=tools,
            diagnostics=tuple(diagnostics) + ("DISPLAY is missing.",),
        )

    available = input_tool is not None
    reason = None if available else "missing_x11_tooling"
    return LinuxSessionInfo(
        platform_name=resolved_platform,
        is_linux=True,
        protocol="x11",
        available=available,
        reason=reason,
        wayland_display=wayland_display,
        x11_display=x11_display,
        xdg_session_type=xdg_session_type,
        input_tool=input_tool,
        capture_tool=capture_tool,
        window_tool=window_tool,
        atspi_available=atspi_available,
        atspi_backend=atspi_backend,
        uinput_writable=uinput_writable,
        portal_available=portal_available,
        tools=tools,
        diagnostics=tuple(diagnostics),
    )


# ---------------------------------------------------------------------------
# Hard Privacy Rail
# ---------------------------------------------------------------------------


def _is_within_private_captures(path: Path) -> bool:
    """Return True if *path* resides inside a ``.ops/captures`` directory tree."""
    parts = [part.lower() for part in path.parts]
    for idx in range(len(parts) - 1):
        if parts[idx] == ".ops" and parts[idx + 1] == "captures":
            return True
    return False


def validate_private_capture_path(
    target_path: str | Path,
    *,
    allowed_root: str | Path | None = None,
) -> Path:
    """Enforce the Hard Privacy Rail: captures must stay inside ``.ops/captures/``.

    Rejects path traversal escaping ``.ops/captures/`` and any path outside a
    private ``.ops/captures`` directory.
    """
    raw = Path(target_path)
    resolved = raw.expanduser().resolve(strict=False)

    if not _is_within_private_captures(resolved):
        raise PermissionDeniedError(
            f"Hard Privacy Rail blocked capture path outside .ops/captures/: {raw}",
            code="privacy_rail_violation",
            details={"path": str(raw)},
        )

    if allowed_root is not None:
        base = (Path(allowed_root).expanduser().resolve(strict=False)).joinpath(
            *DEFAULT_CAPTURE_SUBDIR
        )
        try:
            resolved.relative_to(base)
        except ValueError as exc:
            raise PermissionDeniedError(
                f"Hard Privacy Rail blocked capture path escaping allowed root {base}: {raw}",
                code="privacy_rail_violation",
                details={"path": str(raw), "allowed_root": str(base)},
            ) from exc

    return resolved


# ---------------------------------------------------------------------------
# AT-SPI2 Normalization into AXNode
# ---------------------------------------------------------------------------


def _safe_call(obj: Any, attr: str, *args: Any, default: Any = None) -> Any:
    fn = getattr(obj, attr, None)
    if not callable(fn):
        return default
    try:
        return fn(*args)
    except Exception:
        return default


def _extract_atspi_bbox(raw: Any) -> tuple[int, int, int, int]:
    if isinstance(raw, Mapping):
        bbox = raw.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            return (int(bbox[0]), int(bbox[1]), max(0, int(bbox[2])), max(0, int(bbox[3])))
        extents = raw.get("extents")
        if isinstance(extents, Mapping):
            return (
                int(extents.get("x", 0)),
                int(extents.get("y", 0)),
                max(0, int(extents.get("width", extents.get("w", 0)))),
                max(0, int(extents.get("height", extents.get("h", 0)))),
            )
        if all(k in raw for k in ("x", "y")):
            return (
                int(raw.get("x", 0)),
                int(raw.get("y", 0)),
                max(0, int(raw.get("width", raw.get("w", 0)))),
                max(0, int(raw.get("height", raw.get("h", 0)))),
            )
        return (0, 0, 0, 0)

    # gi.repository.Atspi.Accessible duck-typed component extents (coord_type=0 screen)
    ext = _safe_call(raw, "get_extents", 0)
    if ext is not None:
        return (
            int(getattr(ext, "x", 0)),
            int(getattr(ext, "y", 0)),
            max(0, int(getattr(ext, "width", 0))),
            max(0, int(getattr(ext, "height", 0))),
        )
    return (0, 0, 0, 0)


def _extract_atspi_enabled(raw: Any) -> bool:
    if isinstance(raw, Mapping):
        if "enabled" in raw:
            return bool(raw["enabled"])
        states = raw.get("states")
        if isinstance(states, (list, tuple, set, frozenset)):
            lowered = {str(s).lower() for s in states}
            if "disabled" in lowered or "insensitive" in lowered:
                return False
            if "enabled" in lowered or "sensitive" in lowered:
                return True
        return True

    state_set = _safe_call(raw, "get_state_set")
    if state_set is None:
        return True
    contains = getattr(state_set, "contains", None)
    if callable(contains):
        # Atspi.StateType values when GI is present; fallback to string checks.
        try:
            gi_atspi = importlib.import_module("gi.repository.Atspi")
            enabled_flag = bool(contains(gi_atspi.StateType.ENABLED))
            sensitive_flag = bool(contains(gi_atspi.StateType.SENSITIVE))
            return enabled_flag and sensitive_flag
        except Exception:
            for probe in ("enabled", "sensitive"):
                try:
                    if not contains(probe):
                        return False
                except Exception:
                    return True
    states_list = _safe_call(state_set, "get_states")
    if isinstance(states_list, (list, tuple, set)):
        lowered = {str(s).lower() for s in states_list}
        if "disabled" in lowered or "insensitive" in lowered:
            return False
    return True


def normalize_atspi_node(
    raw: Any,
    *,
    parent_path: str = "",
    index: int = 0,
) -> AXNode:
    """Normalize an ``AT-SPI2`` accessible object or dict payload into :class:`AXNode`."""
    if isinstance(raw, Mapping):
        role = str(raw.get("role") or raw.get("role_name") or "unknown").strip().lower()
        name = str(raw.get("name") or "")
        explicit_path = raw.get("structural_path")
        node_id = str(raw.get("node_id") or raw.get("id") or "")
        bbox = _extract_atspi_bbox(raw)
        enabled = _extract_atspi_enabled(raw)
        metadata: dict[str, Any] = {
            "backend": "at-spi2",
            "source": "mapping",
        }
        for key in ("description", "states", "app_name", "object_path", "bus_name"):
            if key in raw:
                metadata[key] = raw[key]
    else:
        role_val = _safe_call(raw, "get_role_name") or getattr(raw, "role", None) or "unknown"
        role = str(role_val).strip().lower()
        name = str(_safe_call(raw, "get_name") or getattr(raw, "name", "") or "")
        explicit_path = getattr(raw, "structural_path", None)
        node_id = str(getattr(raw, "node_id", "") or _safe_call(raw, "get_accessible_id") or "")
        bbox = _extract_atspi_bbox(raw)
        enabled = _extract_atspi_enabled(raw)
        metadata = {
            "backend": "at-spi2",
            "source": "accessible",
        }
        desc = _safe_call(raw, "get_description")
        if desc:
            metadata["description"] = str(desc)

    segment = f"{role}[{index}]"
    structural_path = (
        str(explicit_path)
        if explicit_path
        else (f"{parent_path}/{segment}" if parent_path else f"/{segment}")
    )
    if not node_id:
        digest = hashlib.sha256(f"{structural_path}:{name}".encode("utf-8")).hexdigest()[:12]
        node_id = f"atspi-{digest}"

    return AXNode(
        node_id=node_id,
        role=role,
        name=name,
        structural_path=structural_path,
        bbox=bbox,
        enabled=enabled,
        metadata=metadata,
    )


def collect_atspi_tree(root: Any) -> list[AXNode]:
    """Traverse an AT-SPI2 tree (object or dict) into a flat list of :class:`AXNode`."""
    if root is None:
        return []

    nodes: list[AXNode] = []
    visited: set[int] = set()

    def _walk(node: Any, parent_path: str, index: int) -> None:
        obj_id = id(node)
        if obj_id in visited:
            return
        visited.add(obj_id)

        ax_node = normalize_atspi_node(node, parent_path=parent_path, index=index)
        nodes.append(ax_node)

        if isinstance(node, Mapping):
            children = node.get("children") or ()
            for idx, child in enumerate(children):
                if child is not None:
                    _walk(child, ax_node.structural_path, idx)
        else:
            count = _safe_call(node, "get_child_count", default=0)
            if isinstance(count, int) and count > 0:
                for idx in range(count):
                    child = _safe_call(node, "get_child_at_index", idx)
                    if child is not None:
                        _walk(child, ax_node.structural_path, idx)

    _walk(root, "", 0)
    return nodes


# ---------------------------------------------------------------------------
# Command Builders (Pure, Deterministic, Shell-Free)
# ---------------------------------------------------------------------------


def _validate_button(button: str) -> str:
    norm = button.strip().lower()
    if norm not in _BUTTON_MAP_X11:
        raise ValueError(f"Unsupported mouse button: {button!r} (expected left/middle/right)")
    return norm


def _validate_keys(keys: Sequence[str]) -> list[str]:
    cleaned = [str(k).strip() for k in keys if str(k).strip()]
    if not cleaned:
        raise ValueError("At least one key is required for hotkey/key_chord.")
    return cleaned


def build_click_command(
    tool: str,
    x: int,
    y: int,
    *,
    button: str = "left",
    count: int = 1,
) -> tuple[list[str], str | None]:
    """Build ``(argv, stdin_payload)`` for a click/double-click/right-click."""
    btn = _validate_button(button)
    clicks = max(1, int(count))
    ix, iy = int(x), int(y)

    if tool == "xdotool":
        return (
            [
                "xdotool",
                "mousemove",
                "--sync",
                str(ix),
                str(iy),
                "click",
                "--repeat",
                str(clicks),
                str(_BUTTON_MAP_X11[btn]),
            ],
            None,
        )
    if tool == "ydotool":
        cmd = ["ydotool", "mousemove", "--absolute", "-x", str(ix), "-y", str(iy)]
        btn_code = _BUTTON_MAP_YDOTOOL[btn]
        if clicks == 1:
            return (cmd + ["click", btn_code], None)
        return (cmd + ["click", "--repeat", str(clicks), btn_code], None)
    if tool == "dotool":
        lines = [f"mouseto {ix} {iy}"] + [f"click {btn}" for _ in range(clicks)]
        return (["dotool"], "\n".join(lines) + "\n")
    raise PermissionDeniedError(
        f"Tool {tool!r} does not support pointer click actuation.",
        code="missing_tooling",
        details={"tool": tool},
    )


def build_drag_command(
    tool: str,
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    *,
    button: str = "left",
) -> tuple[list[str], str | None]:
    """Build ``(argv, stdin_payload)`` for pointer drag from start to end."""
    btn = _validate_button(button)
    sx, sy, ex, ey = int(start_x), int(start_y), int(end_x), int(end_y)

    if tool == "xdotool":
        code = str(_BUTTON_MAP_X11[btn])
        return (
            [
                "xdotool",
                "mousemove",
                "--sync",
                str(sx),
                str(sy),
                "mousedown",
                code,
                "mousemove",
                "--sync",
                str(ex),
                str(ey),
                "mouseup",
                code,
            ],
            None,
        )
    if tool == "ydotool":
        down, up = _BUTTON_HOLD_YDOTOOL[btn]
        return (
            [
                "ydotool",
                "mousemove",
                "--absolute",
                "-x",
                str(sx),
                "-y",
                str(sy),
                "click",
                down,
                "mousemove",
                "--absolute",
                "-x",
                str(ex),
                "-y",
                str(ey),
                "click",
                up,
            ],
            None,
        )
    if tool == "dotool":
        lines = [
            f"mouseto {sx} {sy}",
            f"buttondown {btn}",
            f"mouseto {ex} {ey}",
            f"buttonup {btn}",
        ]
        return (["dotool"], "\n".join(lines) + "\n")
    raise PermissionDeniedError(
        f"Tool {tool!r} does not support pointer drag actuation.",
        code="missing_tooling",
        details={"tool": tool},
    )


def build_scroll_command(
    tool: str,
    x: int,
    y: int,
    *,
    dx: int = 0,
    dy: int = 0,
) -> tuple[list[str], str | None]:
    """Build ``(argv, stdin_payload)`` for horizontal/vertical scrolling."""
    ix, iy, idx, idy = int(x), int(y), int(dx), int(dy)

    if tool == "xdotool":
        cmd = ["xdotool", "mousemove", "--sync", str(ix), str(iy)]
        if idy != 0:
            # X11 button 4 = up (positive dy), 5 = down (negative dy).
            btn = "4" if idy > 0 else "5"
            cmd.extend(["click", "--repeat", str(abs(idy)), btn])
        if idx != 0:
            # X11 button 6 = left (negative dx), 7 = right (positive dx).
            btn = "7" if idx > 0 else "6"
            cmd.extend(["click", "--repeat", str(abs(idx)), btn])
        return (cmd, None)
    if tool == "ydotool":
        return (
            [
                "ydotool",
                "mousemove",
                "-w",
                "-x",
                str(idx),
                "-y",
                str(idy),
            ],
            None,
        )
    if tool == "dotool":
        lines = [f"mouseto {ix} {iy}"]
        if idy != 0:
            lines.append(f"wheel {idy}")
        if idx != 0:
            lines.append(f"hwheel {idx}")
        return (["dotool"], "\n".join(lines) + "\n")
    raise PermissionDeniedError(
        f"Tool {tool!r} does not support scroll actuation.",
        code="missing_tooling",
        details={"tool": tool},
    )


def build_type_text_command(tool: str, text: str) -> tuple[list[str], str | None]:
    """Build ``(argv, stdin_payload)`` for Unicode-safe text typing."""
    if tool == "wtype":
        return (["wtype", "--", text], None)
    if tool == "ydotool":
        return (["ydotool", "type", "--", text], None)
    if tool == "dotool":
        return (["dotool"], f"type {text}\n")
    if tool == "xdotool":
        return (["xdotool", "type", "--clearmodifiers", "--", text], None)
    raise PermissionDeniedError(
        f"Tool {tool!r} does not support text typing.",
        code="missing_tooling",
        details={"tool": tool},
    )


def build_hotkey_command(tool: str, keys: Sequence[str]) -> tuple[list[str], str | None]:
    """Build ``(argv, stdin_payload)`` for key chords/hotkeys."""
    cleaned = _validate_keys(keys)
    lowered = [k.lower() for k in cleaned]

    if tool == "xdotool":
        mapped = [_MODIFIER_MAP_X11.get(k, orig) for k, orig in zip(lowered, cleaned, strict=True)]
        return (["xdotool", "key", "--clearmodifiers", "+".join(mapped)], None)

    if tool == "wtype":
        modifiers = lowered[:-1]
        final_key = lowered[-1]
        cmd = ["wtype"]
        for mod in modifiers:
            cmd.extend(["-M", _MODIFIER_MAP_WTYPE.get(mod, mod)])
        cmd.extend(["-k", _KEY_MAP_WTYPE.get(final_key, cleaned[-1])])
        for mod in reversed(modifiers):
            cmd.extend(["-m", _MODIFIER_MAP_WTYPE.get(mod, mod)])
        return (cmd, None)

    if tool == "ydotool":
        seq: list[str] = []
        codes = [_KEY_CODE_YDOTOOL.get(k, orig) for k, orig in zip(lowered, cleaned, strict=True)]
        for code in codes:
            seq.append(f"{code}:1")
        for code in reversed(codes):
            seq.append(f"{code}:0")
        return (["ydotool", "key", *seq], None)

    if tool == "dotool":
        mapped = [_MODIFIER_MAP_X11.get(k, orig) for k, orig in zip(lowered, cleaned, strict=True)]
        return (["dotool"], f"key {'+'.join(mapped)}\n")

    raise PermissionDeniedError(
        f"Tool {tool!r} does not support hotkey actuation.",
        code="missing_tooling",
        details={"tool": tool},
    )


def build_capture_command(
    tool: str,
    output_path: Path,
    *,
    region: tuple[int, int, int, int] | None = None,
) -> list[str]:
    """Build argv for a Linux screenshot capture tool."""
    out = str(output_path)
    if tool == "grim":
        if region is not None:
            x, y, w, h = region
            return ["grim", "-g", f"{int(x)},{int(y)} {int(w)}x{int(h)}", out]
        return ["grim", out]
    if tool == "pipewire_portal":
        return [
            "gdbus",
            "call",
            "--session",
            "--dest",
            "org.freedesktop.portal.Desktop",
            "--object-path",
            "/org/freedesktop/portal/desktop",
            "--method",
            "org.freedesktop.portal.Screenshot.Screenshot",
            "",
            "{}",
        ]
    if tool == "scrot":
        if region is not None:
            x, y, w, h = region
            return ["scrot", "-o", "-a", f"{int(x)},{int(y)},{int(w)},{int(h)}", out]
        return ["scrot", "-o", out]
    if tool == "import":
        if region is not None:
            x, y, w, h = region
            return [
                "import",
                "-window",
                "root",
                "-crop",
                f"{int(w)}x{int(h)}+{int(x)}+{int(y)}",
                out,
            ]
        return ["import", "-window", "root", out]
    if tool == "xwd":
        return ["xwd", "-root", "-out", out]
    raise PermissionDeniedError(
        f"Unsupported Linux capture tool: {tool!r}",
        code="missing_tooling",
        details={"tool": tool},
    )


def build_focus_window_command(tool: str, window_id: str) -> list[str]:
    """Build argv for focusing a window by identifier."""
    wid = str(window_id).strip()
    if not wid or not _WINDOW_ID_RE.match(wid):
        raise ValueError(f"Invalid window identifier: {window_id!r}")
    if tool == "wmctrl":
        return ["wmctrl", "-i", "-a", wid]
    if tool == "xdotool":
        return ["xdotool", "windowactivate", "--sync", wid]
    if tool == "swaymsg":
        return ["swaymsg", f"[con_id={wid}]", "focus"]
    if tool == "hyprctl":
        return ["hyprctl", "dispatch", "focuswindow", f"address:{wid}"]
    raise PermissionDeniedError(
        f"Tool {tool!r} does not support window focusing.",
        code="missing_tooling",
        details={"tool": tool},
    )


def parse_wmctrl_output(output: str) -> list[LinuxWindow]:
    """Parse ``wmctrl -l -p -G`` output into :class:`LinuxWindow` entries."""
    windows: list[LinuxWindow] = []
    for line in output.splitlines():
        match = _WMCTRL_LINE_RE.match(line.strip())
        if not match:
            continue
        windows.append(
            LinuxWindow(
                window_id=match.group("id"),
                title=match.group("title").strip(),
                bbox=(
                    int(match.group("x")),
                    int(match.group("y")),
                    int(match.group("w")),
                    int(match.group("h")),
                ),
                pid=int(match.group("pid")),
                desktop=int(match.group("desktop")),
                protocol="x11",
            )
        )
    return windows


def _parse_sway_tree(raw_json: str) -> list[LinuxWindow]:
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return []

    windows: list[LinuxWindow] = []

    def _walk(node: Mapping[str, Any]) -> None:
        if node.get("type") in ("con", "floating_con") and node.get("name") and node.get("pid"):
            rect = node.get("rect") or {}
            windows.append(
                LinuxWindow(
                    window_id=str(node.get("id", "")),
                    title=str(node.get("name", "")),
                    bbox=(
                        int(rect.get("x", 0)),
                        int(rect.get("y", 0)),
                        int(rect.get("width", 0)),
                        int(rect.get("height", 0)),
                    ),
                    pid=int(node.get("pid")),
                    focused=bool(node.get("focused", False)),
                    app_id=str(node.get("app_id") or ""),
                    protocol="wayland",
                )
            )
        for child in node.get("nodes") or ():
            if isinstance(child, Mapping):
                _walk(child)
        for child in node.get("floating_nodes") or ():
            if isinstance(child, Mapping):
                _walk(child)

    if isinstance(data, Mapping):
        _walk(data)
    return windows


def _parse_hyprctl_clients(raw_json: str) -> list[LinuxWindow]:
    try:
        clients = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    if not isinstance(clients, list):
        return []
    windows: list[LinuxWindow] = []
    for item in clients:
        if not isinstance(item, Mapping):
            continue
        at = item.get("at") or [0, 0]
        size = item.get("size") or [0, 0]
        windows.append(
            LinuxWindow(
                window_id=str(item.get("address", "")),
                title=str(item.get("title", "")),
                bbox=(int(at[0]), int(at[1]), int(size[0]), int(size[1])),
                pid=int(item["pid"]) if "pid" in item else None,
                app_id=str(item.get("class") or ""),
                protocol="wayland",
            )
        )
    return windows


# ---------------------------------------------------------------------------
# Backend Class
# ---------------------------------------------------------------------------


class LinuxNativeBackend:
    """Native Linux Ghost Hands backend supporting Wayland, X11, and AT-SPI2."""

    name: str = BACKEND_NAME

    def __init__(
        self,
        *,
        session: LinuxSessionInfo | None = None,
        runner: CommandRunner | None = None,
        env: Mapping[str, str] | None = None,
        platform_name: str | None = None,
        which: WhichFn | None = None,
        path_writable: Callable[[str], bool] | None = None,
        atspi_probe: Callable[[], str | bool | None] | None = None,
        portal_probe: Callable[[], bool] | None = None,
        xtest_probe: Callable[[], bool] | None = None,
        capture_root: str | Path | None = None,
    ) -> None:
        self.session: LinuxSessionInfo = (
            session
            if session is not None
            else detect_linux_session(
                env=env,
                platform_name=platform_name,
                which=which,
                path_writable=path_writable,
                atspi_probe=atspi_probe,
                portal_probe=portal_probe,
                xtest_probe=xtest_probe,
            )
        )
        self._runner: CommandRunner = _default_run_command if runner is None else runner
        self._capture_root: Path | None = Path(capture_root) if capture_root is not None else None

    @property
    def available(self) -> bool:
        return self.session.available

    @property
    def protocol(self) -> str:
        return self.session.protocol

    def probe(self) -> LinuxSessionInfo:
        return self.session

    def _require_available_input(self) -> str:
        if not self.session.is_linux:
            raise PermissionDeniedError(
                "LinuxNativeBackend is unavailable on non-Linux platform.",
                code="platform_mismatch",
                details={"platform": self.session.platform_name},
            )
        if self.session.reason == "missing_display":
            raise PermissionDeniedError(
                "No Wayland or X11 display found for Linux actuation.",
                code="missing_display",
                details=self.session.to_dict(),
            )
        if self.session.reason == "uinput_permission_denied":
            raise PermissionDeniedError(
                "ydotool requires writable /dev/uinput permissions.",
                code="uinput_permission_denied",
                details={"device": _UINPUT_DEVICE_PATH, "tool": self.session.input_tool},
            )
        if not self.session.input_tool:
            raise PermissionDeniedError(
                f"No input actuation tool available for Linux {self.session.protocol} session.",
                code="missing_tooling",
                details=self.session.to_dict(),
            )
        return self.session.input_tool

    def _require_available_capture(self) -> str:
        if not self.session.is_linux:
            raise PermissionDeniedError(
                "LinuxNativeBackend screen capture is unavailable on non-Linux platform.",
                code="platform_mismatch",
                details={"platform": self.session.platform_name},
            )
        if self.session.protocol == "headless" or (
            self.session.protocol == "wayland" and not self.session.wayland_display
        ) or (self.session.protocol == "x11" and not self.session.x11_display):
            raise PermissionDeniedError(
                "No Wayland or X11 display found for screen capture.",
                code="missing_display",
                details=self.session.to_dict(),
            )
        if not self.session.capture_tool:
            raise PermissionDeniedError(
                f"No capture backend available for Linux {self.session.protocol} session.",
                code="missing_tooling",
                details=self.session.to_dict(),
            )
        if self.session.capture_tool == "pipewire_portal" and not self.session.portal_available:
            raise PermissionDeniedError(
                "Wayland XDG Desktop Portal / PipeWire ScreenCast permission unavailable.",
                code="portal_permission_denied",
                details=self.session.to_dict(),
            )
        return self.session.capture_tool

    def _execute(
        self,
        action: str,
        tool: str,
        command: Sequence[str],
        *,
        stdin_payload: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> ActuationReceipt:
        result = _invoke_runner(self._runner, command, input_text=stdin_payload)
        ok = result.returncode == 0
        receipt = ActuationReceipt(
            action=action,
            protocol=self.session.protocol,
            tool=tool,
            command=tuple(command),
            ok=ok,
            returncode=int(result.returncode),
            stdout=result.stdout,
            stderr=result.stderr,
            stdin_payload=stdin_payload,
            details=dict(details or {}),
        )
        if not ok:
            lowered_err = (result.stderr or "").lower()
            if "uinput" in lowered_err or "permission denied" in lowered_err:
                code = (
                    "uinput_permission_denied"
                    if "uinput" in lowered_err
                    else (
                        "portal_permission_denied"
                        if "portal" in lowered_err or "screencast" in lowered_err
                        else "permission_denied"
                    )
                )
                raise PermissionDeniedError(
                    f"Linux {action} failed with permission error via {tool}: {result.stderr}",
                    code=code,
                    details={"command": list(command), "stderr": result.stderr},
                )
            raise TerminalUIError(
                f"Linux {action} failed via {tool} (exit {result.returncode}): {result.stderr}",
                code="actuation_failed",
                details={"command": list(command), "returncode": result.returncode},
            )
        return receipt

    # --- Actuation Parity ---

    def click(
        self,
        x: int,
        y: int,
        *,
        button: str = "left",
        count: int = 1,
    ) -> ActuationReceipt:
        tool = self._require_available_input()
        cmd, stdin_payload = build_click_command(tool, x, y, button=button, count=count)
        return self._execute(
            "click",
            tool,
            cmd,
            stdin_payload=stdin_payload,
            details={"x": int(x), "y": int(y), "button": button, "count": int(count)},
        )

    def double_click(self, x: int, y: int, *, button: str = "left") -> ActuationReceipt:
        return self.click(x, y, button=button, count=2)

    def right_click(self, x: int, y: int) -> ActuationReceipt:
        return self.click(x, y, button="right", count=1)

    def drag(
        self,
        start_x: int,
        start_y: int,
        end_x: int,
        end_y: int,
        *,
        button: str = "left",
    ) -> ActuationReceipt:
        tool = self._require_available_input()
        cmd, stdin_payload = build_drag_command(
            tool, start_x, start_y, end_x, end_y, button=button
        )
        return self._execute(
            "drag",
            tool,
            cmd,
            stdin_payload=stdin_payload,
            details={
                "start": [int(start_x), int(start_y)],
                "end": [int(end_x), int(end_y)],
                "button": button,
            },
        )

    def scroll(self, x: int, y: int, *, dx: int = 0, dy: int = 0) -> ActuationReceipt:
        tool = self._require_available_input()
        cmd, stdin_payload = build_scroll_command(tool, x, y, dx=dx, dy=dy)
        return self._execute(
            "scroll",
            tool,
            cmd,
            stdin_payload=stdin_payload,
            details={"x": int(x), "y": int(y), "dx": int(dx), "dy": int(dy)},
        )

    def type_text(self, text: str) -> ActuationReceipt:
        tool = self._require_available_input()
        cmd, stdin_payload = build_type_text_command(tool, text)
        return self._execute(
            "type_text",
            tool,
            cmd,
            stdin_payload=stdin_payload,
            details={"length": len(text)},
        )

    def hotkey(self, *keys: str) -> ActuationReceipt:
        tool = self._require_available_input()
        cmd, stdin_payload = build_hotkey_command(tool, keys)
        return self._execute(
            "hotkey",
            tool,
            cmd,
            stdin_payload=stdin_payload,
            details={"keys": list(keys)},
        )

    def key_chord(self, keys: Sequence[str]) -> ActuationReceipt:
        return self.hotkey(*keys)

    def list_windows(self) -> list[LinuxWindow]:
        if not self.session.is_linux:
            raise PermissionDeniedError(
                "LinuxNativeBackend window listing unavailable on non-Linux platform.",
                code="platform_mismatch",
            )
        tool = self.session.window_tool
        if not tool:
            raise PermissionDeniedError(
                f"No window listing tool available for Linux {self.session.protocol} session.",
                code="missing_tooling",
            )
        if tool == "wmctrl":
            res = _invoke_runner(self._runner, ["wmctrl", "-l", "-p", "-G"])
            if res.returncode != 0:
                raise TerminalUIError(
                    f"wmctrl failed (exit {res.returncode}): {res.stderr}",
                    code="window_list_failed",
                )
            return parse_wmctrl_output(res.stdout)
        if tool == "swaymsg":
            res = _invoke_runner(self._runner, ["swaymsg", "-t", "get_tree"])
            if res.returncode != 0:
                raise TerminalUIError(
                    f"swaymsg failed (exit {res.returncode}): {res.stderr}",
                    code="window_list_failed",
                )
            return _parse_sway_tree(res.stdout)
        if tool == "hyprctl":
            res = _invoke_runner(self._runner, ["hyprctl", "clients", "-j"])
            if res.returncode != 0:
                raise TerminalUIError(
                    f"hyprctl failed (exit {res.returncode}): {res.stderr}",
                    code="window_list_failed",
                )
            return _parse_hyprctl_clients(res.stdout)
        raise PermissionDeniedError(
            f"Tool {tool!r} does not support window listing.",
            code="missing_tooling",
        )

    def focus_window(self, window_id: str) -> ActuationReceipt:
        if not self.session.is_linux:
            raise PermissionDeniedError(
                "LinuxNativeBackend window focus unavailable on non-Linux platform.",
                code="platform_mismatch",
            )
        tool = self.session.window_tool
        if not tool:
            raise PermissionDeniedError(
                f"No window focusing tool available for Linux {self.session.protocol} session.",
                code="missing_tooling",
            )
        cmd = build_focus_window_command(tool, window_id)
        return self._execute("focus_window", tool, cmd, details={"window_id": window_id})

    # --- Perception (AT-SPI2 + Privacy-Checked Screen Capture) ---

    def normalize_atspi_node(
        self,
        raw: Any,
        *,
        parent_path: str = "",
        index: int = 0,
    ) -> AXNode:
        return normalize_atspi_node(raw, parent_path=parent_path, index=index)

    def read_ax_tree(self, root: Any | None = None) -> list[AXNode]:
        if root is not None:
            return collect_atspi_tree(root)
        if not self.session.is_linux:
            raise PermissionDeniedError(
                "AT-SPI2 live tree read unavailable on non-Linux platform.",
                code="platform_mismatch",
            )
        if not self.session.atspi_available:
            raise PermissionDeniedError(
                "AT-SPI2 accessibility bus is unavailable.",
                code="atspi_unavailable",
            )
        if self.session.atspi_backend == "gi":
            gi_atspi = importlib.import_module("gi.repository.Atspi")
            desktop = gi_atspi.get_desktop(0)
            return collect_atspi_tree(desktop)
        raise PermissionDeniedError(
            "Direct D-Bus AT-SPI2 traversal requires an explicit root payload or python-gi.",
            code="atspi_gi_missing",
        )

    def capture_screen(
        self,
        output_path: str | Path | None = None,
        *,
        capture_dir: str | Path | None = None,
        region: tuple[int, int, int, int] | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
    ) -> CaptureResult:
        tool = self._require_available_capture()

        if output_path is None:
            base_dir = (
                Path(capture_dir)
                if capture_dir is not None
                else (
                    self._capture_root.joinpath(*DEFAULT_CAPTURE_SUBDIR)
                    if self._capture_root is not None
                    else Path.cwd().joinpath(*DEFAULT_CAPTURE_SUBDIR)
                )
            )
            target = base_dir / f"linux_{self.session.protocol}_{uuid.uuid4().hex[:12]}.png"
        else:
            target = Path(output_path)

        safe_path = validate_private_capture_path(target, allowed_root=self._capture_root)
        safe_path.parent.mkdir(parents=True, exist_ok=True)

        cmd = build_capture_command(tool, safe_path, region=region)
        self._execute(
            "capture_screen",
            tool,
            cmd,
            details={"region": list(region) if region is not None else None},
        )

        redacted_count = 0
        raw_bytes = safe_path.read_bytes() if safe_path.exists() else b""
        if sensitive_regions and raw_bytes.startswith(_PNG_SIGNATURE):
            redacted_bytes, redacted_count = redact_png_regions(
                raw_bytes,
                sensitive_regions,
                fill_rgb=PRIVACY_REDACTION_RGB,
            )
            safe_path.write_bytes(redacted_bytes)
            raw_bytes = redacted_bytes

        if os.name == "posix" and safe_path.exists():
            try:
                os.chmod(safe_path, 0o600)
            except OSError:
                pass

        digest = hashlib.sha256(raw_bytes).hexdigest()
        return CaptureResult(
            path=safe_path,
            sha256=digest,
            protocol=self.session.protocol,
            tool=tool,
            size_bytes=len(raw_bytes),
            redacted_regions_count=redacted_count,
            is_private=True,
            region=region,
        )


# ---------------------------------------------------------------------------
# Dynamic self-registration with fractalpus.cul.backends (if present)
# ---------------------------------------------------------------------------


def self_register_backend() -> bool:
    """Dynamically register :class:`LinuxNativeBackend` with ``fractalpus.cul.backends``.

    Safe no-op when ``fractalpus.cul.backends`` does not yet expose a registry.
    """
    pkg = sys.modules.get("fractalpus.cul.backends")
    if pkg is None:
        try:
            pkg = importlib.import_module("fractalpus.cul.backends")
        except ImportError:
            return False

    register_fn = getattr(pkg, "register_backend", None)
    if callable(register_fn):
        register_fn(BACKEND_NAME, LinuxNativeBackend)
        return True

    registry = getattr(pkg, "BACKEND_REGISTRY", None)
    if isinstance(registry, dict):
        registry[BACKEND_NAME] = LinuxNativeBackend
        return True

    return False


self_register_backend()
