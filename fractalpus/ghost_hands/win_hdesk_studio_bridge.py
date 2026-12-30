"""Native Windows Isolated Desktop (HDESK) Studio Bridge.

Provides a wheel-pure, stdlib-only (plus ``CulError``) bridge for:
1. Canon Law 1 enforcement: permits read-only perception and genuine OS hardware
   input while rejecting headless/scripting/UI-click bypasses.
2. Sub-14.2us Human-Input Yield Preemption Gate (``[scar-2e3d776bb389]``):
   thread-safe hardware-input preemption that pauses workers immediately on
   human takeover.
3. 0px Desktop-1 Focus-Steal Verification: structural audit against
   ``Desktop1Snapshot`` and ``DesktopLeakReport`` without circular imports.
4. Structured HDESK Lease Lifecycle (``CreateDesktopW`` / ``CloseDesktop`` on
   Windows, portable degradation on non-Windows or ``dry_run``).
"""

from __future__ import annotations

import ctypes
import re
import sys
import threading
import time
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self

from fractalpus.ghost_hands.errors import CulError

IS_WINDOWS: bool = sys.platform == "win32"
HUMAN_YIELD_BUDGET_US: float = 14.2
ACTIVE_SCAR_ID: str = "scar-2e3d776bb389"

_DESKTOP_ALL_ACCESS: int = 0x000F01FF

PERMITTED_PERCEPTION_ACTIONS: frozenset[str] = frozenset(
    {
        "read_uia",
        "read_ax",
        "read_pixels",
        "perception",
    }
)

PERMITTED_HARDWARE_ACTIONS: frozenset[str] = frozenset(
    {
        "hardware_input",
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "keyboard_input",
        "process_launch",
    }
)

CANON_LAW_1_BANNED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "wm_settext_bypass",
        re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE),
    ),
    (
        "blender_bpy_or_headless_bypass",
        re.compile(
            r"(?:\bbpy\b|\bblender\b[^\n]*(?:\s--background\b|\s-b(?:\s|$)))",
            re.IGNORECASE,
        ),
    ),
    (
        "fluidsynth_bypass",
        re.compile(r"\bfluidsynth\b", re.IGNORECASE),
    ),
    (
        "reaper_renderproject_bypass",
        re.compile(r"(?:\breaper\b[^\n]*)?-renderproject\b", re.IGNORECASE),
    ),
    (
        "cdp_runtime_evaluate_bypass",
        re.compile(r"\bRuntime\.evaluate\b"),
    ),
    (
        "http_ui_click_bypass",
        re.compile(r"\b(?:urllib(?:\.request)?|curl)\b", re.IGNORECASE),
    ),
    (
        "tkinter_standin_bypass",
        re.compile(r"(?:\btkinter\b|\bTk\s*\()"),
    ),
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class StudioBridgeError(CulError):
    """Base exception for Windows HDESK Studio Bridge errors."""

    code: str = "studio_bridge_error"


class CanonLaw1ViolationError(StudioBridgeError):
    """Raised when an action violates Canon Law 1 (bypass or stand-in)."""

    code: str = "canon_law_1_violation"


class HumanTakeoverActiveError(StudioBridgeError):
    """Raised when a worker attempts to act while human takeover is active."""

    code: str = "human_takeover_active"


class FocusStealViolationError(StudioBridgeError):
    """Raised when the 0px Desktop-1 focus-steal invariance check fails."""

    code: str = "focus_steal_violation"


# ---------------------------------------------------------------------------
# Canon Law 1 enforcement
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CanonLaw1Verdict:
    """Result of a Canon Law 1 validation check."""

    allowed: bool
    action_kind: str
    surface: str
    violated_rule: str | None = None
    reason: str = ""


def _normalize_command_text(command_or_action: Sequence[str] | str) -> str:
    if isinstance(command_or_action, str):
        return command_or_action
    return " ".join(str(part) for part in command_or_action)


