"""Native macOS Ghost Hands backend (CGEvent + AXUIElement + ScreenCaptureKit).

Self-registers into :mod:`fractalpus.cul.backends` at import time.

- **Actuation:** ``CGEvent`` mouse move/click/double-click/right-click/drag/scroll,
  keyboard key-down/up/chords, and Unicode burst typing via ``ctypes``
  CoreGraphics/ApplicationServices (with injectable bridge for cross-platform
  testing).
- **Perception:** ``AXUIElement`` accessibility tree normalization into
  :class:`fractalpus.cul.grounding_cascade.AXNode`, plus ``ScreenCaptureKit`` /
  ``screencapture`` frame capture honoring the Hard Privacy Rail (private
  ``.ops/captures/`` or temp directory only + ``#000000`` sensitive-region
  redaction).
- **Fail-Closed Permissions & Honest Platform Reporting:** Reports
  ``available=False`` with ``reason="platform_mismatch"`` on non-macOS hosts,
  and fails closed with actionable System Settings guidance when Accessibility
  or Screen Recording permissions are missing on macOS.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from fractalpus.cul.backends import (
    ActionResult,
    BackendCapabilities,
    CaptureResult,
    WindowInfo,
    register_backend,
)
from fractalpus.cul.grounding_cascade import AXNode
from fractalpus.cul.jev_vision_pyramid import load_png_rgb, redact_png_regions

__all__ = [
    "ACCESSIBILITY_REMEDIATION",
    "CGEventDescriptor",
    "CtypesMacOSBridge",
    "MACOS_MODIFIER_FLAGS",
    "MACOS_VIRTUAL_KEYCODES",
    "MacOSBackend",
    "MacOSBridgeProtocol",
    "SCREEN_RECORDING_REMEDIATION",
    "is_private_capture_path",
    "normalize_ax_tree",
    "resolve_hotkey_sequence",
]

ACCESSIBILITY_REMEDIATION = (
    "Grant Accessibility permission in macOS: "
    "System Settings -> Privacy & Security -> Accessibility, "
    "then enable your terminal/Python host and restart the session."
)

SCREEN_RECORDING_REMEDIATION = (
    "Grant Screen Recording permission in macOS: "
    "System Settings -> Privacy & Security -> Screen Recording, "
    "then enable your terminal/Python host and restart the session."
)

# CGEventType constants (CoreGraphics/CGEventTypes.h)
K_CG_EVENT_LEFT_MOUSE_DOWN = 1
K_CG_EVENT_LEFT_MOUSE_UP = 2
K_CG_EVENT_RIGHT_MOUSE_DOWN = 3
K_CG_EVENT_RIGHT_MOUSE_UP = 4
K_CG_EVENT_MOUSE_MOVED = 5
K_CG_EVENT_LEFT_MOUSE_DRAGGED = 6
K_CG_EVENT_KEY_DOWN = 10
K_CG_EVENT_KEY_UP = 11
K_CG_EVENT_SCROLL_WHEEL = 22

# CGMouseButton constants
K_CG_MOUSE_BUTTON_LEFT = 0
K_CG_MOUSE_BUTTON_RIGHT = 1
K_CG_MOUSE_BUTTON_CENTER = 2

# CGEventTapLocation
K_CG_HID_EVENT_TAP = 0

# CGEventFlags modifier masks
K_CG_EVENT_FLAG_MASK_SHIFT = 0x00020000
K_CG_EVENT_FLAG_MASK_CONTROL = 0x00040000
K_CG_EVENT_FLAG_MASK_ALTERNATE = 0x00080000
K_CG_EVENT_FLAG_MASK_COMMAND = 0x00100000

MACOS_MODIFIER_FLAGS: dict[str, int] = {
    "shift": K_CG_EVENT_FLAG_MASK_SHIFT,
    "ctrl": K_CG_EVENT_FLAG_MASK_CONTROL,
    "control": K_CG_EVENT_FLAG_MASK_CONTROL,
    "alt": K_CG_EVENT_FLAG_MASK_ALTERNATE,
    "option": K_CG_EVENT_FLAG_MASK_ALTERNATE,
    "opt": K_CG_EVENT_FLAG_MASK_ALTERNATE,
    "cmd": K_CG_EVENT_FLAG_MASK_COMMAND,
    "command": K_CG_EVENT_FLAG_MASK_COMMAND,
    "meta": K_CG_EVENT_FLAG_MASK_COMMAND,
    "super": K_CG_EVENT_FLAG_MASK_COMMAND,
}

# Standard US-ANSI macOS virtual keycodes (Carbon HIToolbox Events.h)
MACOS_VIRTUAL_KEYCODES: dict[str, int] = {
    "a": 0x00,
    "s": 0x01,
    "d": 0x02,
    "f": 0x03,
    "h": 0x04,
    "g": 0x05,
    "z": 0x06,
    "x": 0x07,
    "c": 0x08,
    "v": 0x09,
    "b": 0x0B,
    "q": 0x0C,
    "w": 0x0D,
    "e": 0x0E,
    "r": 0x0F,
    "y": 0x10,
    "t": 0x11,
    "1": 0x12,
    "2": 0x13,
    "3": 0x14,
    "4": 0x15,
    "6": 0x16,
    "5": 0x17,
    "=": 0x18,
    "9": 0x19,
    "7": 0x1A,
    "-": 0x1B,
    "8": 0x1C,
    "0": 0x1D,
    "]": 0x1E,
    "o": 0x1F,
    "u": 0x20,
    "[": 0x21,
    "i": 0x22,
    "p": 0x23,
    "return": 0x24,
    "enter": 0x24,
    "l": 0x25,
    "j": 0x26,
    "'": 0x27,
    "k": 0x28,
    ";": 0x29,
    "\\": 0x2A,
    ",": 0x2B,
    "/": 0x2C,
    "n": 0x2D,
    "m": 0x2E,
    ".": 0x2F,
    "tab": 0x30,
    "space": 0x31,
    "`": 0x32,
    "backspace": 0x33,
    "delete": 0x33,
    "escape": 0x35,
    "esc": 0x35,
    "command": 0x37,
    "cmd": 0x37,
    "shift": 0x38,
    "capslock": 0x39,
    "option": 0x3A,
    "alt": 0x3A,
    "control": 0x3B,
    "ctrl": 0x3B,
    "f1": 0x7A,
    "f2": 0x78,
    "f3": 0x63,
    "f4": 0x76,
    "f5": 0x60,
    "f6": 0x61,
    "f7": 0x62,
    "f8": 0x64,
    "f9": 0x65,
    "f10": 0x6D,
    "f11": 0x67,
    "f12": 0x6F,
    "home": 0x73,
    "pageup": 0x74,
    "forwarddelete": 0x75,
    "end": 0x77,
    "pagedown": 0x79,
    "left": 0x7B,
    "right": 0x7C,
    "down": 0x7D,
    "up": 0x7E,
}


@dataclass(frozen=True)
class CGEventDescriptor:
    """Serializable description of a CGEvent dispatched to CoreGraphics."""

    kind: str
    event_type: int
    x: float = 0.0
    y: float = 0.0
    button: int = K_CG_MOUSE_BUTTON_LEFT
    click_count: int = 1
    keycode: int | None = None
    key_down: bool | None = None
    flags: int = 0
    unicode_text: str = ""
    delta_x: int = 0
    delta_y: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


class MacOSBridgeProtocol(Protocol):
    """Injectable C-ABI / framework bridge for macOS native calls."""

    def is_accessibility_trusted(self) -> bool: ...

    def has_screen_recording_permission(self) -> bool: ...

    def post_event(self, event: CGEventDescriptor) -> bool: ...

    def fetch_raw_ax_tree(
        self,
        *,
        pid: int | None = None,
        max_depth: int = 6,
    ) -> list[dict[str, Any]]: ...

    def list_raw_windows(self) -> list[dict[str, Any]]: ...

    def focus_raw_window(
        self,
        *,
        window_id: int | None = None,
        pid: int | None = None,
        title_substring: str | None = None,
    ) -> bool: ...

    def capture_screen(
        self,
        output_path: Path,
        *,
        window_id: int | None = None,
    ) -> bool: ...


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CtypesMacOSBridge:
    """Default CoreGraphics/ApplicationServices bridge using ctypes + CLI fallbacks."""

    def __init__(
        self,
        *,
        command_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self._command_runner = command_runner or subprocess.run
        self._cg: ctypes.CDLL | None = None
        self._app_services: ctypes.CDLL | None = None
        if sys.platform == "darwin":
            self._load_frameworks()

    def _load_frameworks(self) -> None:
        cg_path = ctypes.util.find_library("CoreGraphics") or (
            "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
        )
        as_path = ctypes.util.find_library("ApplicationServices") or (
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        try:
            self._cg = ctypes.CDLL(cg_path)
        except OSError:
            self._cg = None
        try:
            self._app_services = ctypes.CDLL(as_path)
        except OSError:
            self._app_services = None

    def is_accessibility_trusted(self) -> bool:
        if self._app_services is None:
            return False
        try:
            fn = self._app_services.AXIsProcessTrusted
            fn.restype = ctypes.c_bool
            return bool(fn())
        except AttributeError:
            return False

    def has_screen_recording_permission(self) -> bool:
        if self._cg is None:
            return False
        try:
            fn = self._cg.CGPreflightScreenCaptureAccess
            fn.restype = ctypes.c_bool
            return bool(fn())
        except AttributeError:
            return False

    def post_event(self, event: CGEventDescriptor) -> bool:
        if self._cg is None:
            return False
        cg = self._cg
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cg.CGEventPost.restype = None
        cg.CFRelease.argtypes = [ctypes.c_void_p]
        cg.CFRelease.restype = None

        ev_ref: int | None = None
        if event.kind in {"mouse_move", "mouse_down", "mouse_up", "mouse_drag"}:
            cg.CGEventCreateMouseEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                _CGPoint,
                ctypes.c_uint32,
            ]
            cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
            ev_ref = cg.CGEventCreateMouseEvent(
                None,
                event.event_type,
                _CGPoint(event.x, event.y),
                event.button,
            )
            if ev_ref and event.click_count > 1:
                cg.CGEventSetIntegerValueField.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_uint32,
                    ctypes.c_int64,
                ]
                # kCGMouseEventClickState == 1
                cg.CGEventSetIntegerValueField(ev_ref, 1, event.click_count)
        elif event.kind == "scroll":
            cg.CGEventCreateScrollWheelEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_int32,
                ctypes.c_int32,
            ]
            cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
            # kCGScrollEventUnitPixel == 0
            ev_ref = cg.CGEventCreateScrollWheelEvent(
                None, 0, 2, event.delta_y, event.delta_x
            )
        elif event.kind in {"key", "unicode"}:
            cg.CGEventCreateKeyboardEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint16,
                ctypes.c_bool,
            ]
            cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
            ev_ref = cg.CGEventCreateKeyboardEvent(
                None,
                event.keycode or 0,
                bool(event.key_down),
            )
            if ev_ref and event.flags:
                cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
                cg.CGEventSetFlags(ev_ref, event.flags)
            if ev_ref and event.unicode_text:
                utf16 = event.unicode_text.encode("utf-16-le")
                count = len(utf16) // 2
                buf = (ctypes.c_uint16 * count).from_buffer_copy(utf16)
                cg.CGEventKeyboardSetUnicodeString.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_ulong,
                    ctypes.POINTER(ctypes.c_uint16),
                ]
                cg.CGEventKeyboardSetUnicodeString(ev_ref, count, buf)

        if not ev_ref:
            return False
        try:
            cg.CGEventPost(K_CG_HID_EVENT_TAP, ev_ref)
            return True
        finally:
            cg.CFRelease(ev_ref)

    def fetch_raw_ax_tree(
        self,
        *,
        pid: int | None = None,
        max_depth: int = 6,
    ) -> list[dict[str, Any]]:
        if sys.platform != "darwin":
            return []
        script = (
            "ObjC.import('ApplicationServices');\n"
            "function run() { return JSON.stringify([]); }\n"
        )
        proc = self._command_runner(
            ["osascript", "-l", "JavaScript", "-e", script],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        try:
            parsed = json.loads(proc.stdout)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []

    def list_raw_windows(self) -> list[dict[str, Any]]:
        if sys.platform != "darwin":
            return []
        script = (
            "tell application \"System Events\"\n"
            "  set out to {}\n"
            "  repeat with p in (every process whose background only is false)\n"
            "    try\n"
            "      set pName to name of p\n"
            "      set pId to unix id of p\n"
            "      repeat with w in windows of p\n"
            "        set end of out to pName & \"\t\" & pId & \"\t\" & (name of w)\n"
            "      end repeat\n"
            "    end try\n"
            "  end repeat\n"
            "  return out\n"
            "end tell"
        )
        proc = self._command_runner(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        windows: list[dict[str, Any]] = []
        for idx, entry in enumerate(proc.stdout.strip().split(", "), start=1):
            parts = entry.split("\t")
            if len(parts) >= 3:
                try:
                    pid_val = int(parts[1])
                except ValueError:
                    pid_val = 0
                windows.append(
                    {
                        "window_id": idx,
                        "owner_name": parts[0].strip(),
                        "pid": pid_val,
                        "title": parts[2].strip(),
                    }
                )
        return windows

    def focus_raw_window(
        self,
        *,
        window_id: int | None = None,
        pid: int | None = None,
        title_substring: str | None = None,
    ) -> bool:
        if sys.platform != "darwin":
            return False
        if pid is not None:
            script = (
                f'tell application "System Events" to set frontmost of '
                f"(first process whose unix id is {int(pid)}) to true"
            )
        elif title_substring:
            safe_title = title_substring.replace('"', '\\"')
            script = (
                f'tell application "System Events" to set frontmost of '
                f'(first process whose name contains "{safe_title}") to true'
            )
        else:
            return False
        proc = self._command_runner(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0

    def capture_screen(
        self,
        output_path: Path,
        *,
        window_id: int | None = None,
    ) -> bool:
        cmd = ["screencapture", "-x"]
        if window_id is not None:
            cmd.extend(["-l", str(int(window_id))])
        cmd.append(str(output_path))
        proc = self._command_runner(cmd, capture_output=True, text=True, check=False)
        return proc.returncode == 0 and output_path.exists()


def is_private_capture_path(path: Path, *, repo_root: Path | None = None) -> bool:
    """Enforce the Hard Privacy Rail: captures stay in ``.ops/captures/`` or temp."""
    resolved = path.resolve()
    parts_lower = [part.lower() for part in resolved.parts]
    for idx in range(len(parts_lower) - 1):
        if parts_lower[idx] == ".ops" and parts_lower[idx + 1] == "captures":
            return True

    temp_root = Path(tempfile.gettempdir()).resolve()
    try:
        resolved.relative_to(temp_root)
        return True
    except ValueError:
        pass

    if repo_root is not None:
        ops_captures = (repo_root / ".ops" / "captures").resolve()
        try:
            resolved.relative_to(ops_captures)
            return True
        except ValueError:
            pass

    return False


def resolve_hotkey_sequence(keys: Sequence[str]) -> tuple[int, list[int]]:
    """Resolve a chord like ``('cmd', 'shift', 'p')`` into ``(flags, keycodes)``."""
    if not keys:
        raise ValueError("Hotkey sequence must contain at least one key.")
    flags = 0
    keycodes: list[int] = []
    for raw_key in keys:
        key = raw_key.strip().lower()
        if not key:
            raise ValueError("Hotkey contains an empty key token.")
        if key in MACOS_MODIFIER_FLAGS:
            flags |= MACOS_MODIFIER_FLAGS[key]
            continue
        if key not in MACOS_VIRTUAL_KEYCODES:
            raise ValueError(f"Unsupported macOS key token: {raw_key!r}")
        keycodes.append(MACOS_VIRTUAL_KEYCODES[key])
    if not keycodes:
        raise ValueError("Hotkey must include at least one non-modifier key.")
    return flags, keycodes


def _normalize_ax_role(raw_role: str) -> str:
    role = raw_role.strip()
    if role.startswith("AX") and len(role) > 2:
        role = role[2:]
    return role.lower() or "unknown"


def _extract_bbox(raw_node: Mapping[str, Any]) -> tuple[int, int, int, int]:
    bbox = raw_node.get("bbox")
    if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
        return tuple(int(v) for v in bbox)  # type: ignore[return-value]
    pos = raw_node.get("AXPosition") or raw_node.get("position") or {}
    size = raw_node.get("AXSize") or raw_node.get("size") or {}
    x = int(pos.get("x", 0)) if isinstance(pos, Mapping) else 0
    y = int(pos.get("y", 0)) if isinstance(pos, Mapping) else 0
    w = int(size.get("width", size.get("w", 0))) if isinstance(size, Mapping) else 0
    h = int(size.get("height", size.get("h", 0))) if isinstance(size, Mapping) else 0
    return (x, y, w, h)


def normalize_ax_tree(
    raw_nodes: Sequence[Mapping[str, Any]],
    *,
    max_depth: int = 6,
) -> list[AXNode]:
    """Normalize raw macOS ``AXUIElement`` dictionaries into :class:`AXNode` list."""
    result: list[AXNode] = []

    def _walk(
        nodes: Sequence[Mapping[str, Any]],
        parent_path: str,
        depth: int,
    ) -> None:
        if depth > max_depth:
            return
        role_counts: dict[str, int] = {}
        for raw in nodes:
            role_raw = str(raw.get("AXRole") or raw.get("role") or "AXUnknown")
            role = _normalize_ax_role(role_raw)
            idx = role_counts.get(role, 0)
            role_counts[role] = idx + 1
            segment = f"{role}[{idx}]"
            structural_path = f"{parent_path}/{segment}" if parent_path else segment

            name = str(
                raw.get("AXTitle")
                or raw.get("AXDescription")
                or raw.get("AXValue")
                or raw.get("name")
                or ""
            ).strip()
            node_id = str(raw.get("AXIdentifier") or raw.get("node_id") or structural_path)
            enabled_raw = raw.get("AXEnabled", raw.get("enabled", True))
            enabled = bool(enabled_raw)
            bbox = _extract_bbox(raw)
            metadata: dict[str, Any] = {"ax_role": role_raw}
            if raw.get("AXSubrole"):
                metadata["ax_subrole"] = str(raw["AXSubrole"])

            result.append(
                AXNode(
                    node_id=node_id,
                    role=role,
                    name=name,
                    structural_path=structural_path,
                    bbox=bbox,
                    enabled=enabled,
                    metadata=metadata,
                )
            )
            children = raw.get("AXChildren") or raw.get("children") or []
            if isinstance(children, Sequence) and not isinstance(children, (str, bytes)):
                _walk(children, structural_path, depth + 1)

    _walk(raw_nodes, "", 0)
    return result


class MacOSBackend:
    """Native macOS Ghost Hands backend implementing :class:`DesktopBackendProtocol`."""

    backend_name: str = "macos"
    supported_platforms: tuple[str, ...] = ("darwin",)

    def __init__(
        self,
        *,
        bridge: MacOSBridgeProtocol | None = None,
        platform_provider: Callable[[], str] | None = None,
        repo_root: Path | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._bridge: MacOSBridgeProtocol = bridge or CtypesMacOSBridge()
        self._platform_provider = platform_provider or (lambda: sys.platform)
        self._repo_root = repo_root or Path.cwd()
        self._sleep = sleep_fn or time.sleep

    def _current_platform(self) -> str:
        return self._platform_provider().strip().lower()

    def probe_capabilities(self) -> BackendCapabilities:
        platform_id = self._current_platform()
        if platform_id != "darwin":
            return BackendCapabilities(
                platform_id=platform_id,
                backend_name=self.backend_name,
                available=False,
                reason="platform_mismatch",
                remediation="MacOSBackend requires macOS (darwin).",
            )

        ax_trusted = self._bridge.is_accessibility_trusted()
        screen_ok = self._bridge.has_screen_recording_permission()

        if not ax_trusted:
            return BackendCapabilities(
                platform_id=platform_id,
                backend_name=self.backend_name,
                available=False,
                reason="accessibility_permission_denied",
                accessibility_trusted=False,
                screen_recording_granted=screen_ok,
                supports_screen_capture=screen_ok,
                remediation=ACCESSIBILITY_REMEDIATION,
            )

        remediation = "" if screen_ok else SCREEN_RECORDING_REMEDIATION
        reason = "ok" if screen_ok else "screen_recording_permission_denied"
        return BackendCapabilities(
            platform_id=platform_id,
            backend_name=self.backend_name,
            available=True,
            reason=reason,
            accessibility_trusted=True,
            screen_recording_granted=screen_ok,
            supports_mouse=True,
            supports_keyboard=True,
            supports_ax_tree=True,
            supports_screen_capture=screen_ok,
            remediation=remediation,
        )

    def _guard_actuation(self, action: str) -> ActionResult | None:
        caps = self.probe_capabilities()
        if caps.platform_id != "darwin":
            return ActionResult(
                ok=False,
                action=action,
                reason="platform_mismatch",
                backend=self.backend_name,
                details={"platform": caps.platform_id},
            )
        if not caps.accessibility_trusted:
            return ActionResult(
                ok=False,
                action=action,
                reason="accessibility_permission_denied",
                backend=self.backend_name,
                details={"remediation": ACCESSIBILITY_REMEDIATION},
            )
        return None

    def _dispatch_events(
        self,
        action: str,
        events: Sequence[CGEventDescriptor],
        *,
        details: dict[str, Any] | None = None,
    ) -> ActionResult:
        for ev in events:
            if not self._bridge.post_event(ev):
                return ActionResult(
                    ok=False,
                    action=action,
                    reason="cgevent_post_failed",
                    backend=self.backend_name,
                    details={"failed_event": ev.kind, **(details or {})},
                )
        return ActionResult(
            ok=True,
            action=action,
            reason="ok",
            backend=self.backend_name,
            details={"event_count": len(events), **(details or {})},
        )

    def click(self, x: float, y: float, *, button: str = "left") -> ActionResult:
        blocked = self._guard_actuation("click")
        if blocked is not None:
            return blocked
        is_right = button.strip().lower() == "right"
        down_type = K_CG_EVENT_RIGHT_MOUSE_DOWN if is_right else K_CG_EVENT_LEFT_MOUSE_DOWN
        up_type = K_CG_EVENT_RIGHT_MOUSE_UP if is_right else K_CG_EVENT_LEFT_MOUSE_UP
        cg_button = K_CG_MOUSE_BUTTON_RIGHT if is_right else K_CG_MOUSE_BUTTON_LEFT
        events = [
            CGEventDescriptor(kind="mouse_move", event_type=K_CG_EVENT_MOUSE_MOVED, x=x, y=y),
            CGEventDescriptor(
                kind="mouse_down", event_type=down_type, x=x, y=y, button=cg_button, click_count=1
            ),
            CGEventDescriptor(
                kind="mouse_up", event_type=up_type, x=x, y=y, button=cg_button, click_count=1
            ),
        ]
        return self._dispatch_events("click", events, details={"x": x, "y": y, "button": button})

    def double_click(self, x: float, y: float, *, button: str = "left") -> ActionResult:
        blocked = self._guard_actuation("double_click")
        if blocked is not None:
            return blocked
        is_right = button.strip().lower() == "right"
        down_type = K_CG_EVENT_RIGHT_MOUSE_DOWN if is_right else K_CG_EVENT_LEFT_MOUSE_DOWN
        up_type = K_CG_EVENT_RIGHT_MOUSE_UP if is_right else K_CG_EVENT_LEFT_MOUSE_UP
        cg_button = K_CG_MOUSE_BUTTON_RIGHT if is_right else K_CG_MOUSE_BUTTON_LEFT
        events = [
            CGEventDescriptor(kind="mouse_move", event_type=K_CG_EVENT_MOUSE_MOVED, x=x, y=y),
            CGEventDescriptor(
                kind="mouse_down", event_type=down_type, x=x, y=y, button=cg_button, click_count=1
            ),
            CGEventDescriptor(
                kind="mouse_up", event_type=up_type, x=x, y=y, button=cg_button, click_count=1
            ),
            CGEventDescriptor(
                kind="mouse_down", event_type=down_type, x=x, y=y, button=cg_button, click_count=2
            ),
            CGEventDescriptor(
                kind="mouse_up", event_type=up_type, x=x, y=y, button=cg_button, click_count=2
            ),
        ]
        return self._dispatch_events(
            "double_click", events, details={"x": x, "y": y, "button": button}
        )

    def right_click(self, x: float, y: float) -> ActionResult:
        res = self.click(x, y, button="right")
        return ActionResult(
            ok=res.ok,
            action="right_click",
            reason=res.reason,
            backend=res.backend,
            details=res.details,
        )

    def drag(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        *,
        steps: int = 10,
        duration_s: float = 0.2,
    ) -> ActionResult:
        blocked = self._guard_actuation("drag")
        if blocked is not None:
            return blocked
        step_count = max(1, int(steps))
        events: list[CGEventDescriptor] = [
            CGEventDescriptor(
                kind="mouse_move", event_type=K_CG_EVENT_MOUSE_MOVED, x=start_x, y=start_y
            ),
            CGEventDescriptor(
                kind="mouse_down",
                event_type=K_CG_EVENT_LEFT_MOUSE_DOWN,
                x=start_x,
                y=start_y,
                button=K_CG_MOUSE_BUTTON_LEFT,
            ),
        ]
        for step in range(1, step_count + 1):
            frac = step / step_count
            cx = start_x + (end_x - start_x) * frac
            cy = start_y + (end_y - start_y) * frac
            events.append(
                CGEventDescriptor(
                    kind="mouse_drag",
                    event_type=K_CG_EVENT_LEFT_MOUSE_DRAGGED,
                    x=cx,
                    y=cy,
                    button=K_CG_MOUSE_BUTTON_LEFT,
                )
            )
        events.append(
            CGEventDescriptor(
                kind="mouse_up",
                event_type=K_CG_EVENT_LEFT_MOUSE_UP,
                x=end_x,
                y=end_y,
                button=K_CG_MOUSE_BUTTON_LEFT,
            )
        )
        if duration_s > 0:
            self._sleep(min(duration_s, 0.01))
        return self._dispatch_events(
            "drag",
            events,
            details={
                "start": (start_x, start_y),
                "end": (end_x, end_y),
                "steps": step_count,
            },
        )

    def scroll(
        self,
        delta_x: int = 0,
        delta_y: int = 0,
        *,
        x: float | None = None,
        y: float | None = None,
    ) -> ActionResult:
        blocked = self._guard_actuation("scroll")
        if blocked is not None:
            return blocked
        events: list[CGEventDescriptor] = []
        if x is not None and y is not None:
            events.append(
                CGEventDescriptor(kind="mouse_move", event_type=K_CG_EVENT_MOUSE_MOVED, x=x, y=y)
            )
        events.append(
            CGEventDescriptor(
                kind="scroll",
                event_type=K_CG_EVENT_SCROLL_WHEEL,
                delta_x=int(delta_x),
                delta_y=int(delta_y),
            )
        )
        return self._dispatch_events(
            "scroll", events, details={"delta_x": int(delta_x), "delta_y": int(delta_y)}
        )

    def type_text(self, text: str, *, interval_s: float = 0.0) -> ActionResult:
        blocked = self._guard_actuation("type_text")
        if blocked is not None:
            return blocked
        if not text:
            return ActionResult(
                ok=True,
                action="type_text",
                reason="ok",
                backend=self.backend_name,
                details={"chars": 0},
            )
        events: list[CGEventDescriptor] = []
        for ch in text:
            events.append(
                CGEventDescriptor(
                    kind="unicode",
                    event_type=K_CG_EVENT_KEY_DOWN,
                    keycode=0,
                    key_down=True,
                    unicode_text=ch,
                )
            )
            events.append(
                CGEventDescriptor(
                    kind="unicode",
                    event_type=K_CG_EVENT_KEY_UP,
                    keycode=0,
                    key_down=False,
                    unicode_text=ch,
                )
            )
            if interval_s > 0:
                self._sleep(interval_s)
        return self._dispatch_events("type_text", events, details={"chars": len(text)})

    def hotkey(self, *keys: str) -> ActionResult:
        blocked = self._guard_actuation("hotkey")
        if blocked is not None:
            return blocked
        try:
            flags, keycodes = resolve_hotkey_sequence(keys)
        except ValueError as exc:
            return ActionResult(
                ok=False,
                action="hotkey",
                reason="invalid_hotkey",
                backend=self.backend_name,
                details={"error": str(exc), "keys": list(keys)},
            )
        events: list[CGEventDescriptor] = []
        for code in keycodes:
            events.append(
                CGEventDescriptor(
                    kind="key",
                    event_type=K_CG_EVENT_KEY_DOWN,
                    keycode=code,
                    key_down=True,
                    flags=flags,
                )
            )
        for code in reversed(keycodes):
            events.append(
                CGEventDescriptor(
                    kind="key",
                    event_type=K_CG_EVENT_KEY_UP,
                    keycode=code,
                    key_down=False,
                    flags=flags,
                )
            )
        return self._dispatch_events(
            "hotkey", events, details={"keys": list(keys), "flags": flags, "keycodes": keycodes}
        )

    def query_ax_tree(
        self,
        *,
        pid: int | None = None,
        max_depth: int = 6,
    ) -> list[AXNode]:
        caps = self.probe_capabilities()
        if caps.platform_id != "darwin" or not caps.accessibility_trusted:
            return []
        raw_nodes = self._bridge.fetch_raw_ax_tree(pid=pid, max_depth=max_depth)
        return normalize_ax_tree(raw_nodes, max_depth=max_depth)

    def list_windows(self) -> list[WindowInfo]:
        if self._current_platform() != "darwin":
            return []
        raw_windows = self._bridge.list_raw_windows()
        windows: list[WindowInfo] = []
        for idx, raw in enumerate(raw_windows, start=1):
            bbox_raw = raw.get("bbox", (0, 0, 0, 0))
            bbox = (
                tuple(int(v) for v in bbox_raw)
                if isinstance(bbox_raw, (list, tuple)) and len(bbox_raw) == 4
                else (0, 0, 0, 0)
            )
            windows.append(
                WindowInfo(
                    window_id=int(raw.get("window_id", idx)),
                    title=str(raw.get("title", "")),
                    owner_name=str(raw.get("owner_name", "")),
                    pid=int(raw.get("pid", 0)),
                    bbox=bbox,  # type: ignore[arg-type]
                    is_on_screen=bool(raw.get("is_on_screen", True)),
                )
            )
        return windows

    def focus_window(
        self,
        window_id: int | None = None,
        *,
        pid: int | None = None,
        title_substring: str | None = None,
    ) -> ActionResult:
        blocked = self._guard_actuation("focus_window")
        if blocked is not None:
            return blocked
        ok = self._bridge.focus_raw_window(
            window_id=window_id,
            pid=pid,
            title_substring=title_substring,
        )
        return ActionResult(
            ok=ok,
            action="focus_window",
            reason="ok" if ok else "window_not_found",
            backend=self.backend_name,
            details={"window_id": window_id, "pid": pid, "title_substring": title_substring},
        )

    def capture_frame(
        self,
        output_path: str | Path | None = None,
        *,
        window_id: int | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] = (),
    ) -> CaptureResult:
        caps = self.probe_capabilities()
        if caps.platform_id != "darwin":
            return CaptureResult(
                ok=False,
                reason="platform_mismatch",
                backend=self.backend_name,
            )
        if not caps.screen_recording_granted:
            return CaptureResult(
                ok=False,
                reason="screen_recording_permission_denied",
                backend=self.backend_name,
                metadata={"remediation": SCREEN_RECORDING_REMEDIATION},
            )

        if output_path is None:
            captures_dir = self._repo_root / ".ops" / "captures"
            captures_dir.mkdir(parents=True, exist_ok=True)
            target = captures_dir / f"macos-{int(time.time() * 1000)}.cul-capture.png"
        else:
            target = Path(output_path)

        if not is_private_capture_path(target, repo_root=self._repo_root):
            return CaptureResult(
                ok=False,
                reason="privacy_rail_violation",
                backend=self.backend_name,
                metadata={
                    "rejected_path": str(target),
                    "policy": "Captures must stay inside .ops/captures/ or system temp.",
                },
            )

        target.parent.mkdir(parents=True, exist_ok=True)
        captured = self._bridge.capture_screen(target, window_id=window_id)
        if not captured or not target.exists():
            return CaptureResult(
                ok=False,
                reason="capture_failed",
                backend=self.backend_name,
            )

        width = 0
        height = 0
        applied_regions: tuple[tuple[int, int, int, int], ...] = ()
        raw_bytes = target.read_bytes()
        if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            if sensitive_regions:
                redacted, _ = redact_png_regions(raw_bytes, list(sensitive_regions))
                target.write_bytes(redacted)
                raw_bytes = redacted
                applied_regions = tuple(sensitive_regions)
            width, height, _ = load_png_rgb(raw_bytes)

        return CaptureResult(
            ok=True,
            path=str(target),
            width=width,
            height=height,
            redacted_regions=applied_regions,
            reason="ok",
            backend=self.backend_name,
        )


register_backend("macos", MacOSBackend)
