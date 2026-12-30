"""Universal Desktop App Live Crucible for Ghost Hands.

Proves that Ghost Hands' closed-loop ``observe -> ground -> act -> verify``
engine operates generically on arbitrary native GUI applications with zero
app-specific hardcoding, scripts, or window-title conditionals.

Five universal crucible scenarios:
1. ``menu_hotkey_discovery`` — Dynamic menu & shortcut discovery + execution
   via :class:`~fractalpus.ghost_hands.menu_hotkey_discovery.MenuHotkeyDiscovery`.
2. ``text_entry_delta`` — Text entry + objective before/after visual or UI-state
   delta verification via :class:`~fractalpus.ghost_hands.delta_verifier.DeltaVerifier`.
3. ``drag_gesture_delta`` — Pointer drag / slider / canvas gesture execution +
   delta confirmation.
4. ``multi_window_isolation`` — Multi-window background isolation asserting
   ``focus_stolen == False``, ``cursor_stolen == False``, and
   ``cursor_displacement_px == 0`` via :class:`~fractalpus.ghost_hands.hdesk_barrier.ForegroundFocusGuard`.
5. ``fail_closed_unavailability`` — Fail-closed reporting (``ok: False`` with
   explicit ``reason``, ``error_code``, and ``unavailable_reason``) whenever
   native ``ghost-hands-cli`` or the display server is unavailable.

Hard Privacy Rail:
All live captures and recordings stay strictly inside local gitignored
``.ops/captures/`` (default ``.ops/captures/app_crucible``).
"""

from __future__ import annotations

import ctypes
import datetime as _dt
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid
import zlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.creative_packs.hands import (
    discover_registered_heavy_app_packs,
)
from fractalpus.ghost_hands.delta_verifier import (
    DeltaVerificationResult,
    DeltaVerifier,
)
from fractalpus.ghost_hands.hdesk_barrier import (
    ForegroundFocusGuard,
    ForegroundFocusProbe,
    ForegroundSnapshot,
    Win32ForegroundFocusProbe,
)
from fractalpus.ghost_hands.menu_hotkey_discovery import (
    MenuDiscoveryMatch,
    MenuHotkeyDiscovery,
    MenuTreeSnapshot,
    extract_menu_tree,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    validate_private_output_dir,
)

__all__ = [
    "CRUCIBLE_SCENARIO_IDS",
    "EXECUTION_MODE_LIVE_OS_APP",
    "EXECUTION_MODE_PROTOCOL_LOOPBACK",
    "EXECUTION_MODE_SYNTHETIC_HOST",
    "PROVENANCE_NATIVE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "VALID_EXECUTION_MODES",
    "CrucibleReport",
    "CrucibleScenarioResult",
    "HeavyAppCrucibleResult",
    "IsolationTelemetry",
    "NativeAvailabilityReport",
    "NativeCrucibleBackend",
    "SurfaceDescriptor",
    "UniversalAppCrucible",
    "check_native_availability",
    "enforce_honesty_ladder",
    "open_native_crucible_backend",
    "resolve_crucible_capture_dir",
    "resolve_ghost_hands_cli_binary",
    "run_heavy_app_crucible",
    "run_universal_app_crucible",
]

PROVENANCE_NATIVE_LIVE = "native_live"
PROVENANCE_SYNTHETIC = "synthetic"

CRUCIBLE_SCENARIO_IDS: tuple[str, ...] = (
    "menu_hotkey_discovery",
    "text_entry_delta",
    "drag_gesture_delta",
    "multi_window_isolation",
    "fail_closed_unavailability",
)

_DEFAULT_CAPTURES_REL = Path(".ops") / "captures" / "app_crucible"


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_repo_root(repo_root: str | os.PathLike[str] | None = None) -> Path:
    if repo_root is not None:
        return Path(repo_root).resolve()
    here = Path(__file__).resolve()
    for candidate in (here.parent.parent.parent, Path.cwd().resolve()):
        if (candidate / ".ops").is_dir() or (candidate / ".git").exists():
            return candidate
    return Path.cwd().resolve()