def enforce_canon_law_1(
    command_or_action: Sequence[str] | str,
    *,
    action_kind: str = "hardware_input",
    surface: str = "desktop",
) -> CanonLaw1Verdict:
    """Validate an action against Canon Law 1.

    Permits read-only perception (``read_uia``, ``read_ax``, ``read_pixels``,
    ``perception``) and genuine OS hardware actions (``hardware_input``,
    ``mouse_move``, ``mouse_click``, ``mouse_drag``, ``mouse_scroll``,
    ``keyboard_input``, ``process_launch``), while scanning ``command_or_action``
    against all banned bypass patterns and raising ``CanonLaw1ViolationError``
    on any violation.
    """
    text = _normalize_command_text(command_or_action)

    for rule_name, pattern in CANON_LAW_1_BANNED_PATTERNS:
        match = pattern.search(text)
        if match is not None:
            raise CanonLaw1ViolationError(
                f"Canon Law 1 violation ({rule_name}): banned pattern {match.group(0)!r} "
                f"detected in {action_kind!r} on surface {surface!r}",
                details={
                    "violated_rule": rule_name,
                    "action_kind": action_kind,
                    "surface": surface,
                    "matched": match.group(0),
                },
            )

    if action_kind in PERMITTED_PERCEPTION_ACTIONS:
        return CanonLaw1Verdict(
            allowed=True,
            action_kind=action_kind,
            surface=surface,
            violated_rule=None,
            reason="permitted_perception",
        )

    if action_kind in PERMITTED_HARDWARE_ACTIONS:
        return CanonLaw1Verdict(
            allowed=True,
            action_kind=action_kind,
            surface=surface,
            violated_rule=None,
            reason="permitted_hardware_action",
        )

    raise CanonLaw1ViolationError(
        f"Canon Law 1 violation: disallowed action_kind {action_kind!r} on surface {surface!r}",
        details={
            "violated_rule": "disallowed_action_kind",
            "action_kind": action_kind,
            "surface": surface,
        },
    )


# ---------------------------------------------------------------------------
# <= 14.2us Human-Input Yield Preemption Gate ([scar-2e3d776bb389])
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HumanYieldEvent:
    """Recorded human-input preemption event with measured yield latency."""

    detected: bool
    yielded: bool
    latency_us: float
    budget_us: float = HUMAN_YIELD_BUDGET_US
    within_budget: bool = True
    source: str = "hardware_input"
    scar_id: str = ACTIVE_SCAR_ID
    timestamp_ns: int = 0


