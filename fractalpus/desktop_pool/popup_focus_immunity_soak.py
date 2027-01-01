"""Live HDESK zero-focus-steal and popup-immunity soak harness (AD-3).

Proves that parallel multi-desktop agent allocation and workload execution
cause ``0`` Desktop-1 foreground focus steals and ``0`` stray popup windows
while enforcing strict ``try``/``finally`` handle teardown.

Zero invented concurrency caps: seat allocation stops dynamically on real
RAM/CPU/latency/429 backpressure via ``VirtualDesktopAllocator``.
Honesty ladder: ``live_verified`` is ``True`` ONLY when both Win32 HDESK
allocation AND live Win32 foreground/popup probes actually ran with 0
violations, 0 leaked handles, and 0 errors.
"""

from __future__ import annotations

import ctypes
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.desktop_pool.virtual_desktop_allocator import (
    NoopVirtualDesktopBackend,
    VirtualDesktopAllocator,
    VirtualDesktopBackend,
)

# Win32 window style constants
_GWL_STYLE = -16
_WS_POPUP = 0x80000000
_MAX_TITLE_CHARS = 512
_MAX_CLASS_CHARS = 256


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class DesktopWindowSnapshot:
    """Point-in-time snapshot of a top-level window on a desktop."""

    hwnd: int
    title: str
    class_name: str
    desktop_id: str
    is_popup: bool = False
    is_visible: bool = True
    pid: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "title": self.title,
            "class_name": self.class_name,
            "desktop_id": self.desktop_id,
            "is_popup": self.is_popup,
            "is_visible": self.is_visible,
            "pid": self.pid,
        }


@dataclass(frozen=True)
class FocusProbeSnapshot:
    """Point-in-time Desktop-1 foreground focus and visible popup snapshot."""

    timestamp_utc: str
    foreground_hwnd: int | None
    foreground_title: str
    desktop_id: str
    visible_popups: tuple[DesktopWindowSnapshot, ...] = ()
    live_probe: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "foreground_hwnd": self.foreground_hwnd,
            "foreground_title": self.foreground_title,
            "desktop_id": self.desktop_id,
            "visible_popups": [w.to_dict() for w in self.visible_popups],
            "live_probe": self.live_probe,
        }


@dataclass(frozen=True)
class FocusImmunityViolation:
    """Recorded focus-steal or stray-popup violation during a soak run."""

    kind: str
    timestamp_utc: str
    seat_id: str | None
    hwnd: int | None
    title: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "timestamp_utc": self.timestamp_utc,
            "seat_id": self.seat_id,
            "hwnd": self.hwnd,
            "title": self.title,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class PopupFocusImmunitySoakResult:
    """Structured receipt produced by ``run_popup_focus_immunity_soak``."""

    status: str
    requested_seats: int
    allocated_seats: int
    released_seats: int
    leaked_handles: int
    focus_steals: int
    stray_popups: int
    unit_verified: bool
    live_verified: bool
    backend_kind: str
    baseline_foreground_hwnd: int | None
    violations: tuple[FocusImmunityViolation, ...] = field(default_factory=tuple)
    probe_samples: int = 0
    teardown_errors: tuple[str, ...] = field(default_factory=tuple)
    duration_ms: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "requested_seats": self.requested_seats,
            "allocated_seats": self.allocated_seats,
            "released_seats": self.released_seats,
            "leaked_handles": self.leaked_handles,
            "focus_steals": self.focus_steals,
            "stray_popups": self.stray_popups,
            "unit_verified": self.unit_verified,
            "live_verified": self.live_verified,
            "backend_kind": self.backend_kind,
            "baseline_foreground_hwnd": self.baseline_foreground_hwnd,
            "violations": [v.to_dict() for v in self.violations],
            "probe_samples": self.probe_samples,
            "teardown_errors": list(self.teardown_errors),
            "duration_ms": self.duration_ms,
            "error": self.error,
        }


def _read_win32_window_text(user32: Any, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(_MAX_TITLE_CHARS)
    length = user32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, _MAX_TITLE_CHARS)
    return buf.value[:length] if length > 0 else ""