def _repo_rel(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def resolve_crucible_capture_dir(
    repo_root: str | os.PathLike[str] | None = None,
    output_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve and validate the crucible capture directory inside ``.ops/captures/``.

    Enforces the Hard Privacy Rail: paths must stay strictly inside
    ``<repo_root>/.ops/captures/`` (never tracked in git) and may not use
    ``..`` traversal or UNC/device paths.
    """
    root = _resolve_repo_root(repo_root)
    captures_root = (root / ".ops" / "captures").resolve()

    if output_dir is None:
        target = (root / _DEFAULT_CAPTURES_REL).resolve()
    else:
        raw_str = str(output_dir)
        if ".." in Path(raw_str).parts:
            raise PrivatePathViolationError(
                f"Privacy rail violation: traversal segments forbidden in output_dir: {raw_str!r}"
            )
        raw = Path(raw_str)
        target = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
        try:
            target.relative_to(captures_root)
        except ValueError as exc:
            # Also verify against privacy_rail if caller attempted an outside path.
            try:
                validate_private_output_dir(target, repo_root=root, create=False)
            except PrivatePathViolationError:
                pass
            raise PrivatePathViolationError(
                f"Privacy rail violation: crucible captures must stay inside {captures_root}, got {target}"
            ) from exc

    target.mkdir(parents=True, exist_ok=True)
    return target


def _default_cursor_pos() -> tuple[int, int]:
    """Return host cursor ``(x, y)`` on Windows, or ``(0, 0)`` elsewhere."""
    if sys.platform != "win32":
        return (0, 0)
    try:
        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        user32 = ctypes.windll.user32
        pt = _POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:  # noqa: S110, BLE001 — best-effort host cursor probe
        pass
    return (0, 0)


def resolve_ghost_hands_cli_binary(
    repo_root: str | os.PathLike[str] | None = None,
) -> Path | None:
    """Locate the native ``ghost-hands-cli`` executable if built or on PATH."""
    env_override = os.environ.get("FRACTALPUS_GHOST_HANDS_CLI", "").strip()
    if env_override:
        cand = Path(env_override).expanduser()
        if cand.is_file():
            return cand.resolve()

    exe_name = "ghost-hands-cli.exe" if sys.platform == "win32" else "ghost-hands-cli"
    root = _resolve_repo_root(repo_root)
    candidates = [
        root / "crates" / "fractalpus-ghost-hands" / "target" / "release" / exe_name,
        root / "crates" / "fractalpus-ghost-hands" / "target" / "debug" / exe_name,
        root / "target" / "release" / exe_name,
        root / "target" / "debug" / exe_name,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()

    on_path = shutil.which(exe_name) or shutil.which("ghost-hands-cli")
    if on_path:
        return Path(on_path).resolve()
    return None


def _default_display_available() -> tuple[bool, str | None]:
    """Check whether a native desktop display server is reachable."""
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetDesktopWindow()
            if hwnd:
                return (True, None)
            return (False, "win32_desktop_window_unavailable")
        except Exception as exc:  # noqa: BLE001
            return (False, f"win32_user32_unavailable:{type(exc).__name__}")
    if sys.platform == "darwin":
        # macOS WindowServer is unavailable only in explicit headless SSH without Aqua.
        if os.environ.get("TERM_PROGRAM") or os.environ.get("DISPLAY") or os.environ.get("SSH_CONNECTION") is None:
            return (True, None)
        return (False, "macos_window_server_unavailable")
    # Linux / BSD: require X11 DISPLAY or Wayland WAYLAND_DISPLAY
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return (True, None)
    return (False, "display_server_unavailable_no_DISPLAY_or_WAYLAND_DISPLAY")


def _probe_cli_binary(cli_path: Path, *, timeout_sec: float = 5.0) -> tuple[bool, bool | None, str | None]:
    """Execute ``ghost-hands-cli --version --json`` to verify the binary runs."""
    try:
        proc = subprocess.run(
            [str(cli_path), "--version", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except OSError as exc:
        return (False, None, f"ghost-hands-cli failed to execute ({type(exc).__name__}: {exc})")
    except subprocess.TimeoutExpired:
        return (False, None, f"ghost-hands-cli --version --json timed out after {timeout_sec}s")

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        return (
            False,
            None,
            f"ghost-hands-cli --version --json exited with code {proc.returncode}"
            + (f": {detail}" if detail else ""),
        )

    try:
        payload = json.loads(proc.stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        return (False, None, f"ghost-hands-cli --version --json emitted invalid JSON: {exc}")

    if not isinstance(payload, dict) or payload.get("binary") != "ghost-hands-cli":
        return (False, None, "ghost-hands-cli --version --json returned unexpected payload")

    windows_live = payload.get("windows_live")
    if isinstance(windows_live, bool):
        return (True, windows_live, None)
    return (True, None, None)


@dataclass(frozen=True)
class NativeAvailabilityReport:
    """Fail-closed availability report for native CLI and display server."""

    available: bool
    cli_available: bool
    display_available: bool
    cli_path: str | None = None
    error_code: str | None = None
    unavailable_reason: str | None = None
    cli_verified: bool = False
    windows_live: bool | None = None
    provenance: str = PROVENANCE_SYNTHETIC

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": bool(self.available),
            "cli_available": bool(self.cli_available),
            "display_available": bool(self.display_available),
            "cli_path": self.cli_path,
            "error_code": self.error_code,
            "unavailable_reason": self.unavailable_reason,
            "cli_verified": bool(self.cli_verified),
            "windows_live": self.windows_live,
            "provenance": self.provenance,
        }


def check_native_availability(
    *,
    repo_root: str | os.PathLike[str] | None = None,
    cli_resolver: Callable[[], Path | None] | None = None,
    display_probe: Callable[[], tuple[bool, str | None]] | None = None,
) -> NativeAvailabilityReport:
    """Inspect native ``ghost-hands-cli`` and display server availability fail-closed.

    On the default production path (no injected ``cli_resolver`` or
    ``display_probe``), executes ``ghost-hands-cli --version --json`` to prove
    the binary is actually runnable and (on Windows) compiled with
    ``windows_live=true``. Injected probes are marked
    ``provenance="synthetic"`` and ``cli_verified=False``.
    """
    injected = cli_resolver is not None or display_probe is not None
    provenance = PROVENANCE_SYNTHETIC if injected else PROVENANCE_NATIVE_LIVE

    cli_path = (
        cli_resolver()
        if cli_resolver is not None
        else resolve_ghost_hands_cli_binary(repo_root=repo_root)
    )
    cli_available = cli_path is not None
    display_available, display_reason = (
        display_probe() if display_probe is not None else _default_display_available()
    )

    if not cli_available and not display_available:
        return NativeAvailabilityReport(
            available=False,
            cli_available=False,
            display_available=False,
            cli_path=None,
            error_code="NATIVE_CLI_AND_DISPLAY_UNAVAILABLE",
            unavailable_reason=(
                f"ghost-hands-cli binary not found and display server unavailable "
                f"({display_reason or 'no_display'})"
            ),
            cli_verified=False,
            windows_live=None,
            provenance=provenance,
        )
    if not cli_available:
        return NativeAvailabilityReport(
            available=False,
            cli_available=False,
            display_available=True,
            cli_path=None,
            error_code="NATIVE_CLI_UNAVAILABLE",
            unavailable_reason="ghost-hands-cli binary not found on host or build target",
            cli_verified=False,
            windows_live=None,
            provenance=provenance,
        )
    if not display_available:
        return NativeAvailabilityReport(
            available=False,
            cli_available=True,
            display_available=False,
            cli_path=str(cli_path),
            error_code="DISPLAY_SERVER_UNAVAILABLE",
            unavailable_reason=display_reason or "display server unavailable",
            cli_verified=False,
            windows_live=None,
            provenance=provenance,
        )

    assert cli_path is not None
    if cli_resolver is None:
        cli_ok, windows_live, exec_err = _probe_cli_binary(cli_path)
        if not cli_ok:
            return NativeAvailabilityReport(
                available=False,
                cli_available=True,
                display_available=True,
                cli_path=str(cli_path),
                error_code="NATIVE_CLI_EXEC_FAILED",
                unavailable_reason=exec_err or "ghost-hands-cli failed verification probe",
                cli_verified=False,
                windows_live=windows_live,
                provenance=provenance,
            )
        if sys.platform == "win32" and windows_live is not True:
            return NativeAvailabilityReport(
                available=False,
                cli_available=True,
                display_available=True,
                cli_path=str(cli_path),
                error_code="NATIVE_CLI_WINDOWS_LIVE_DISABLED",
                unavailable_reason="ghost-hands-cli was not compiled with windows_live=true",
                cli_verified=False,
                windows_live=windows_live,
                provenance=provenance,
            )
        return NativeAvailabilityReport(
            available=True,
            cli_available=True,
            display_available=True,
            cli_path=str(cli_path),
            error_code=None,
            unavailable_reason=None,
            cli_verified=True,
            windows_live=windows_live,
            provenance=provenance,
        )

    return NativeAvailabilityReport(
        available=True,
        cli_available=True,
        display_available=True,
        cli_path=str(cli_path),
        error_code=None,
        unavailable_reason=None,
        cli_verified=False,
        windows_live=None,
        provenance=provenance,
    )


@dataclass(frozen=True)
class SurfaceDescriptor:
    """App-agnostic descriptor for any native GUI window or canvas surface."""

    surface_id: str
    hwnd: int | None = None
    window_title: str = ""
    window_origin_px: tuple[int, int] = (0, 0)
    viewport_size_px: tuple[int, int] = (1280, 720)
    dpi_scale: float = 1.0
    desktop_name: str = ""
    menu_snapshot: MenuTreeSnapshot | None = None
    uia_snapshot: dict[str, Any] = field(default_factory=dict)
    uia_elements: tuple[dict[str, Any], ...] = ()
    frame_png: bytes | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IsolationTelemetry:
    """Foreground focus & cursor isolation telemetry across a crucible run."""

    before_hwnd: int
    after_hwnd: int
    before_cursor: tuple[int, int]
    after_cursor: tuple[int, int]
    focus_stolen: bool
    cursor_stolen: bool
    cursor_displacement_px: int | float
    isolated: bool
    focus_guard_summary: dict[str, Any] | None = None
    all_lanes_dispatched: bool = True
    failed_lanes: tuple[str, ...] = ()
    boundary_violations: tuple[dict[str, Any], ...] = ()
    baseline_captured_pre_action: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "before_hwnd": int(self.before_hwnd),
            "after_hwnd": int(self.after_hwnd),
            "before_cursor": [int(self.before_cursor[0]), int(self.before_cursor[1])],
            "after_cursor": [int(self.after_cursor[0]), int(self.after_cursor[1])],
            "focus_stolen": bool(self.focus_stolen),
            "cursor_stolen": bool(self.cursor_stolen),
            "cursor_displacement_px": (
                0
                if self.cursor_displacement_px == 0
                else round(float(self.cursor_displacement_px), 3)
            ),
            "isolated": bool(self.isolated),
            "focus_guard_summary": self.focus_guard_summary,
            "all_lanes_dispatched": bool(self.all_lanes_dispatched),
            "failed_lanes": list(self.failed_lanes),
            "boundary_violations": [dict(v) for v in self.boundary_violations],
            "baseline_captured_pre_action": bool(self.baseline_captured_pre_action),
        }


@dataclass(frozen=True)
class CrucibleScenarioResult:
    """Structured receipt for a single universal crucible scenario."""

    scenario_id: str
    name: str
    ok: bool
    reason: str
    error_code: str | None = None
    unavailable_reason: str | None = None
    duration_ms: float = 0.0
    receipt: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "name": self.name,
            "ok": bool(self.ok),
            "reason": str(self.reason),
            "error_code": self.error_code,
            "unavailable_reason": self.unavailable_reason,
            "duration_ms": round(float(self.duration_ms), 3),
            "receipt": dict(self.receipt),
        }


@dataclass(frozen=True)
class CrucibleReport:
    """Aggregate receipt for the Universal Desktop App Live Crucible."""

    ok: bool
    verification_status: str  # "LIVE_VERIFIED" | "SYNTHETIC_VERIFIED" | "FAILED" | "UNAVAILABLE"
    reason: str
    error_code: str | None
    unavailable_reason: str | None
    native_availability: NativeAvailabilityReport
    isolation: IsolationTelemetry
    scenarios: tuple[CrucibleScenarioResult, ...]
    captures_dir: str
    duration_ms: float
    timestamp_utc: str
    execution_provenance: str = PROVENANCE_SYNTHETIC

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "verification_status": self.verification_status,
            "execution_provenance": self.execution_provenance,
            "reason": self.reason,
            "error_code": self.error_code,
            "unavailable_reason": self.unavailable_reason,
            "focus_stolen": bool(self.isolation.focus_stolen),
            "cursor_stolen": bool(self.isolation.cursor_stolen),
            "cursor_displacement_px": (
                0
                if self.isolation.cursor_displacement_px == 0
                else round(float(self.isolation.cursor_displacement_px), 3)
            ),
            "native_availability": self.native_availability.to_dict(),
            "isolation": self.isolation.to_dict(),
            "scenarios": [s.to_dict() for s in self.scenarios],
            "scenario_map": {s.scenario_id: s.to_dict() for s in self.scenarios},
            "captures_dir": self.captures_dir,
            "duration_ms": round(float(self.duration_ms), 3),
            "timestamp_utc": self.timestamp_utc,
        }


# ---------------------------------------------------------------------------
# Default Native Execution Backend (Isolated Win32 Desktop + ghost-hands-cli)
# ---------------------------------------------------------------------------

def _encode_rgb_png(width: int, height: int, rgb_bytes: bytes) -> bytes:
    """Encode packed 24-bit RGB bytes into PNG using only Python stdlib."""
    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    stride = width * 3
    raw_rows = b"".join(b"\x00" + rgb_bytes[y * stride:(y + 1) * stride] for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw_rows)) + _chunk(b"IEND", b"")


def _bgra_to_rgb(bgra: bytes, width: int, height: int) -> bytes:
    expected = width * height * 4
    buf = bgra[:expected]
    out = bytearray(width * height * 3)
    out[0::3] = buf[2::4]
    out[1::3] = buf[1::4]
    out[2::3] = buf[0::4]
    return bytes(out)


def _split_hotkey(hotkey: str | None) -> tuple[list[str], str | None]:
    if not hotkey:
        return ([], None)
    parts = [p.strip() for p in hotkey.split("+") if p.strip()]
    if not parts:
        return ([], None)
    mod_map = {"control": "ctrl", "ctrl": "ctrl", "shift": "shift", "alt": "alt", "win": "win", "meta": "win"}
    mods: list[str] = []
    key: str | None = None
    for part in parts:
        low = part.lower()
        if low in mod_map:
            mods.append(mod_map[low])
        else:
            key = part
    return (mods, key)


_NATIVE_CRUCIBLE_HOST_SCRIPT = r"""
import ctypes
from ctypes import wintypes
import json
import os
import sys

ready_path, state_path, desktop_name = sys.argv[1], sys.argv[2], sys.argv[3]

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_BORDER = 0x00800000
WS_TABSTOP = 0x00010000
ES_AUTOHSCROLL = 0x0080
SS_CENTER = 0x0001
MF_STRING = 0x0000
MF_POPUP = 0x0010
WM_CREATE = 0x0001
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_PAINT = 0x000F
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_LBUTTONDOWN = 0x0201
WM_MOUSEMOVE = 0x0200
WM_LBUTTONUP = 0x0202
EN_CHANGE = 0x0300
CMD_EXPORT = 101
CMD_SAVE = 102
CMD_UNDO = 201
EDIT_ID = 301
VK_CONTROL = 0x11
VK_SHIFT = 0x10

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]

class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]