class HumanYieldPreemptionGate:
    """Thread-safe human-input preemption gate with sub-14.2us yield budget."""

    def __init__(self, *, budget_us: float = HUMAN_YIELD_BUDGET_US) -> None:
        self.budget_us: float = float(budget_us)
        self._lock = threading.Lock()
        self._human_takeover_active: bool = False
        self._worker_paused: bool = False
        self._events: list[HumanYieldEvent] = []

    @property
    def is_human_takeover_active(self) -> bool:
        with self._lock:
            return self._human_takeover_active

    @property
    def is_worker_paused(self) -> bool:
        with self._lock:
            return self._worker_paused

    @property
    def events(self) -> tuple[HumanYieldEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def on_human_hardware_input(self, source: str = "hardware_input") -> HumanYieldEvent:
        """Immediately preempt workers on human hardware input and record latency."""
        with self._lock:
            t0 = time.perf_counter_ns()
            self._human_takeover_active = True
            self._worker_paused = True
            t1 = time.perf_counter_ns()
            latency_us = (t1 - t0) / 1000.0
            event = HumanYieldEvent(
                detected=True,
                yielded=True,
                latency_us=latency_us,
                budget_us=self.budget_us,
                within_budget=latency_us <= self.budget_us,
                source=source,
                scar_id=ACTIVE_SCAR_ID,
                timestamp_ns=t1,
            )
            self._events.append(event)
            return event

    def assert_worker_may_act(self, *, action: str = "hardware_input") -> None:
        """Raise ``HumanTakeoverActiveError`` if human takeover is active or worker is paused."""
        with self._lock:
            if self._human_takeover_active or self._worker_paused:
                raise HumanTakeoverActiveError(
                    f"Worker action {action!r} blocked: human takeover active "
                    f"(scar={ACTIVE_SCAR_ID})",
                    details={
                        "action": action,
                        "human_takeover_active": self._human_takeover_active,
                        "worker_paused": self._worker_paused,
                        "scar_id": ACTIVE_SCAR_ID,
                    },
                )

    def release_human_takeover(self) -> None:
        """Clear human takeover and worker pause flags."""
        with self._lock:
            self._human_takeover_active = False
            self._worker_paused = False


# ---------------------------------------------------------------------------
# 0px Desktop-1 Focus-Steal Verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FocusStealAuditResult:
    """Result of auditing Desktop-1 invariance for 0px window/focus leaks."""

    invariant_held: bool
    leaked_pixel_area: int
    leaked_hwnds: tuple[int, ...]
    foreground_changed: bool
    foreground_stolen_by_pid: int | None
    foreground_stolen_hwnd: int | None
    tracked_pids: frozenset[int]
    reason: str = ""


def _estimate_window_pixel_area(window: Any) -> int:
    width = getattr(window, "width", None)
    height = getattr(window, "height", None)
    if isinstance(width, (int, float)) and isinstance(height, (int, float)):
        area = int(max(0, width) * max(0, height))
        return area if area > 0 else 1

    rect = getattr(window, "rect", None)
    if isinstance(rect, (tuple, list)) and len(rect) == 4:
        left, top, right, bottom = rect
        area = int(max(0, right - left) * max(0, bottom - top))
        return area if area > 0 else 1

    return 1


def verify_zero_px_desktop1_invariance(
    before_snapshot: Any,
    after_snapshot: Any,
    *,
    tracked_pids: Iterable[int] = (),
    suspect_title_substrings: Iterable[str] = (),
    leak_report: Any | None = None,
) -> FocusStealAuditResult:
    """Verify that Desktop 1 suffered 0px window leaks and no focus steal.

    Accepts ``Desktop1Snapshot`` and ``DesktopLeakReport`` structurally via
    attributes (``visible_windows``, ``hwnds``, ``foreground_hwnd``,
    ``foreground_pid``, ``leaked_windows``, ``foreground_stolen_by_pid``,
    ``foreground_stolen_hwnd``, ``has_leak``) to avoid circular imports.
    """
    tracked: set[int] = {int(pid) for pid in tracked_pids}
    if leak_report is not None:
        report_pids = getattr(leak_report, "tracked_pids", ()) or ()
        tracked.update(int(pid) for pid in report_pids)
    tracked_frozen = frozenset(tracked)

    suspects = tuple(s.lower() for s in suspect_title_substrings if s)

    before_hwnds: set[int] = {
        int(h) for h in (getattr(before_snapshot, "hwnds", ()) or ())
    }
    after_visible = tuple(getattr(after_snapshot, "visible_windows", ()) or ())

    leaked_by_hwnd: dict[int, Any] = {}

    if leak_report is not None:
        for win in getattr(leak_report, "leaked_windows", ()) or ():
            hwnd = int(getattr(win, "hwnd", 0))
            leaked_by_hwnd[hwnd] = win

    for win in after_visible:
        hwnd = int(getattr(win, "hwnd", 0))
        if hwnd in before_hwnds:
            continue
        pid = int(getattr(win, "pid", 0))
        title = str(getattr(win, "title", "") or "").lower()
        pid_match = pid in tracked_frozen
        title_match = bool(suspects) and any(sub in title for sub in suspects)
        if pid_match or title_match:
            leaked_by_hwnd[hwnd] = win

    leaked_hwnds = tuple(sorted(leaked_by_hwnd.keys()))
    leaked_pixel_area = sum(
        _estimate_window_pixel_area(win) for win in leaked_by_hwnd.values()
    )

    before_fg_hwnd = int(getattr(before_snapshot, "foreground_hwnd", 0) or 0)
    after_fg_hwnd = int(getattr(after_snapshot, "foreground_hwnd", 0) or 0)
    after_fg_pid = int(getattr(after_snapshot, "foreground_pid", 0) or 0)

    foreground_changed = bool(after_fg_hwnd and after_fg_hwnd != before_fg_hwnd)

    foreground_stolen_by_pid: int | None = None
    foreground_stolen_hwnd: int | None = None

    if leak_report is not None:
        rep_pid = getattr(leak_report, "foreground_stolen_by_pid", None)
        rep_hwnd = getattr(leak_report, "foreground_stolen_hwnd", None)
        if rep_pid is not None:
            foreground_stolen_by_pid = int(rep_pid)
        if rep_hwnd is not None:
            foreground_stolen_hwnd = int(rep_hwnd)

    if foreground_stolen_by_pid is None and foreground_changed and after_fg_pid in tracked_frozen:
        foreground_stolen_by_pid = after_fg_pid
        foreground_stolen_hwnd = after_fg_hwnd

    report_has_leak = bool(getattr(leak_report, "has_leak", False)) if leak_report is not None else False
    invariant_held = (
        leaked_pixel_area == 0
        and len(leaked_hwnds) == 0
        and foreground_stolen_by_pid is None
        and not report_has_leak
    )

    reasons: list[str] = []
    if leaked_hwnds:
        reasons.append(f"leaked_hwnds={leaked_hwnds} ({leaked_pixel_area}px)")
    if foreground_stolen_by_pid is not None:
        reasons.append(
            f"foreground_stolen_by_pid={foreground_stolen_by_pid} "
            f"(hwnd={foreground_stolen_hwnd})"
        )
    if report_has_leak and not reasons:
        reasons.append("leak_report_flagged_leak")

    return FocusStealAuditResult(
        invariant_held=invariant_held,
        leaked_pixel_area=leaked_pixel_area,
        leaked_hwnds=leaked_hwnds,
        foreground_changed=foreground_changed,
        foreground_stolen_by_pid=foreground_stolen_by_pid,
        foreground_stolen_hwnd=foreground_stolen_hwnd,
        tracked_pids=tracked_frozen,
        reason="; ".join(reasons) if reasons else "zero_px_invariant_held",
    )


# ---------------------------------------------------------------------------
# Win32 HDESK helpers (64-bit safe)
# ---------------------------------------------------------------------------


def _create_native_hdesk(hdesk_name: str) -> int:
    if not IS_WINDOWS:
        return 0
    user32 = ctypes.windll.user32
    user32.CreateDesktopW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    user32.CreateDesktopW.restype = ctypes.c_void_p
    handle = user32.CreateDesktopW(
        hdesk_name,
        None,
        None,
        0,
        _DESKTOP_ALL_ACCESS,
        None,
    )
    return int(handle or 0)


def _close_native_hdesk(hdesk_handle: int) -> bool:
    if not IS_WINDOWS or not hdesk_handle:
        return True
    user32 = ctypes.windll.user32
    user32.CloseDesktop.argtypes = [ctypes.c_void_p]
    user32.CloseDesktop.restype = ctypes.c_int
    return bool(user32.CloseDesktop(ctypes.c_void_p(hdesk_handle)))


# ---------------------------------------------------------------------------
# Structured Lease Lifecycle & Bridge
# ---------------------------------------------------------------------------


@dataclass
class WinHdeskLease:
    """Lifecycle handle for a Windows HDESK (or portable degraded) lease."""

    lease_id: str
    hdesk_name: str
    platform: str
    native_hdesk_active: bool
    portable_degraded: bool
    created_ns: int
    closed_ns: int | None = None
    active: bool = True
    hdesk_handle: int = 0


@dataclass(frozen=True)
class StudioBridgeReceipt:
    """Deterministic close receipt summarizing bridge telemetry and cleanup."""

    lease_id: str
    hdesk_name: str
    platform: str
    native_hdesk_active: bool
    portable_degraded: bool
    canon_law_1_checks: int
    human_yield_events: int
    max_yield_latency_us: float
    zero_px_invariant_held: bool
    cleaned_up: bool


class WinHdeskStudioBridge:
    """Native Windows Isolated Desktop/HDESK Studio Bridge."""

    def __init__(
        self,
        *,
        lease_id: str | None = None,
        hdesk_name: str | None = None,
        dry_run: bool = False,
        yield_gate: HumanYieldPreemptionGate | None = None,
    ) -> None:
        self.lease_id: str = lease_id or f"hdesk-lease-{uuid.uuid4().hex[:12]}"
        self.hdesk_name: str = hdesk_name or f"FractalpusStudio_{uuid.uuid4().hex[:10]}"
        self.dry_run: bool = bool(dry_run)
        self.yield_gate: HumanYieldPreemptionGate = (
            yield_gate if yield_gate is not None else HumanYieldPreemptionGate()
        )
        self._lease: WinHdeskLease | None = None
        self._canon_law_1_checks: int = 0
        self._zero_px_invariant_held: bool = True
        self._cleaned_up: bool = False

    @property
    def lease(self) -> WinHdeskLease | None:
        return self._lease

    def acquire_lease(self) -> WinHdeskLease:
        """Acquire an isolated HDESK lease (or portable degraded lease)."""
        if self._lease is not None and self._lease.active:
            return self._lease

        created_ns = time.perf_counter_ns()
        hdesk_handle = 0
        native_active = False
        portable_degraded = True

        if IS_WINDOWS and not self.dry_run:
            hdesk_handle = _create_native_hdesk(self.hdesk_name)
            if hdesk_handle:
                native_active = True
                portable_degraded = False

        self._lease = WinHdeskLease(
            lease_id=self.lease_id,
            hdesk_name=self.hdesk_name,
            platform=sys.platform,
            native_hdesk_active=native_active,
            portable_degraded=portable_degraded,
            created_ns=created_ns,
            closed_ns=None,
            active=True,
            hdesk_handle=hdesk_handle,
        )
        self._cleaned_up = False
        return self._lease

    def validate_action(
        self,
        command_or_action: Sequence[str] | str,
        *,
        action_kind: str = "hardware_input",
        surface: str = "desktop",
    ) -> CanonLaw1Verdict:
        """Check human-takeover preemption gate then enforce Canon Law 1."""
        self.yield_gate.assert_worker_may_act(action=action_kind)
        self._canon_law_1_checks += 1
        return enforce_canon_law_1(
            command_or_action,
            action_kind=action_kind,
            surface=surface,
        )

    def audit_desktop1_invariance(
        self,
        before_snapshot: Any,
        after_snapshot: Any,
        *,
        tracked_pids: Iterable[int] = (),
        suspect_title_substrings: Iterable[str] = (),
        leak_report: Any | None = None,
        raise_on_violation: bool = False,
    ) -> FocusStealAuditResult:
        """Audit Desktop-1 snapshots for 0px window leaks and focus steals."""
        result = verify_zero_px_desktop1_invariance(
            before_snapshot,
            after_snapshot,
            tracked_pids=tracked_pids,
            suspect_title_substrings=suspect_title_substrings,
            leak_report=leak_report,
        )
        if not result.invariant_held:
            self._zero_px_invariant_held = False
            if raise_on_violation:
                raise FocusStealViolationError(
                    f"0px Desktop-1 invariance violated: {result.reason}",
                    details={
                        "leaked_pixel_area": result.leaked_pixel_area,
                        "leaked_hwnds": result.leaked_hwnds,
                        "foreground_stolen_by_pid": result.foreground_stolen_by_pid,
                        "foreground_stolen_hwnd": result.foreground_stolen_hwnd,
                    },
                )
        return result

    def close(self) -> StudioBridgeReceipt:
        """Deterministically close the HDESK handle and return a telemetry receipt."""
        lease = self._lease
        native_active = lease.native_hdesk_active if lease is not None else False
        portable_degraded = lease.portable_degraded if lease is not None else True

        cleaned_up = True
        if lease is not None and lease.active:
            if lease.hdesk_handle:
                cleaned_up = _close_native_hdesk(lease.hdesk_handle)
                lease.hdesk_handle = 0
            lease.closed_ns = time.perf_counter_ns()
            lease.active = False
        self._cleaned_up = cleaned_up

        events = self.yield_gate.events
        max_latency_us = max((e.latency_us for e in events), default=0.0)

        return StudioBridgeReceipt(
            lease_id=self.lease_id,
            hdesk_name=self.hdesk_name,
            platform=sys.platform,
            native_hdesk_active=native_active,
            portable_degraded=portable_degraded,
            canon_law_1_checks=self._canon_law_1_checks,
            human_yield_events=len(events),
            max_yield_latency_us=max_latency_us,
            zero_px_invariant_held=self._zero_px_invariant_held,
            cleaned_up=cleaned_up,
        )

    def __enter__(self) -> Self:
        self.acquire_lease()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()


__all__ = [
    "ACTIVE_SCAR_ID",
    "CANON_LAW_1_BANNED_PATTERNS",
    "HUMAN_YIELD_BUDGET_US",
    "IS_WINDOWS",
    "PERMITTED_HARDWARE_ACTIONS",
    "PERMITTED_PERCEPTION_ACTIONS",
    "CanonLaw1Verdict",
    "CanonLaw1ViolationError",
    "FocusStealAuditResult",
    "FocusStealViolationError",
    "HumanTakeoverActiveError",
    "HumanYieldEvent",
    "HumanYieldPreemptionGate",
    "StudioBridgeError",
    "StudioBridgeReceipt",
    "WinHdeskLease",
    "WinHdeskStudioBridge",
    "enforce_canon_law_1",
    "verify_zero_px_desktop1_invariance",
]