def _read_win32_class_name(user32: Any, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(_MAX_CLASS_CHARS)
    length = user32.GetClassNameW(ctypes.c_void_p(hwnd), buf, _MAX_CLASS_CHARS)
    return buf.value[:length] if length > 0 else ""


def probe_desktop1_focus_and_popups() -> FocusProbeSnapshot:
    """Capture live Desktop-1 foreground HWND and visible popup windows.

    On Windows with ``user32`` available, queries ``GetForegroundWindow``,
    ``GetWindowTextW``, and ``EnumWindows`` and returns ``live_probe=True``.
    On non-Windows hosts or when Win32 APIs are unavailable, returns an honest
    non-live snapshot with ``live_probe=False``.
    """
    ts = _utc_now_iso()
    if sys.platform != "win32":
        return FocusProbeSnapshot(
            timestamp_utc=ts,
            foreground_hwnd=None,
            foreground_title="",
            desktop_id="desktop-1",
            visible_popups=(),
            live_probe=False,
        )

    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        fg_raw = user32.GetForegroundWindow()
        fg_hwnd = int(fg_raw) if fg_raw else None
        fg_title = _read_win32_window_text(user32, fg_hwnd) if fg_hwnd else ""

        popups: list[DesktopWindowSnapshot] = []
        enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _enum_cb(hwnd_val: int | None, _lparam: int | None) -> bool:
            if not hwnd_val:
                return True
            hwnd_int = int(hwnd_val)
            if not user32.IsWindowVisible(ctypes.c_void_p(hwnd_int)):
                return True
            style = int(user32.GetWindowLongW(ctypes.c_void_p(hwnd_int), _GWL_STYLE))
            is_popup = bool(style & _WS_POPUP)
            if not is_popup:
                return True
            title = _read_win32_window_text(user32, hwnd_int)
            class_name = _read_win32_class_name(user32, hwnd_int)
            pid_val = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd_int), ctypes.byref(pid_val))
            popups.append(
                DesktopWindowSnapshot(
                    hwnd=hwnd_int,
                    title=title,
                    class_name=class_name,
                    desktop_id="desktop-1",
                    is_popup=True,
                    is_visible=True,
                    pid=int(pid_val.value) if pid_val.value else None,
                )
            )
            return True

        callback = enum_proc_type(_enum_cb)
        user32.EnumWindows(callback, 0)
        return FocusProbeSnapshot(
            timestamp_utc=ts,
            foreground_hwnd=fg_hwnd,
            foreground_title=fg_title,
            desktop_id="desktop-1",
            visible_popups=tuple(popups),
            live_probe=True,
        )
    except Exception:  # noqa: BLE001
        return FocusProbeSnapshot(
            timestamp_utc=ts,
            foreground_hwnd=None,
            foreground_title="",
            desktop_id="desktop-1",
            visible_popups=(),
            live_probe=False,
        )


def _resolve_default_backend() -> VirtualDesktopBackend:
    from fractalpus.desktop_pool.live_hdesk_scaling_proof import (
        WindowsHiddenDesktopBackend,
    )

    win_backend = WindowsHiddenDesktopBackend()
    return win_backend if win_backend.is_available() else NoopVirtualDesktopBackend()