class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]

state = {
    "status": "ready",
    "text": "",
    "slider": 0,
    "drag_count": 0,
    "menu_count": 0,
    "color_rgb": (20, 40, 80),
    "ctrl_down": False,
    "shift_down": False,
    "dragging": False,
    "hwnd": 0,
    "edit_hwnd": 0,
}

def _flush_state():
    payload = {
        "status": state["status"],
        "text": state["text"],
        "slider": state["slider"],
        "drag_count": state["drag_count"],
        "menu_count": state["menu_count"],
    }
    tmp = state_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp, state_path)

def _rgb(r, g, b):
    return (b << 16) | (g << 8) | r

def _wndproc(hwnd, msg, wparam, lparam):
    if msg == WM_PAINT:
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        rc = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rc))
        r, g, b = state["color_rgb"]
        brush = gdi32.CreateSolidBrush(_rgb(r, g, b))
        user32.FillRect(hdc, ctypes.byref(rc), brush)
        gdi32.DeleteObject(brush)
        # Draw slider bar representing current drag value
        bar_w = max(20, min(rc.right - 40, 40 + int(state["slider"])))
        bar_rc = wintypes.RECT(20, 140, 20 + bar_w, 180)
        bar_brush = gdi32.CreateSolidBrush(_rgb(240, 240, 240))
        user32.FillRect(hdc, ctypes.byref(bar_rc), bar_brush)
        gdi32.DeleteObject(bar_brush)
        user32.EndPaint(hwnd, ctypes.byref(ps))
        return 0
    if msg == WM_KEYDOWN:
        vk = int(wparam) & 0xFFFF
        if vk == VK_CONTROL:
            state["ctrl_down"] = True
        elif vk == VK_SHIFT:
            state["shift_down"] = True
        elif vk == ord("E") and state["ctrl_down"] and state["shift_down"]:
            state["status"] = "exported"
            state["menu_count"] += 1
            state["color_rgb"] = (30, 140, 60)
            _flush_state()
            user32.InvalidateRect(hwnd, None, True)
        elif vk == ord("S") and state["ctrl_down"]:
            state["status"] = "saved"
            state["menu_count"] += 1
            state["color_rgb"] = (30, 140, 60)
            _flush_state()
            user32.InvalidateRect(hwnd, None, True)
        elif vk == ord("Z") and state["ctrl_down"]:
            state["status"] = "undone"
            state["menu_count"] += 1
            state["color_rgb"] = (30, 140, 60)
            _flush_state()
            user32.InvalidateRect(hwnd, None, True)
        return 0
    if msg == WM_KEYUP:
        vk = int(wparam) & 0xFFFF
        if vk == VK_CONTROL:
            state["ctrl_down"] = False
        elif vk == VK_SHIFT:
            state["shift_down"] = False
        return 0
    if msg == WM_COMMAND:
        cmd_id = int(wparam) & 0xFFFF
        notif = (int(wparam) >> 16) & 0xFFFF
        if cmd_id == CMD_EXPORT:
            state["status"] = "exported"
            state["menu_count"] += 1
            state["color_rgb"] = (30, 140, 60)
            _flush_state()
            user32.InvalidateRect(hwnd, None, True)
            return 0
        if cmd_id == CMD_SAVE:
            state["status"] = "saved"
            state["menu_count"] += 1
            state["color_rgb"] = (30, 140, 60)
            _flush_state()
            user32.InvalidateRect(hwnd, None, True)
            return 0
        if cmd_id == CMD_UNDO:
            state["status"] = "undone"
            state["menu_count"] += 1
            state["color_rgb"] = (30, 140, 60)
            _flush_state()
            user32.InvalidateRect(hwnd, None, True)
            return 0
        if cmd_id == EDIT_ID and notif == EN_CHANGE and state["edit_hwnd"]:
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(state["edit_hwnd"], buf, 512)
            state["text"] = buf.value
            state["color_rgb"] = (180, 90, 20)
            _flush_state()
            user32.InvalidateRect(hwnd, None, True)
            return 0
    if msg == WM_LBUTTONDOWN:
        state["dragging"] = True
        return 0
    if msg == WM_MOUSEMOVE and state["dragging"]:
        x = int(ctypes.c_short(int(lparam) & 0xFFFF).value)
        state["slider"] = max(0, x)
        return 0
    if msg == WM_LBUTTONUP:
        if state["dragging"]:
            x = int(ctypes.c_short(int(lparam) & 0xFFFF).value)
            state["slider"] = max(0, x)
            state["drag_count"] += 1
            state["color_rgb"] = (120, 40, 180)
            state["dragging"] = False
            _flush_state()
            user32.InvalidateRect(hwnd, None, True)
        return 0
    if msg == WM_DESTROY:
        user32.PostQuitMessage(0)
        return 0
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

wndproc_cb = WNDPROC(_wndproc)
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT

hinst = kernel32.GetModuleHandleW(None)
cls_name = "FractalpusCrucibleSurface"
wc = WNDCLASSW()
wc.lpfnWndProc = wndproc_cb
wc.hInstance = hinst
wc.lpszClassName = cls_name
user32.RegisterClassW(ctypes.byref(wc))

menu_bar = user32.CreateMenu()
file_menu = user32.CreatePopupMenu()
user32.AppendMenuW(file_menu, MF_STRING, CMD_EXPORT, "Export...\tCtrl+Shift+E")
user32.AppendMenuW(file_menu, MF_STRING, CMD_SAVE, "Save\tCtrl+S")
user32.AppendMenuW(menu_bar, MF_POPUP, file_menu, "File")
edit_menu = user32.CreatePopupMenu()
user32.AppendMenuW(edit_menu, MF_STRING, CMD_UNDO, "Undo\tCtrl+Z")
user32.AppendMenuW(menu_bar, MF_POPUP, edit_menu, "Edit")

hwnd = user32.CreateWindowExW(
    0, cls_name, "Generic Crucible Surface",
    WS_OVERLAPPEDWINDOW | WS_VISIBLE,
    60, 60, 640, 480,
    None, menu_bar, hinst, None,
)
if not hwnd:
    sys.exit(3)

edit_hwnd = user32.CreateWindowExW(
    0, "EDIT", "",
    WS_CHILD | WS_VISIBLE | WS_BORDER | WS_TABSTOP | ES_AUTOHSCROLL,
    20, 40, 400, 32,
    hwnd, ctypes.c_void_p(EDIT_ID), hinst, None,
)
state["hwnd"] = int(hwnd)
state["edit_hwnd"] = int(edit_hwnd)
_flush_state()
user32.ShowWindow(hwnd, 1)
user32.UpdateWindow(hwnd)

tmp_ready = ready_path + ".tmp"
with open(tmp_ready, "w", encoding="utf-8") as fh:
    json.dump({
        "pid": os.getpid(),
        "hwnd": int(hwnd),
        "edit_hwnd": int(edit_hwnd),
        "desktop": desktop_name,
    }, fh)
os.replace(tmp_ready, ready_path)

msg = MSG()
while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
    user32.TranslateMessage(ctypes.byref(msg))
    user32.DispatchMessageW(ctypes.byref(msg))
"""


class NativeCrucibleBackend:
    """Real isolated-desktop native backend powered by ``ghost-hands-cli``."""

    def __init__(
        self,
        *,
        cli_path: Path,
        captures_dir: Path,
        primary_surface: SurfaceDescriptor,
        hdesk_name: str,
        edit_hwnd: int,
        state_path: Path,
        dispatcher: Callable[[str, SurfaceDescriptor, dict[str, Any]], dict[str, Any]],
        observer: Callable[[SurfaceDescriptor], SurfaceDescriptor],
        cleanup: Callable[[], None],
    ) -> None:
        self.cli_path = cli_path
        self.captures_dir = captures_dir
        self.primary_surface = primary_surface
        self.hdesk_name = hdesk_name
        self.edit_hwnd = edit_hwnd
        self.state_path = state_path
        self.dispatcher = dispatcher
        self.observer = observer
        self._cleanup = cleanup
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._cleanup()


def _win32_run_on_desktop(
    cmd_args: list[str],
    hdesk_name: str,
    cwd: Path,
    *,
    timeout_sec: float = 10.0,
) -> tuple[int, str, str]:
    """Execute a subprocess attached to an isolated Win32 desktop with captured pipes."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    STARTF_USESTDHANDLES = 0x00000100
    STARTF_USESHOWWINDOW = 0x00000001
    CREATE_NO_WINDOW = 0x08000000
    HANDLE_FLAG_INHERIT = 0x00000001
    WAIT_TIMEOUT = 0x00000102

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    sa = _SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
    sa.bInheritHandle = True
    out_r, out_w = wintypes.HANDLE(), wintypes.HANDLE()
    err_r, err_w = wintypes.HANDLE(), wintypes.HANDLE()
    if not kernel32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), ctypes.byref(sa), 0):
        raise RuntimeError(f"CreatePipe(stdout) failed (winerror={ctypes.get_last_error()})")
    if not kernel32.CreatePipe(ctypes.byref(err_r), ctypes.byref(err_w), ctypes.byref(sa), 0):
        kernel32.CloseHandle(out_r)
        kernel32.CloseHandle(out_w)
        raise RuntimeError(f"CreatePipe(stderr) failed (winerror={ctypes.get_last_error()})")
    kernel32.SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0)
    kernel32.SetHandleInformation(err_r, HANDLE_FLAG_INHERIT, 0)

    def _drain(handle: wintypes.HANDLE, sink: list[bytes]) -> None:
        buf = ctypes.create_string_buffer(4096)
        nread = wintypes.DWORD(0)
        while kernel32.ReadFile(handle, buf, 4096, ctypes.byref(nread), None) and nread.value > 0:
            sink.append(buf.raw[:nread.value])

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    t_out = threading.Thread(target=_drain, args=(out_r, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(err_r, err_chunks), daemon=True)

    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(_STARTUPINFOW)
    si.lpDesktop = hdesk_name
    si.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    si.hStdOutput = out_w
    si.hStdError = err_w
    pi = _PROCESS_INFORMATION()

    cmd_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd_args))
    try:
        created = kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            True,
            CREATE_NO_WINDOW,
            None,
            str(cwd),
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not created:
            raise RuntimeError(f"CreateProcessW failed (winerror={ctypes.get_last_error()})")
    finally:
        kernel32.CloseHandle(out_w)
        kernel32.CloseHandle(err_w)

    t_out.start()
    t_err.start()
    try:
        wait_res = kernel32.WaitForSingleObject(pi.hProcess, int(max(1.0, timeout_sec) * 1000))
        if wait_res == WAIT_TIMEOUT:
            kernel32.TerminateProcess(pi.hProcess, 1)
            kernel32.WaitForSingleObject(pi.hProcess, 3000)
            raise TimeoutError(f"Native CLI timed out after {timeout_sec}s")
        exit_code = wintypes.DWORD(1)
        kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        return (
            int(exit_code.value),
            b"".join(out_chunks).decode("utf-8", errors="replace"),
            b"".join(err_chunks).decode("utf-8", errors="replace"),
        )
    finally:
        kernel32.CloseHandle(out_r)
        kernel32.CloseHandle(err_r)
        if pi.hThread:
            kernel32.CloseHandle(pi.hThread)
        if pi.hProcess:
            kernel32.CloseHandle(pi.hProcess)


