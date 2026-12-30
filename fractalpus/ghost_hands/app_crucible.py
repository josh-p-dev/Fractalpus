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
import math
import os
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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
    "CrucibleReport",
    "CrucibleScenarioResult",
    "IsolationTelemetry",
    "NativeAvailabilityReport",
    "SurfaceDescriptor",
    "UniversalAppCrucible",
    "check_native_availability",
    "resolve_crucible_capture_dir",
    "resolve_ghost_hands_cli_binary",
    "run_universal_app_crucible",
]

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


@dataclass(frozen=True)
class NativeAvailabilityReport:
    """Fail-closed availability report for native CLI and display server."""

    available: bool
    cli_available: bool
    display_available: bool
    cli_path: str | None = None
    error_code: str | None = None
    unavailable_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": bool(self.available),
            "cli_available": bool(self.cli_available),
            "display_available": bool(self.display_available),
            "cli_path": self.cli_path,
            "error_code": self.error_code,
            "unavailable_reason": self.unavailable_reason,
        }


def check_native_availability(
    *,
    repo_root: str | os.PathLike[str] | None = None,
    cli_resolver: Callable[[], Path | None] | None = None,
    display_probe: Callable[[], tuple[bool, str | None]] | None = None,
) -> NativeAvailabilityReport:
    """Inspect native ``ghost-hands-cli`` and display server availability fail-closed."""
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
        )
    if not cli_available:
        return NativeAvailabilityReport(
            available=False,
            cli_available=False,
            display_available=True,
            cli_path=None,
            error_code="NATIVE_CLI_UNAVAILABLE",
            unavailable_reason="ghost-hands-cli binary not found on host or build target",
        )
    if not display_available:
        return NativeAvailabilityReport(
            available=False,
            cli_available=True,
            display_available=False,
            cli_path=str(cli_path),
            error_code="DISPLAY_SERVER_UNAVAILABLE",
            unavailable_reason=display_reason or "display server unavailable",
        )
    return NativeAvailabilityReport(
        available=True,
        cli_available=True,
        display_available=True,
        cli_path=str(cli_path),
        error_code=None,
        unavailable_reason=None,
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
    verification_status: str  # "LIVE_VERIFIED" | "FAILED" | "UNAVAILABLE"
    reason: str
    error_code: str | None
    unavailable_reason: str | None
    native_availability: NativeAvailabilityReport
    isolation: IsolationTelemetry
    scenarios: tuple[CrucibleScenarioResult, ...]
    captures_dir: str
    duration_ms: float
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "verification_status": self.verification_status,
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

    def _observe_surface(self, surface: SurfaceDescriptor) -> SurfaceDescriptor:
        if self.surface_observer is not None:
            return self.surface_observer(surface)
        return surface

    def _dispatch_action(
        self,
        action_kind: str,
        surface: SurfaceDescriptor,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if self.action_dispatcher is not None:
            return dict(self.action_dispatcher(action_kind, surface, payload))
        return {
            "dispatched": False,
            "action_kind": action_kind,
            "reason": "no_action_dispatcher_configured",
        }

    # ------------------------------------------------------------------
    # Scenario 1: Menu & Hotkey Discovery + Execution
    # ------------------------------------------------------------------
    def run_menu_hotkey_scenario(
        self,
        surface: SurfaceDescriptor,
        *,
        intent: str | None = None,
    ) -> CrucibleScenarioResult:
        t0 = time.perf_counter()
        before = self._observe_surface(surface)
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
        exec_receipt = self._dispatch_action("menu_hotkey", before, dispatch_payload)
        after = self._observe_surface(before)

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
    ) -> CrucibleScenarioResult:
        t0 = time.perf_counter()
        before = self._observe_surface(surface)
        exec_receipt = self._dispatch_action(
            "text_entry",
            before,
            {"text": text, "surface_id": before.surface_id},
        )
        after = self._observe_surface(before)

        delta = self.delta_verifier.verify(
            before_png=before.frame_png,
            after_png=after.frame_png,
            before_uia=before.uia_snapshot if (before.uia_snapshot or after.uia_snapshot) else None,
            after_uia=after.uia_snapshot if (before.uia_snapshot or after.uia_snapshot) else None,
        )
        dispatched = bool(exec_receipt.get("dispatched", exec_receipt.get("ok", False)))
        ok = bool(dispatched and delta.verified)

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
    ) -> CrucibleScenarioResult:
        t0 = time.perf_counter()
        before = self._observe_surface(surface)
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
        )
        after = self._observe_surface(before)

        delta = self.delta_verifier.verify(
            before_png=before.frame_png,
            after_png=after.frame_png,
            before_uia=before.uia_snapshot if (before.uia_snapshot or after.uia_snapshot) else None,
            after_uia=after.uia_snapshot if (before.uia_snapshot or after.uia_snapshot) else None,
        )
        dispatched = bool(exec_receipt.get("dispatched", exec_receipt.get("ok", False)))
        ok = bool(dispatched and delta.verified and distance_px > 0)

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
                "delta": delta.to_dict(),
            },
        )

    # ------------------------------------------------------------------
    # Scenario 4: Multi-Window Background Isolation
    # ------------------------------------------------------------------
    def run_multi_window_isolation_scenario(
        self,
        surfaces: Sequence[SurfaceDescriptor],
    ) -> tuple[CrucibleScenarioResult, IsolationTelemetry]:
        t0 = time.perf_counter()
        guard = ForegroundFocusGuard(
            probe=self.focus_probe,
            fail_closed=False,
            auto_restore=False,
        )
        baseline: ForegroundSnapshot = guard.capture_baseline()
        before_cursor = self.cursor_probe()

        lane_receipts: list[dict[str, Any]] = []
        for idx, surf in enumerate(surfaces):
            lane_id = f"surface-{idx}-{surf.surface_id}"
            with guard.guard_lane(lane_id, surface_kind="native_gui"):
                exec_res = self._dispatch_action(
                    "background_ping",
                    surf,
                    {"surface_id": surf.surface_id, "lane_id": lane_id},
                )
                lane_receipts.append({"lane_id": lane_id, "execution": exec_res})

        after_snap = self.focus_probe.snapshot()
        after_cursor = self.cursor_probe()
        guard_summary = guard.summary()

        dx = int(after_cursor[0]) - int(before_cursor[0])
        dy = int(after_cursor[1]) - int(before_cursor[1])
        displacement: int | float = 0 if (dx == 0 and dy == 0) else math.hypot(dx, dy)

        focus_stolen = bool(
            (baseline.hwnd != after_snap.hwnd)
            or (baseline.desktop_name and after_snap.desktop_name and baseline.desktop_name != after_snap.desktop_name)
            or (not guard_summary.get("intact", True))
        )
        cursor_stolen = bool(before_cursor != after_cursor or displacement != 0)
        isolated = (not focus_stolen) and (not cursor_stolen) and (displacement == 0)

        telemetry = IsolationTelemetry(
            before_hwnd=baseline.hwnd,
            after_hwnd=after_snap.hwnd,
            before_cursor=before_cursor,
            after_cursor=after_cursor,
            focus_stolen=focus_stolen,
            cursor_stolen=cursor_stolen,
            cursor_displacement_px=displacement,
            isolated=isolated,
            focus_guard_summary=guard_summary,
        )

        scenario = CrucibleScenarioResult(
            scenario_id="multi_window_isolation",
            name="Multi-Window Background Isolation",
            ok=isolated,
            reason="zero_focus_and_cursor_theft" if isolated else "isolation_violation_detected",
            error_code=None if isolated else "ISOLATION_VIOLATION",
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
            )
            return CrucibleReport(
                ok=False,
                verification_status="UNAVAILABLE",
                reason=availability.unavailable_reason or "native_backend_unavailable",
                error_code=availability.error_code or "NATIVE_UNAVAILABLE",
                unavailable_reason=availability.unavailable_reason or "native_backend_unavailable",
                native_availability=availability,
                isolation=telemetry,
                scenarios=(avail_scenario,),
                captures_dir=_repo_rel(self.captures_dir, self.repo_root),
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                timestamp_utc=timestamp_utc,
            )

        active_surfaces = list(surfaces) or [SurfaceDescriptor(surface_id="primary")]
        primary = active_surfaces[0]

        s1 = self.run_menu_hotkey_scenario(primary, intent=menu_intent)
        s2 = self.run_text_entry_scenario(primary, text=text_payload)
        s3 = self.run_drag_gesture_scenario(primary)
        s4, isolation = self.run_multi_window_isolation_scenario(active_surfaces)
        scenarios = (s1, s2, s3, s4, avail_scenario)

        all_ok = all(s.ok for s in scenarios) and isolation.isolated
        verification_status = "LIVE_VERIFIED" if all_ok else "FAILED"
        failed = [s for s in scenarios if not s.ok]
        reason = "all_crucible_scenarios_verified" if all_ok else "; ".join(
            f"{s.scenario_id}:{s.reason}" for s in failed
        )
        error_code = None if all_ok else (failed[0].error_code if failed else "CRUCIBLE_FAILED")
        unavailable_reason = (
            None
            if all_ok
            else next((s.unavailable_reason for s in failed if s.unavailable_reason), None)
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