def run_popup_focus_immunity_soak(
    requested_seats: int,
    *,
    allocator: VirtualDesktopAllocator | None = None,
    backend: VirtualDesktopBackend | None = None,
    workspace: str = "ad3_popup_focus_soak",
    focus_probe_fn: Callable[[], FocusProbeSnapshot] | None = None,
    seat_workload_fn: Callable[[str, str], None] | None = None,
    pressure_provider: Callable[[], dict[str, float | int | bool]] | None = None,
    fail_after_n: int | None = None,
) -> PopupFocusImmunitySoakResult:
    """Run an isolated HDESK popup and focus-theft immunity soak.

    Allocates seats dynamically (stopping on real backpressure), executes
    optional per-seat workloads, polls Desktop-1 foreground focus and visible
    popups after each seat and after teardown, and enforces ``try``/``finally``
    handle cleanup.
    """
    if isinstance(requested_seats, bool) or requested_seats < 0:
        raise ValueError("requested_seats must be a non-negative integer")

    start = time.perf_counter()
    if allocator is None:
        active_backend = backend if backend is not None else _resolve_default_backend()
        active_allocator = VirtualDesktopAllocator(
            backend=active_backend,
            workspace=workspace,
        )
    else:
        active_allocator = allocator
        active_backend = active_allocator._backend

    probe_fn = focus_probe_fn or probe_desktop1_focus_and_popups
    baseline = probe_fn()
    baseline_hwnd = baseline.foreground_hwnd
    baseline_popup_hwnds = {w.hwnd for w in baseline.visible_popups if w.is_visible}

    violations: list[FocusImmunityViolation] = []
    seen_stray_popup_hwnds: set[int] = set()
    probe_samples = 1
    all_probes_live = baseline.live_probe
    allocated_seats = 0
    all_os_created = True
    run_error: str | None = None
    released_seats = 0
    teardown_errors: list[str] = []

    def _inspect_probe(probe: FocusProbeSnapshot, seat_id: str | None) -> None:
        nonlocal probe_samples, all_probes_live
        probe_samples += 1
        if not probe.live_probe:
            all_probes_live = False

        if baseline_hwnd is not None and probe.foreground_hwnd != baseline_hwnd:
            violations.append(
                FocusImmunityViolation(
                    kind="focus_steal",
                    timestamp_utc=probe.timestamp_utc,
                    seat_id=seat_id,
                    hwnd=probe.foreground_hwnd,
                    title=probe.foreground_title,
                    detail=(
                        f"foreground_hwnd changed from {baseline_hwnd} "
                        f"to {probe.foreground_hwnd}"
                    ),
                )
            )
        elif baseline_hwnd is None and probe.foreground_hwnd is not None:
            violations.append(
                FocusImmunityViolation(
                    kind="focus_steal",
                    timestamp_utc=probe.timestamp_utc,
                    seat_id=seat_id,
                    hwnd=probe.foreground_hwnd,
                    title=probe.foreground_title,
                    detail=(
                        f"unexpected foreground_hwnd {probe.foreground_hwnd} "
                        "appeared from None baseline"
                    ),
                )
            )

        for win in probe.visible_popups:
            if not win.is_visible:
                continue
            if win.hwnd in baseline_popup_hwnds or win.hwnd in seen_stray_popup_hwnds:
                continue
            seen_stray_popup_hwnds.add(win.hwnd)
            violations.append(
                FocusImmunityViolation(
                    kind="stray_popup",
                    timestamp_utc=probe.timestamp_utc,
                    seat_id=seat_id,
                    hwnd=win.hwnd,
                    title=win.title,
                    detail=(
                        f"stray popup hwnd={win.hwnd} class={win.class_name!r} "
                        f"desktop={win.desktop_id!r}"
                    ),
                )
            )

    try:
        for idx in range(requested_seats):
            if fail_after_n is not None and allocated_seats >= fail_after_n:
                raise RuntimeError(f"injected_failure_after_{fail_after_n}_seats")

            if pressure_provider is not None:
                p = pressure_provider()
                ram_used_pct = float(p.get("ram_used_pct", 0.0))
                cpu_used_pct = float(p.get("cpu_used_pct", 0.0))
                retry_after_ms = int(p.get("retry_after_ms", 0))
                rate_limited = bool(p.get("rate_limited", False))
            else:
                ram_used_pct = 0.0
                cpu_used_pct = 0.0
                retry_after_ms = 0
                rate_limited = False

            seat_id = f"{workspace}-seat-{idx + 1}"
            result = active_allocator.allocate(
                seat_id=seat_id,
                agent_id=f"soak-agent-{idx + 1}",
                ram_used_pct=ram_used_pct,
                cpu_used_pct=cpu_used_pct,
                retry_after_ms=retry_after_ms,
                rate_limited=rate_limited,
            )

            if result.admitted and result.allocation is not None:
                allocated_seats += 1
                if not result.allocation.os_desktop_created:
                    all_os_created = False
                if seat_workload_fn is not None:
                    seat_workload_fn(seat_id, result.allocation.desktop_id)
                _inspect_probe(probe_fn(), seat_id)
            elif result.ok and not result.admitted:
                break
            else:
                all_os_created = False
                run_error = result.reason
                break
    except Exception as exc:  # noqa: BLE001
        run_error = str(exc)
    finally:
        teardown = active_allocator.teardown_all()
        released_seats = int(teardown.get("released_count", 0))
        for item in teardown.get("failed", []):
            teardown_errors.append(str(item.get("error") or item.get("reason") or item))

    _inspect_probe(probe_fn(), None)

    leaked_handles = len(active_backend.list_desktops())
    focus_steals = sum(1 for v in violations if v.kind == "focus_steal")
    stray_popups = sum(1 for v in violations if v.kind == "stray_popup")

    unit_verified = (
        focus_steals == 0
        and stray_popups == 0
        and leaked_handles == 0
        and not teardown_errors
        and run_error is None
    )
    live_verified = (
        unit_verified
        and allocated_seats > 0
        and all_os_created
        and all_probes_live
    )

    if leaked_handles > 0:
        status = "leaked"
    elif focus_steals > 0 and stray_popups > 0:
        status = "failed_both"
    elif focus_steals > 0:
        status = "failed_focus_steal"
    elif stray_popups > 0:
        status = "failed_stray_popup"
    elif run_error is not None or teardown_errors:
        status = "failed"
    elif live_verified:
        status = "passed_live"
    else:
        status = "passed_simulated"

    duration_ms = (time.perf_counter() - start) * 1000.0
    return PopupFocusImmunitySoakResult(
        status=status,
        requested_seats=requested_seats,
        allocated_seats=allocated_seats,
        released_seats=released_seats,
        leaked_handles=leaked_handles,
        focus_steals=focus_steals,
        stray_popups=stray_popups,
        unit_verified=unit_verified,
        live_verified=live_verified,
        backend_kind=active_backend.backend_kind,
        baseline_foreground_hwnd=baseline_hwnd,
        violations=tuple(violations),
        probe_samples=probe_samples,
        teardown_errors=tuple(teardown_errors),
        duration_ms=duration_ms,
        error=run_error,
    )