def _capture_hwnd_png_bytes(hdesk: Any, hwnd: int) -> bytes:
    """Capture a Win32 window frame via ``PrintWindow`` on the target desktop."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    PW_RENDERFULLCONTENT = 0x00000002
    DIB_RGB_COLORS = 0
    BI_RGB = 0

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

    box: dict[str, Any] = {"png": None, "error": None}

    def _worker() -> None:
        hdc_win = None
        hdc_mem = None
        hbm = None
        old_obj = None
        try:
            if not user32.SetThreadDesktop(hdesk):
                raise RuntimeError(f"SetThreadDesktop failed (winerror={ctypes.get_last_error()})")
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                raise RuntimeError(f"GetWindowRect failed for hwnd={hwnd}")
            width = max(1, int(rect.right - rect.left))
            height = max(1, int(rect.bottom - rect.top))
            hdc_win = user32.GetWindowDC(hwnd)
            if not hdc_win:
                raise RuntimeError(f"GetWindowDC failed for hwnd={hwnd}")
            hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = width
            bmi.bmiHeader.biHeight = -height
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = BI_RGB
            bits = ctypes.c_void_p()
            hbm = gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
            if not hbm:
                raise RuntimeError("CreateDIBSection failed")
            old_obj = gdi32.SelectObject(hdc_mem, hbm)
            ok = bool(user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT))
            if not ok:
                ok = bool(user32.PrintWindow(hwnd, hdc_mem, 0))
            if not ok:
                raise RuntimeError(f"PrintWindow failed for hwnd={hwnd}")
            buf = ctypes.create_string_buffer(width * height * 4)
            rows = gdi32.GetDIBits(hdc_mem, hbm, 0, height, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
            if rows != height:
                raise RuntimeError(f"GetDIBits returned {rows} rows, expected {height}")
            box["png"] = _encode_rgb_png(width, height, _bgra_to_rgb(buf.raw, width, height))
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc
        finally:
            if old_obj and hdc_mem:
                gdi32.SelectObject(hdc_mem, old_obj)
            if hbm:
                gdi32.DeleteObject(hbm)
            if hdc_mem:
                gdi32.DeleteDC(hdc_mem)
            if hdc_win:
                user32.ReleaseDC(hwnd, hdc_win)

    thread = threading.Thread(target=_worker, name="crucible-printwindow", daemon=True)
    thread.start()
    thread.join(timeout=5.0)
    if box["error"] is not None:
        raise RuntimeError(str(box["error"]))
    if box["png"] is None:
        raise TimeoutError("PrintWindow capture timed out")
    if not isinstance(box["png"], (bytes, bytearray)):
        raise TypeError(f"Expected PNG bytes from PrintWindow, got {type(box['png']).__name__}")
    return bytes(box["png"])


@contextmanager
def open_native_crucible_backend(
    *,
    cli_path: Path,
    repo_root: Path,
    captures_dir: Path,
    surfaces: Sequence[SurfaceDescriptor] = (),
    timeout_sec: float = 15.0,
) -> Iterator[NativeCrucibleBackend]:
    """Open a real isolated-desktop native crucible backend using ``ghost-hands-cli``."""
    if sys.platform != "win32":
        raise RuntimeError("NATIVE_BACKEND_UNSUPPORTED_PLATFORM: native isolated-desktop crucible requires Windows")

    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    GENERIC_ALL = 0x10000000
    STARTF_USESHOWWINDOW = 0x00000001
    CREATE_NO_WINDOW = 0x08000000
    WAIT_TIMEOUT = 0x00000102
    WM_CLOSE = 0x0010

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    hdesk_name = f"GhostHandsCrucible_{uuid.uuid4().hex[:10]}"
    hdesk = user32.CreateDesktopW(hdesk_name, None, None, 0, GENERIC_ALL, None)
    if not hdesk:
        raise RuntimeError(f"CreateDesktopW failed (winerror={ctypes.get_last_error()})")

    ready_path = captures_dir / f"_crucible_ready_{uuid.uuid4().hex[:8]}.json"
    state_path = captures_dir / f"_crucible_state_{uuid.uuid4().hex[:8]}.json"
    pi = _PROCESS_INFORMATION()
    child_started = False

    def _cleanup() -> None:
        nonlocal child_started
        try:
            if child_started and pi.hProcess:
                wait_res = kernel32.WaitForSingleObject(pi.hProcess, 1000)
                if wait_res == WAIT_TIMEOUT:
                    kernel32.TerminateProcess(pi.hProcess, 1)
                    kernel32.WaitForSingleObject(pi.hProcess, 3000)
        finally:
            if pi.hThread:
                kernel32.CloseHandle(pi.hThread)
            if pi.hProcess:
                kernel32.CloseHandle(pi.hProcess)
            if hdesk:
                user32.CloseDesktop(hdesk)
            for p in (ready_path, state_path):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

    try:
        cmd_buf = ctypes.create_unicode_buffer(
            subprocess.list2cmdline(
                [sys.executable, "-c", _NATIVE_CRUCIBLE_HOST_SCRIPT, str(ready_path), str(state_path), hdesk_name]
            )
        )
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.lpDesktop = hdesk_name
        si.dwFlags = STARTF_USESHOWWINDOW
        si.wShowWindow = 1

        if not kernel32.CreateProcessW(
            None, cmd_buf, None, None, False, CREATE_NO_WINDOW, None, str(repo_root), ctypes.byref(si), ctypes.byref(pi)
        ):
            raise RuntimeError(f"CreateProcessW failed (winerror={ctypes.get_last_error()})")
        child_started = True

        deadline = time.monotonic() + timeout_sec
        ready_data: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            if ready_path.is_file():
                try:
                    ready_data = json.loads(ready_path.read_text(encoding="utf-8"))
                    break
                except (OSError, json.JSONDecodeError):
                    pass
            time.sleep(0.05)
        if not ready_data:
            raise RuntimeError("Native crucible host window did not signal readiness")

        host_hwnd = int(ready_data["hwnd"])
        edit_hwnd = int(ready_data["edit_hwnd"])

        def _extract_menu_on_desktop(hwnd: int) -> MenuTreeSnapshot | None:
            box: dict[str, Any] = {"snap": None}

            def _w() -> None:
                try:
                    if user32.SetThreadDesktop(hdesk):
                        box["snap"] = extract_menu_tree(hwnd, window_title="Generic Crucible Surface")
                except Exception:  # noqa: S110, BLE001
                    pass

            t = threading.Thread(target=_w, daemon=True)
            t.start()
            t.join(timeout=3.0)
            return box["snap"]

        def _observe(surf: SurfaceDescriptor) -> SurfaceDescriptor:
            target_hwnd = int(surf.hwnd or host_hwnd)
            frame_png = _capture_hwnd_png_bytes(hdesk, target_hwnd)
            menu_snap = _extract_menu_on_desktop(target_hwnd) or surf.menu_snapshot
            uia_state: dict[str, Any] = {}
            if state_path.is_file():
                try:
                    uia_state = dict(json.loads(state_path.read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError):
                    pass
            meta = dict(surf.metadata)
            meta.update({
                "provenance": PROVENANCE_NATIVE_LIVE,
                "capture_method": "win32_printwindow",
                "hdesk_name": hdesk_name,
            })
            return SurfaceDescriptor(
                surface_id=surf.surface_id,
                hwnd=target_hwnd,
                window_title=surf.window_title or "Generic Crucible Surface",
                window_origin_px=surf.window_origin_px,
                viewport_size_px=surf.viewport_size_px,
                dpi_scale=surf.dpi_scale,
                desktop_name=hdesk_name,
                menu_snapshot=menu_snap,
                uia_snapshot=uia_state,
                uia_elements=surf.uia_elements,
                frame_png=frame_png,
                metadata=meta,
            )

        def _dispatch(action_kind: str, surf: SurfaceDescriptor, payload: dict[str, Any]) -> dict[str, Any]:
            target_hwnd = int(surf.hwnd or host_hwnd)
            cmd: list[str]
            if action_kind == "menu_hotkey":
                mods, key = _split_hotkey(payload.get("hotkey"))
                if not key:
                    return {
                        "dispatched": False,
                        "ok": False,
                        "action_kind": action_kind,
                        "reason": "menu_hotkey_missing_key",
                        "provenance": PROVENANCE_NATIVE_LIVE,
                        "native_cli_invoked": False,
                    }
                if mods:
                    cmd = [
                        str(cli_path), "input",
                        "--hwnd", str(target_hwnd),
                        "--mode", "window_message",
                        "--action", "key_chord",
                        "--vk", key,
                        "--modifiers", ",".join(mods),
                        "--json",
                    ]
                else:
                    cmd = [
                        str(cli_path), "input",
                        "--hwnd", str(target_hwnd),
                        "--mode", "window_message",
                        "--action", "key_press",
                        "--vk", key,
                        "--json",
                    ]
            elif action_kind == "text_entry":
                cmd = [
                    str(cli_path), "input",
                    "--hwnd", str(edit_hwnd if target_hwnd == host_hwnd else target_hwnd),
                    "--mode", "window_message",
                    "--action", "type_unicode",
                    "--text", str(payload.get("text", "")),
                    "--json",
                ]
            elif action_kind == "drag_gesture":
                sx, sy = payload["start_xy"]
                ex, ey = payload["end_xy"]
                steps = max(1, int(payload.get("steps", 8)))
                cmd = [
                    str(cli_path), "input",
                    "--hwnd", str(target_hwnd),
                    "--mode", "window_message",
                    "--action", "drag",
                    "--x", str(int(sx)),
                    "--y", str(int(sy)),
                    "--to-x", str(int(ex)),
                    "--to-y", str(int(ey)),
                    "--steps", str(steps),
                    "--json",
                ]
            elif action_kind == "background_ping":
                cmd = [
                    str(cli_path), "input",
                    "--hwnd", str(target_hwnd),
                    "--mode", "window_message",
                    "--action", "move",
                    "--x", "12",
                    "--y", "12",
                    "--json",
                ]
            else:
                return {
                    "dispatched": False,
                    "ok": False,
                    "action_kind": action_kind,
                    "reason": f"unsupported_native_action:{action_kind}",
                    "provenance": PROVENANCE_NATIVE_LIVE,
                    "native_cli_invoked": False,
                }

            rc, stdout, stderr = _win32_run_on_desktop(cmd, hdesk_name, repo_root, timeout_sec=10.0)
            parsed: dict[str, Any] = {}
            try:
                maybe = json.loads(stdout.strip()) if stdout.strip() else {}
                if isinstance(maybe, dict):
                    parsed = maybe
            except (json.JSONDecodeError, ValueError):
                parsed = {"raw_stdout": stdout.strip()[:300]}

            ok = bool(rc == 0 and parsed.get("ok") and parsed.get("dispatched"))
            time.sleep(0.15)
            return {
                "dispatched": ok,
                "ok": ok,
                "action_kind": action_kind,
                "provenance": PROVENANCE_NATIVE_LIVE,
                "native_cli_invoked": True,
                "native_cli_path": str(cli_path),
                "native_cli_returncode": rc,
                "native_cli_stderr": stderr.strip()[:200],
                "native_cli_receipt": parsed,
            }

        primary = (
            surfaces[0]
            if surfaces and surfaces[0].hwnd is not None
            else SurfaceDescriptor(
                surface_id="native-isolated-primary",
                hwnd=host_hwnd,
                window_title="Generic Crucible Surface",
                viewport_size_px=(640, 480),
                desktop_name=hdesk_name,
                metadata={"provenance": PROVENANCE_NATIVE_LIVE, "hdesk_name": hdesk_name},
            )
        )
        backend = NativeCrucibleBackend(
            cli_path=cli_path,
            captures_dir=captures_dir,
            primary_surface=primary,
            hdesk_name=hdesk_name,
            edit_hwnd=edit_hwnd,
            state_path=state_path,
            dispatcher=_dispatch,
            observer=_observe,
            cleanup=lambda: (user32.PostMessageW(host_hwnd, WM_CLOSE, 0, 0), _cleanup()),
        )
        try:
            yield backend
        finally:
            backend.close()
    except Exception:
        _cleanup()
        raise


class UniversalAppCrucible:
    """Generic, zero-overfitting live crucible for arbitrary native GUI apps.

    Operates on dynamically discovered or caller-supplied
    :class:`SurfaceDescriptor` instances without any app-specific scripts,
    hardcoded window titles, or app-name conditionals.
    """

    def __init__(
        self,
        *,
        repo_root: str | os.PathLike[str] | None = None,
        output_dir: str | os.PathLike[str] | None = None,
        menu_discovery: MenuHotkeyDiscovery | None = None,
        delta_verifier: DeltaVerifier | None = None,
        focus_probe: ForegroundFocusProbe | None = None,
        cursor_probe: Callable[[], tuple[int, int]] | None = None,
        cli_resolver: Callable[[], Path | None] | None = None,
        display_probe: Callable[[], tuple[bool, str | None]] | None = None,
        action_dispatcher: Callable[[str, SurfaceDescriptor, dict[str, Any]], dict[str, Any]] | None = None,
        surface_observer: Callable[[SurfaceDescriptor], SurfaceDescriptor] | None = None,
    ) -> None:
        self.repo_root = _resolve_repo_root(repo_root)
        self.captures_dir = resolve_crucible_capture_dir(self.repo_root, output_dir)
        self.menu_discovery = menu_discovery or MenuHotkeyDiscovery()
        self.delta_verifier = delta_verifier or DeltaVerifier()
        self.focus_probe: ForegroundFocusProbe = focus_probe or Win32ForegroundFocusProbe()
        self.cursor_probe = cursor_probe or _default_cursor_pos
        self.cli_resolver = cli_resolver
        self.display_probe = display_probe
        self.action_dispatcher = action_dispatcher
        self.surface_observer = surface_observer
        self._has_injected_dependencies = any(
            x is not None
            for x in (
                focus_probe,
                cursor_probe,
                cli_resolver,
                display_probe,
                action_dispatcher,
                surface_observer,
            )
        )

    def _observe_surface(
        self,
        surface: SurfaceDescriptor,
        *,
        observer: Callable[[SurfaceDescriptor], SurfaceDescriptor] | None = None,
    ) -> SurfaceDescriptor:
        active_observer = observer if observer is not None else self.surface_observer
        if active_observer is not None:
            return active_observer(surface)
        return surface

    def _dispatch_action(
        self,
        action_kind: str,
        surface: SurfaceDescriptor,
        payload: dict[str, Any],
        *,
        dispatcher: Callable[[str, SurfaceDescriptor, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        active_dispatcher = dispatcher if dispatcher is not None else self.action_dispatcher
        if active_dispatcher is not None:
            return dict(active_dispatcher(action_kind, surface, payload))
        return {
            "dispatched": False,
            "action_kind": action_kind,
            "reason": "no_action_dispatcher_configured",
            "provenance": PROVENANCE_SYNTHETIC,
            "native_cli_invoked": False,
        }

    # ------------------------------------------------------------------
    # Scenario 1: Menu & Hotkey Discovery + Execution
    # ------------------------------------------------------------------
    def run_menu_hotkey_scenario(
        self,
        surface: SurfaceDescriptor,
        *,
        intent: str | None = None,
        dispatcher: Callable[[str, SurfaceDescriptor, dict[str, Any]], dict[str, Any]] | None = None,
        observer: Callable[[SurfaceDescriptor], SurfaceDescriptor] | None = None,
    ) -> CrucibleScenarioResult:
        t0 = time.perf_counter()
        before = self._observe_surface(surface, observer=observer)
        menu_snap = before.menu_snapshot
        if menu_snap is None and before.hwnd is not None:
            menu_snap = extract_menu_tree(before.hwnd, window_title=before.window_title)

        if menu_snap is None or not menu_snap.items:
            return CrucibleScenarioResult(
                scenario_id="menu_hotkey_discovery",
                name="Menu & Hotkey Discovery + Execution",
                ok=False,
                reason="no_menu_items_discovered",
                error_code="MENU_DISCOVERY_EMPTY",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                receipt={"surface_id": before.surface_id, "discovered_items": 0},
            )

        # Dynamically choose a generic intent from discovered items if not supplied.
        chosen_intent = intent
        if not chosen_intent:
            enabled_with_hk = [it for it in menu_snap.items if it.enabled and it.hotkey]
            candidate_item = enabled_with_hk[0] if enabled_with_hk else menu_snap.items[0]
            chosen_intent = candidate_item.name

        match: MenuDiscoveryMatch | None = self.menu_discovery.resolve(
            chosen_intent,
            menu_snap,
            allow_command_palette=False,
        )
        if match is None:
            return CrucibleScenarioResult(
                scenario_id="menu_hotkey_discovery",
                name="Menu & Hotkey Discovery + Execution",
                ok=False,
                reason=f"menu_intent_unresolved:{chosen_intent}",
                error_code="MENU_INTENT_UNRESOLVED",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                receipt={
                    "surface_id": before.surface_id,
                    "intent": chosen_intent,
                    "discovered_items": len(menu_snap.items),
                },
            )

        dispatch_payload = {
            "intent": chosen_intent,
            "action_kind": match.action_kind,
            "match_kind": match.match_kind,
            "path": list(match.item.path),
            "name": match.item.name,
            "hotkey": match.item.hotkey,
            "keys": list(match.keys),
            "score": float(match.score),
        }
        exec_receipt = self._dispatch_action("menu_hotkey", before, dispatch_payload, dispatcher=dispatcher)
        after = self._observe_surface(before, observer=observer)

        delta: DeltaVerificationResult | None = None
        if (
            before.frame_png is not None and after.frame_png is not None
        ) or (before.uia_snapshot or after.uia_snapshot):
            delta = self.delta_verifier.verify(
                before_png=before.frame_png,
                after_png=after.frame_png,
                before_uia=before.uia_snapshot or None,
                after_uia=after.uia_snapshot or None,
            )

        dispatched = bool(exec_receipt.get("dispatched", exec_receipt.get("ok", False)))
        delta_ok = delta.verified if delta is not None else dispatched
        ok = bool(dispatched and delta_ok)
        obs_prov = (
            PROVENANCE_NATIVE_LIVE
            if (
                before.metadata.get("provenance") == PROVENANCE_NATIVE_LIVE
                and after.metadata.get("provenance") == PROVENANCE_NATIVE_LIVE
            )
            else PROVENANCE_SYNTHETIC
        )

        return CrucibleScenarioResult(
            scenario_id="menu_hotkey_discovery",
            name="Menu & Hotkey Discovery + Execution",
            ok=ok,
            reason="menu_hotkey_verified" if ok else "menu_hotkey_execution_unverified",
            error_code=None if ok else "MENU_EXECUTION_UNVERIFIED",
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            receipt={
                "surface_id": before.surface_id,
                "discovered_items": len(menu_snap.items),
                "extracted_via": menu_snap.extracted_via,
                "resolved_action": dispatch_payload,
                "execution": exec_receipt,
                "observation_provenance": obs_prov,
                "delta": delta.to_dict() if delta is not None else None,
            },
        )

    # ------------------------------------------------------------------
    # Scenario 2: Text Entry & State-Change Delta Verification
    # ------------------------------------------------------------------
    def run_text_entry_scenario(
        self,
        surface: SurfaceDescriptor,
        *,
        text: str = "crucible-delta-probe",
        dispatcher: Callable[[str, SurfaceDescriptor, dict[str, Any]], dict[str, Any]] | None = None,
        observer: Callable[[SurfaceDescriptor], SurfaceDescriptor] | None = None,
    ) -> CrucibleScenarioResult:
        t0 = time.perf_counter()
        before = self._observe_surface(surface, observer=observer)
        exec_receipt = self._dispatch_action(
            "text_entry",
            before,
            {"text": text, "surface_id": before.surface_id},
            dispatcher=dispatcher,
        )
        after = self._observe_surface(before, observer=observer)

        delta = self.delta_verifier.verify(
            before_png=before.frame_png,
            after_png=after.frame_png,
            before_uia=before.uia_snapshot if (before.uia_snapshot or after.uia_snapshot) else None,
            after_uia=after.uia_snapshot if (before.uia_snapshot or after.uia_snapshot) else None,
        )
        dispatched = bool(exec_receipt.get("dispatched", exec_receipt.get("ok", False)))
        ok = bool(dispatched and delta.verified)
        obs_prov = (
            PROVENANCE_NATIVE_LIVE
            if (
                before.metadata.get("provenance") == PROVENANCE_NATIVE_LIVE
                and after.metadata.get("provenance") == PROVENANCE_NATIVE_LIVE
            )
            else PROVENANCE_SYNTHETIC
        )

        return CrucibleScenarioResult(
            scenario_id="text_entry_delta",
            name="Text Entry & State-Change Delta Verification",
            ok=ok,
            reason=f"text_entry_verified:{delta.method}" if ok else f"text_entry_delta_failed:{delta.reason}",
            error_code=None if ok else "TEXT_ENTRY_DELTA_FAILED",
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            receipt={
                "surface_id": before.surface_id,
                "text_length": len(text),
                "execution": exec_receipt,
                "observation_provenance": obs_prov,
                "delta": delta.to_dict(),
            },
        )

    # ------------------------------------------------------------------
    # Scenario 3: Drag-and-Drop / Slider / Canvas Gesture Verification
    # ------------------------------------------------------------------
    def run_drag_gesture_scenario(
        self,
        surface: SurfaceDescriptor,
        *,
        start_xy: tuple[int, int] | None = None,
        end_xy: tuple[int, int] | None = None,
        steps: int = 8,
        dispatcher: Callable[[str, SurfaceDescriptor, dict[str, Any]], dict[str, Any]] | None = None,
        observer: Callable[[SurfaceDescriptor], SurfaceDescriptor] | None = None,
    ) -> CrucibleScenarioResult:
        t0 = time.perf_counter()
        before = self._observe_surface(surface, observer=observer)
        vw, vh = before.viewport_size_px
        sx, sy = start_xy if start_xy is not None else (max(1, vw // 4), max(1, vh // 2))
        ex, ey = end_xy if end_xy is not None else (max(2, (vw * 3) // 4), max(1, vh // 2))
        step_count = max(2, int(steps))
        waypoints = [
            (
                round(sx + (ex - sx) * (i / step_count)),
                round(sy + (ey - sy) * (i / step_count)),
            )
            for i in range(step_count + 1)
        ]
        distance_px = round(math.hypot(ex - sx, ey - sy), 3)

        exec_receipt = self._dispatch_action(
            "drag_gesture",
            before,
            {
                "start_xy": [sx, sy],
                "end_xy": [ex, ey],
                "steps": step_count,
                "waypoints": [[x, y] for x, y in waypoints],
                "distance_px": distance_px,
            },
            dispatcher=dispatcher,
        )
        after = self._observe_surface(before, observer=observer)

        delta = self.delta_verifier.verify(
            before_png=before.frame_png,
            after_png=after.frame_png,
            before_uia=before.uia_snapshot if (before.uia_snapshot or after.uia_snapshot) else None,
            after_uia=after.uia_snapshot if (before.uia_snapshot or after.uia_snapshot) else None,
        )
        dispatched = bool(exec_receipt.get("dispatched", exec_receipt.get("ok", False)))
        ok = bool(dispatched and delta.verified and distance_px > 0)
        obs_prov = (
            PROVENANCE_NATIVE_LIVE
            if (
                before.metadata.get("provenance") == PROVENANCE_NATIVE_LIVE
                and after.metadata.get("provenance") == PROVENANCE_NATIVE_LIVE
            )
            else PROVENANCE_SYNTHETIC
        )

        return CrucibleScenarioResult(
            scenario_id="drag_gesture_delta",
            name="Drag-and-Drop / Slider / Canvas Gesture Verification",
            ok=ok,
            reason=f"drag_gesture_verified:{delta.method}" if ok else f"drag_gesture_failed:{delta.reason}",
            error_code=None if ok else "DRAG_GESTURE_DELTA_FAILED",
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            receipt={
                "surface_id": before.surface_id,
                "start_xy": [sx, sy],
                "end_xy": [ex, ey],
                "steps": step_count,
                "distance_px": distance_px,
                "execution": exec_receipt,
                "observation_provenance": obs_prov,
                "delta": delta.to_dict(),
            },
        )

    # ------------------------------------------------------------------
    # Scenario 4: Multi-Window Background Isolation
    # ------------------------------------------------------------------
    def run_multi_window_isolation_scenario(
        self,
        surfaces: Sequence[SurfaceDescriptor],
        *,
        guard: ForegroundFocusGuard | None = None,
        baseline: ForegroundSnapshot | None = None,
        before_cursor: tuple[int, int] | None = None,
        boundary_violations: Sequence[dict[str, Any]] = (),
        max_cursor_displacement_px: float = 0,
        baseline_captured_pre_action: bool = True,
        dispatcher: Callable[[str, SurfaceDescriptor, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> tuple[CrucibleScenarioResult, IsolationTelemetry]:
        t0 = time.perf_counter()
        active_guard = guard or ForegroundFocusGuard(
            probe=self.focus_probe,
            fail_closed=False,
            auto_restore=False,
        )
        active_baseline: ForegroundSnapshot = (
            baseline if baseline is not None else active_guard.capture_baseline()
        )
        start_cursor = before_cursor if before_cursor is not None else self.cursor_probe()

        lane_receipts: list[dict[str, Any]] = []
        failed_lanes: list[str] = []
        for idx, surf in enumerate(surfaces):
            lane_id = f"surface-{idx}-{surf.surface_id}"
            with active_guard.guard_lane(lane_id, surface_kind="native_gui"):
                exec_res = self._dispatch_action(
                    "background_ping",
                    surf,
                    {"surface_id": surf.surface_id, "lane_id": lane_id},
                    dispatcher=dispatcher,
                )
                ping_ok = bool(exec_res.get("dispatched", exec_res.get("ok", False)))
                if not ping_ok:
                    failed_lanes.append(lane_id)
                lane_receipts.append({"lane_id": lane_id, "dispatched": ping_ok, "execution": exec_res})

        after_snap = self.focus_probe.snapshot()
        after_cursor = self.cursor_probe()
        guard_summary = active_guard.summary()

        dx = int(after_cursor[0]) - int(start_cursor[0])
        dy = int(after_cursor[1]) - int(start_cursor[1])
        end_displacement: int | float = 0 if (dx == 0 and dy == 0) else math.hypot(dx, dy)
        displacement: int | float = max(end_displacement, max_cursor_displacement_px)

        violations = tuple(dict(v) for v in boundary_violations)
        boundary_focus_stolen = any(bool(v.get("focus_stolen")) for v in violations)
        boundary_cursor_stolen = any(bool(v.get("cursor_stolen")) for v in violations)

        focus_stolen = bool(
            (active_baseline.hwnd != after_snap.hwnd)
            or (
                active_baseline.desktop_name
                and after_snap.desktop_name
                and active_baseline.desktop_name != after_snap.desktop_name
            )
            or (not guard_summary.get("intact", True))
            or boundary_focus_stolen
        )
        cursor_stolen = bool(start_cursor != after_cursor or displacement != 0 or boundary_cursor_stolen)
        isolated = (not focus_stolen) and (not cursor_stolen) and (displacement == 0)
        all_lanes_dispatched = bool(len(surfaces) > 0 and not failed_lanes)

        telemetry = IsolationTelemetry(
            before_hwnd=active_baseline.hwnd,
            after_hwnd=after_snap.hwnd,
            before_cursor=start_cursor,
            after_cursor=after_cursor,
            focus_stolen=focus_stolen,
            cursor_stolen=cursor_stolen,
            cursor_displacement_px=displacement,
            isolated=isolated,
            focus_guard_summary=guard_summary,
            all_lanes_dispatched=all_lanes_dispatched,
            failed_lanes=tuple(failed_lanes),
            boundary_violations=violations,
            baseline_captured_pre_action=bool(baseline_captured_pre_action),
        )

        scenario_ok = isolated and all_lanes_dispatched
        if not isolated:
            reason = "isolation_violation_detected"
            error_code: str | None = "ISOLATION_VIOLATION"
        elif not surfaces:
            reason = "no_surfaces_checked"
            error_code = "ISOLATION_NO_SURFACES"
        elif failed_lanes:
            reason = f"background_ping_dispatch_failed:{','.join(failed_lanes)}"
            error_code = "ISOLATION_PING_DISPATCH_FAILED"
        else:
            reason = "zero_focus_and_cursor_theft"
            error_code = None

        scenario = CrucibleScenarioResult(
            scenario_id="multi_window_isolation",
            name="Multi-Window Background Isolation",
            ok=scenario_ok,
            reason=reason,
            error_code=error_code,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            receipt={
                "surfaces_checked": len(surfaces),
                "lanes": lane_receipts,
                **telemetry.to_dict(),
            },
        )
        return scenario, telemetry

    # ------------------------------------------------------------------
    # Scenario 5: Fail-Closed Native Unavailability
    # ------------------------------------------------------------------
    def run_fail_closed_unavailability_scenario(
        self,
        *,
        availability: NativeAvailabilityReport | None = None,
    ) -> CrucibleScenarioResult:
        """Verify fail-closed reporting when native CLI or display server is unavailable."""
        t0 = time.perf_counter()
        report = availability or check_native_availability(
            repo_root=self.repo_root,
            cli_resolver=self.cli_resolver,
            display_probe=self.display_probe,
        )
        if not report.available:
            return CrucibleScenarioResult(
                scenario_id="fail_closed_unavailability",
                name="Fail-Closed Native Unavailability",
                ok=False,
                reason=report.unavailable_reason or "native_backend_unavailable",
                error_code=report.error_code or "NATIVE_UNAVAILABLE",
                unavailable_reason=report.unavailable_reason or "native_backend_unavailable",
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                receipt=report.to_dict(),
            )
        return CrucibleScenarioResult(
            scenario_id="fail_closed_unavailability",
            name="Fail-Closed Native Unavailability",
            ok=True,
            reason="native_cli_and_display_available",
            error_code=None,
            unavailable_reason=None,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            receipt=report.to_dict(),
        )

    def _unavailable_report(
        self,
        *,
        t0: float,
        timestamp_utc: str,
        availability: NativeAvailabilityReport,
        avail_scenario: CrucibleScenarioResult,
        reason: str,
        error_code: str,
    ) -> CrucibleReport:
        baseline = self.focus_probe.snapshot()
        cursor = self.cursor_probe()
        telemetry = IsolationTelemetry(
            before_hwnd=baseline.hwnd,
            after_hwnd=baseline.hwnd,
            before_cursor=cursor,
            after_cursor=cursor,
            focus_stolen=False,
            cursor_stolen=False,
            cursor_displacement_px=0,
            isolated=True,
            baseline_captured_pre_action=True,
        )
        return CrucibleReport(
            ok=False,
            verification_status="UNAVAILABLE",
            reason=reason,
            error_code=error_code,
            unavailable_reason=reason,
            native_availability=availability,
            isolation=telemetry,
            scenarios=(avail_scenario,),
            captures_dir=_repo_rel(self.captures_dir, self.repo_root),
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            timestamp_utc=timestamp_utc,
            execution_provenance=PROVENANCE_SYNTHETIC if self._has_injected_dependencies else PROVENANCE_NATIVE_LIVE,
        )

    def _execute_scenarios_with_isolation(
        self,
        *,
        active_surfaces: Sequence[SurfaceDescriptor],
        avail_scenario: CrucibleScenarioResult,
        availability: NativeAvailabilityReport,
        menu_intent: str | None,
        text_payload: str,
        used_native_backend: bool,
        dispatcher: Callable[[str, SurfaceDescriptor, dict[str, Any]], dict[str, Any]] | None,
        observer: Callable[[SurfaceDescriptor], SurfaceDescriptor] | None,
        t0: float,
        timestamp_utc: str,
    ) -> CrucibleReport:
        primary = active_surfaces[0]

        # Capture foreground focus & cursor baseline strictly BEFORE the first action executes.
        guard = ForegroundFocusGuard(
            probe=self.focus_probe,
            fail_closed=False,
            auto_restore=False,
        )
        pre_baseline: ForegroundSnapshot = guard.capture_baseline()
        pre_cursor = self.cursor_probe()
        boundary_violations: list[dict[str, Any]] = []
        max_displacement: int | float = 0

        def _check_boundary(stage: str) -> None:
            nonlocal max_displacement
            cur_snap = self.focus_probe.snapshot()
            cur_cursor = self.cursor_probe()
            dx = int(cur_cursor[0]) - int(pre_cursor[0])
            dy = int(cur_cursor[1]) - int(pre_cursor[1])
            disp: int | float = 0 if (dx == 0 and dy == 0) else math.hypot(dx, dy)
            max_displacement = max(max_displacement, disp)
            f_stolen = (
                pre_baseline.hwnd != cur_snap.hwnd
                or bool(
                    pre_baseline.desktop_name
                    and cur_snap.desktop_name
                    and pre_baseline.desktop_name != cur_snap.desktop_name
                )
            )
            c_stolen = bool(pre_cursor != cur_cursor or disp != 0)
            if f_stolen or c_stolen:
                boundary_violations.append({
                    "stage": stage,
                    "focus_stolen": f_stolen,
                    "cursor_stolen": c_stolen,
                    "expected_hwnd": pre_baseline.hwnd,
                    "observed_hwnd": cur_snap.hwnd,
                    "expected_cursor": list(pre_cursor),
                    "observed_cursor": list(cur_cursor),
                    "cursor_displacement_px": 0 if disp == 0 else round(float(disp), 3),
                })

        with guard.guard_lane("s1-menu-hotkey", surface_kind="native_gui"):
            s1 = self.run_menu_hotkey_scenario(primary, intent=menu_intent, dispatcher=dispatcher, observer=observer)
        _check_boundary("menu_hotkey_discovery")

        with guard.guard_lane("s2-text-entry", surface_kind="native_gui"):
            s2 = self.run_text_entry_scenario(primary, text=text_payload, dispatcher=dispatcher, observer=observer)
        _check_boundary("text_entry_delta")

        with guard.guard_lane("s3-drag-gesture", surface_kind="native_gui"):
            s3 = self.run_drag_gesture_scenario(primary, dispatcher=dispatcher, observer=observer)
        _check_boundary("drag_gesture_delta")

        s4, isolation = self.run_multi_window_isolation_scenario(
            active_surfaces,
            guard=guard,
            baseline=pre_baseline,
            before_cursor=pre_cursor,
            boundary_violations=boundary_violations,
            max_cursor_displacement_px=max_displacement,
            baseline_captured_pre_action=True,
            dispatcher=dispatcher,
        )
        scenarios = (s1, s2, s3, s4, avail_scenario)

        # Require genuine native CLI action & native observation provenance for LIVE_VERIFIED.
        action_execs = [s.receipt.get("execution", {}) for s in (s1, s2, s3)]
        lane_execs = [lane.get("execution", {}) for lane in s4.receipt.get("lanes", [])]
        all_execs = action_execs + lane_execs
        native_live_proven = (
            (not self._has_injected_dependencies)
            and used_native_backend
            and availability.available
            and availability.cli_verified
            and availability.provenance == PROVENANCE_NATIVE_LIVE
            and bool(all_execs)
            and all(
                ex.get("provenance") == PROVENANCE_NATIVE_LIVE
                and bool(ex.get("native_cli_invoked"))
                and bool(ex.get("dispatched", ex.get("ok", False)))
                for ex in all_execs
            )
            and all(
                s.receipt.get("observation_provenance") == PROVENANCE_NATIVE_LIVE
                for s in (s1, s2, s3)
            )
        )
        execution_provenance = PROVENANCE_NATIVE_LIVE if native_live_proven else PROVENANCE_SYNTHETIC

        all_ok = all(s.ok for s in scenarios) and isolation.isolated and isolation.all_lanes_dispatched
        if all_ok:
            verification_status = "LIVE_VERIFIED" if native_live_proven else "SYNTHETIC_VERIFIED"
            reason = (
                "all_crucible_scenarios_verified"
                if native_live_proven
                else "all_crucible_scenarios_synthetic_verified"
            )
            error_code: str | None = None
            unavailable_reason: str | None = None
        else:
            verification_status = "FAILED"
            failed = [s for s in scenarios if not s.ok]
            reason = "; ".join(f"{s.scenario_id}:{s.reason}" for s in failed) or "isolation_failed"
            error_code = failed[0].error_code if failed else "CRUCIBLE_FAILED"
            unavailable_reason = next(
                (s.unavailable_reason for s in failed if s.unavailable_reason),
                None,
            )

        return CrucibleReport(
            ok=all_ok,
            verification_status=verification_status,
            reason=reason,
            error_code=error_code,
            unavailable_reason=unavailable_reason,
            native_availability=availability,
            isolation=isolation,
            scenarios=scenarios,
            captures_dir=_repo_rel(self.captures_dir, self.repo_root),
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            timestamp_utc=timestamp_utc,
            execution_provenance=execution_provenance,
        )

    # ------------------------------------------------------------------
    # Full Crucible Run
    # ------------------------------------------------------------------
    def run(
        self,
        *,
        surfaces: Sequence[SurfaceDescriptor] = (),
        require_native: bool = True,
        menu_intent: str | None = None,
        text_payload: str = "crucible-delta-probe",
    ) -> CrucibleReport:
        """Execute all 5 universal crucible scenarios and emit a structured report."""
        t0 = time.perf_counter()
        timestamp_utc = _utc_now_iso()
        availability = check_native_availability(
            repo_root=self.repo_root,
            cli_resolver=self.cli_resolver,
            display_probe=self.display_probe,
        )

        # Scenario 5 check first: fail closed immediately when native backend is required & missing.
        avail_scenario = self.run_fail_closed_unavailability_scenario(availability=availability)
        if require_native and not availability.available:
            return self._unavailable_report(
                t0=t0,
                timestamp_utc=timestamp_utc,
                availability=availability,
                avail_scenario=avail_scenario,
                reason=availability.unavailable_reason or "native_backend_unavailable",
                error_code=availability.error_code or "NATIVE_UNAVAILABLE",
            )

        need_default_native = (
            self.action_dispatcher is None or self.surface_observer is None
        )
        if need_default_native and require_native:
            if not availability.cli_verified or not availability.cli_path:
                return self._unavailable_report(
                    t0=t0,
                    timestamp_utc=timestamp_utc,
                    availability=availability,
                    avail_scenario=avail_scenario,
                    reason=(
                        availability.unavailable_reason
                        or "native_cli_not_verified_for_default_execution"
                    ),
                    error_code=availability.error_code or "NATIVE_CLI_UNVERIFIED",
                )
            try:
                with open_native_crucible_backend(
                    cli_path=Path(availability.cli_path),
                    repo_root=self.repo_root,
                    captures_dir=self.captures_dir,
                    surfaces=surfaces,
                ) as backend:
                    active_surfaces = list(surfaces) if (surfaces and surfaces[0].hwnd is not None) else [backend.primary_surface]
                    return self._execute_scenarios_with_isolation(
                        active_surfaces=active_surfaces,
                        avail_scenario=avail_scenario,
                        availability=availability,
                        menu_intent=menu_intent,
                        text_payload=text_payload,
                        used_native_backend=True,
                        dispatcher=self.action_dispatcher or backend.dispatcher,
                        observer=self.surface_observer or backend.observer,
                        t0=t0,
                        timestamp_utc=timestamp_utc,
                    )
            except Exception as exc:  # noqa: BLE001 — fail closed when native backend unavailable
                msg = str(exc)
                err_code = (
                    "NATIVE_BACKEND_UNSUPPORTED_PLATFORM"
                    if "NATIVE_BACKEND_UNSUPPORTED_PLATFORM" in msg
                    else "NATIVE_BACKEND_UNAVAILABLE"
                )
                return self._unavailable_report(
                    t0=t0,
                    timestamp_utc=timestamp_utc,
                    availability=availability,
                    avail_scenario=avail_scenario,
                    reason=msg,
                    error_code=err_code,
                )

        active_surfaces = list(surfaces) or [SurfaceDescriptor(surface_id="primary")]
        return self._execute_scenarios_with_isolation(
            active_surfaces=active_surfaces,
            avail_scenario=avail_scenario,
            availability=availability,
            menu_intent=menu_intent,
            text_payload=text_payload,
            used_native_backend=False,
            dispatcher=self.action_dispatcher,
            observer=self.surface_observer,
            t0=t0,
            timestamp_utc=timestamp_utc,
        )


def run_universal_app_crucible(
    *,
    repo_root: str | os.PathLike[str] | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    surfaces: Sequence[SurfaceDescriptor] = (),
    require_native: bool = True,
    menu_intent: str | None = None,
    text_payload: str = "crucible-delta-probe",
    cli_resolver: Callable[[], Path | None] | None = None,
    display_probe: Callable[[], tuple[bool, str | None]] | None = None,
    focus_probe: ForegroundFocusProbe | None = None,
    cursor_probe: Callable[[], tuple[int, int]] | None = None,
    action_dispatcher: Callable[[str, SurfaceDescriptor, dict[str, Any]], dict[str, Any]] | None = None,
    surface_observer: Callable[[SurfaceDescriptor], SurfaceDescriptor] | None = None,
) -> dict[str, Any]:
    """Run the Universal Desktop App Live Crucible and return a JSON-ready receipt."""
    crucible = UniversalAppCrucible(
        repo_root=repo_root,
        output_dir=output_dir,
        cli_resolver=cli_resolver,
        display_probe=display_probe,
        focus_probe=focus_probe,
        cursor_probe=cursor_probe,
        action_dispatcher=action_dispatcher,
        surface_observer=surface_observer,
    )
    report = crucible.run(
        surfaces=surfaces,
        require_native=require_native,
        menu_intent=menu_intent,
        text_payload=text_payload,
    )
    return report.to_dict()


# ---------------------------------------------------------------------------
# Heavy-App Protocol-Loopback Crucible & Honesty Ladder (`GH-INT-002`, `GATE-01`)
# ---------------------------------------------------------------------------

EXECUTION_MODE_LIVE_OS_APP = "live_os_app"
EXECUTION_MODE_PROTOCOL_LOOPBACK = "protocol_loopback"
EXECUTION_MODE_SYNTHETIC_HOST = "synthetic_host"
VALID_EXECUTION_MODES: frozenset[str] = frozenset(
    {
        EXECUTION_MODE_LIVE_OS_APP,
        EXECUTION_MODE_PROTOCOL_LOOPBACK,
        EXECUTION_MODE_SYNTHETIC_HOST,
    }
)


def enforce_honesty_ladder(
    execution_mode: str,
    *,
    live_verified: bool,
    os_app_state_delta: bool = False,
) -> None:
    """Fail closed when execution mode or live verification claims violate the Honesty Ladder."""
    if execution_mode not in VALID_EXECUTION_MODES:
        raise ValueError(
            f"Invalid execution_mode {execution_mode!r}; expected one of {sorted(VALID_EXECUTION_MODES)}"
        )
    if live_verified and (
        execution_mode != EXECUTION_MODE_LIVE_OS_APP or not os_app_state_delta
    ):
        raise ValueError(
            f"Honesty ladder violation: live_verified=True requires "
            f"execution_mode={EXECUTION_MODE_LIVE_OS_APP!r} and os_app_state_delta=True "
            f"(got execution_mode={execution_mode!r}, os_app_state_delta={os_app_state_delta!r})"
        )


@dataclass(frozen=True)
class HeavyAppCrucibleResult:
    """Structured receipt for a single heavy-app driver crucible check."""

    driver: str
    ok: bool
    execution_mode: str
    live_verified: bool
    os_app_state_delta: bool
    capability: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "driver": self.driver,
            "ok": bool(self.ok),
            "execution_mode": self.execution_mode,
            "live_verified": bool(self.live_verified),
            "os_app_state_delta": bool(self.os_app_state_delta),
            "capability": dict(self.capability),
            "details": dict(self.details),
            "error": self.error,
            "duration_ms": round(float(self.duration_ms), 3),
        }


def run_heavy_app_crucible(
    *,
    drivers: Sequence[str] | None = None,
    repo_root: str | os.PathLike[str] | None = None,
    claim_live_verified: bool = False,
) -> dict[str, Any]:
    """Run protocol-loopback crucible checks for heavy-app drivers.

    Never claims ``live_verified=True`` without an observed ``live_os_app``
    state delta. Passing ``claim_live_verified=True`` when no live OS app
    delta exists raises :class:`ValueError` (fail-closed).
    """
    t0 = time.perf_counter()
    timestamp_utc = _utc_now_iso()
    _ = repo_root  # reserved for future live-app capture path resolution

    from fractalpus.ghost_hands import heavy_app_drivers as _had

    raw_rows = _had.run_heavy_app_crucible_checks(drivers=drivers)
    results = [HeavyAppCrucibleResult(**row) for row in raw_rows]

    execution_mode = EXECUTION_MODE_PROTOCOL_LOOPBACK
    os_app_state_delta = False
    live_verified = False
    if claim_live_verified:
        enforce_honesty_ladder(
            execution_mode,
            live_verified=True,
            os_app_state_delta=os_app_state_delta,
        )
    else:
        enforce_honesty_ladder(
            execution_mode,
            live_verified=live_verified,
            os_app_state_delta=os_app_state_delta,
        )

    passed = sum(1 for r in results if r.ok)
    total = len(results)
    ok = passed == total and total > 0
    registered_packs = discover_registered_heavy_app_packs()

    return {
        "ok": ok,
        "execution_mode": execution_mode,
        "live_verified": live_verified,
        "os_app_state_delta": os_app_state_delta,
        "registered_packs": registered_packs,
        "results": [r.to_dict() for r in results],
        "summary": {
            "total": total,
            "passed": passed,
            "failed": total - passed,
        },
        "timestamp_utc": timestamp_utc,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }
