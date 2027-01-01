"""Live Windows hidden-desktop scaling, teardown, and leak-zero proof harness.

Exercises ``CreateDesktopW`` / ``CloseDesktop`` on Windows (when available)
through ``VirtualDesktopAllocator`` while measuring real handle/RAM/CPU
telemetry and enforcing strict ``try``/``finally`` teardown.

Zero invented concurrency caps: seat allocation stops dynamically when real
RAM/CPU/handle pressure defers admission via ``VirtualDesktopAllocator``.
On non-Windows hosts or when Win32 desktop APIs are unavailable, the harness
reports ``live_verified=False`` honestly instead of faking a live pass.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.desktop_pool.popup_focus_immunity_soak import (
    PopupFocusImmunitySoakResult,
    run_popup_focus_immunity_soak,
)
from fractalpus.desktop_pool.virtual_desktop_allocator import (
    DesktopBackendResult,
    NoopVirtualDesktopBackend,
    VirtualDesktopAllocator,
    VirtualDesktopBackend,
)

# Win32 desktop access mask: GENERIC_ALL (0x10000000)
_DESKTOP_GENERIC_ALL = 0x10000000


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _probe_process_handle_count() -> int | None:
    """Return current OS handle count on Windows, or ``None`` if unavailable."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetCurrentProcess()
        count = ctypes.c_ulong(0)
        ok = kernel32.GetProcessHandleCount(handle, ctypes.byref(count))
        if ok:
            return int(count.value)
    except (AttributeError, OSError, ValueError):
        return None
    return None


def _probe_memory_and_cpu() -> tuple[int | None, float, float]:
    """Return ``(rss_bytes, ram_used_pct, cpu_used_pct)`` from live host metrics."""
    try:
        import psutil  # type: ignore[import-untyped]

        proc = psutil.Process()
        rss = int(proc.memory_info().rss)
        ram_pct = float(psutil.virtual_memory().percent)
        cpu_pct = float(psutil.cpu_percent(interval=None))
        return rss, ram_pct, cpu_pct
    except Exception:  # noqa: BLE001
        return None, 0.0, 0.0


@dataclass(frozen=True)
class ResourceTelemetrySnapshot:
    """Point-in-time host and desktop-handle telemetry snapshot."""

    timestamp_utc: str
    handle_count: int | None
    rss_bytes: int | None
    ram_used_pct: float
    cpu_used_pct: float
    open_desktop_handles: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_utc": self.timestamp_utc,
            "handle_count": self.handle_count,
            "rss_bytes": self.rss_bytes,
            "ram_used_pct": self.ram_used_pct,
            "cpu_used_pct": self.cpu_used_pct,
            "open_desktop_handles": self.open_desktop_handles,
        }


def capture_telemetry_snapshot(open_desktop_handles: int) -> ResourceTelemetrySnapshot:
    """Capture a live host telemetry snapshot alongside tracked handle count."""
    rss_bytes, ram_used_pct, cpu_used_pct = _probe_memory_and_cpu()
    return ResourceTelemetrySnapshot(
        timestamp_utc=_utc_now_iso(),
        handle_count=_probe_process_handle_count(),
        rss_bytes=rss_bytes,
        ram_used_pct=ram_used_pct,
        cpu_used_pct=cpu_used_pct,
        open_desktop_handles=int(open_desktop_handles),
    )


class WindowsHiddenDesktopBackend:
    """``VirtualDesktopBackend`` backed by Win32 ``CreateDesktopW`` / ``CloseDesktop``."""

    backend_kind: str = "win32_hdesk"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._handles: dict[str, int] = {}

    def is_available(self) -> bool:
        """Return ``True`` when running on Windows with Win32 desktop APIs."""
        if sys.platform != "win32":
            return False
        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            return hasattr(user32, "CreateDesktopW") and hasattr(user32, "CloseDesktop")
        except (AttributeError, OSError):
            return False

    def create_desktop(self, desktop_index: int, name: str) -> DesktopBackendResult:
        desktop_id = f"hdesk-{desktop_index}-{uuid.uuid4().hex[:8]}"
        if not self.is_available():
            return DesktopBackendResult(
                desktop_id=desktop_id,
                os_desktop_created=False,
                backend_kind=self.backend_kind,
                name=name,
                error="win32_desktop_api_unavailable",
            )
        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            safe_name = f"{name}-{uuid.uuid4().hex[:6]}"
            handle = user32.CreateDesktopW(
                safe_name,
                None,
                None,
                0,
                _DESKTOP_GENERIC_ALL,
                None,
            )
            if not handle:
                err_code = ctypes.get_last_error()
                return DesktopBackendResult(
                    desktop_id=desktop_id,
                    os_desktop_created=False,
                    backend_kind=self.backend_kind,
                    name=safe_name,
                    error=f"CreateDesktopW_failed:{err_code}",
                )
            with self._lock:
                self._handles[desktop_id] = int(handle)
            return DesktopBackendResult(
                desktop_id=desktop_id,
                os_desktop_created=True,
                backend_kind=self.backend_kind,
                name=safe_name,
            )
        except Exception as exc:  # noqa: BLE001
            return DesktopBackendResult(
                desktop_id=desktop_id,
                os_desktop_created=False,
                backend_kind=self.backend_kind,
                name=name,
                error=str(exc),
            )

    def destroy_desktop(self, desktop_id: str) -> bool:
        with self._lock:
            handle = self._handles.get(desktop_id)
        if handle is None:
            return False
        if not self.is_available():
            return False
        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            closed = bool(user32.CloseDesktop(ctypes.c_void_p(handle)))
            if closed:
                with self._lock:
                    self._handles.pop(desktop_id, None)
            return closed
        except Exception:  # noqa: BLE001
            return False

    def list_desktops(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._handles.keys())


@dataclass(frozen=True)
class SeatAllocationSample:
    """Outcome record for a single seat allocation attempt in a proof run."""

    seat_id: str
    desktop_id: str | None
    desktop_index: int | None
    allocated: bool
    os_desktop_created: bool
    latency_ms: float
    action: str
    reason: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "desktop_id": self.desktop_id,
            "desktop_index": self.desktop_index,
            "allocated": self.allocated,
            "os_desktop_created": self.os_desktop_created,
            "latency_ms": self.latency_ms,
            "action": self.action,
            "reason": self.reason,
            "error": self.error,
        }


@dataclass(frozen=True)
class HdeskScalingProofResult:
    """Structured receipt produced by ``run_live_hdesk_scaling_proof``."""

    status: str
    requested_seats: int
    allocated_seats: int
    released_seats: int
    leaked_handles: int
    live_verified: bool
    backend_kind: str
    backpressure_triggered: bool
    backpressure_reason: str | None
    baseline_telemetry: ResourceTelemetrySnapshot
    peak_telemetry: ResourceTelemetrySnapshot
    post_teardown_telemetry: ResourceTelemetrySnapshot
    samples: tuple[SeatAllocationSample, ...] = field(default_factory=tuple)
    teardown_errors: tuple[str, ...] = field(default_factory=tuple)
    duration_ms: float = 0.0
    error: str | None = None
    focus_immunity_result: PopupFocusImmunitySoakResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "requested_seats": self.requested_seats,
            "allocated_seats": self.allocated_seats,
            "released_seats": self.released_seats,
            "leaked_handles": self.leaked_handles,
            "live_verified": self.live_verified,
            "backend_kind": self.backend_kind,
            "backpressure_triggered": self.backpressure_triggered,
            "backpressure_reason": self.backpressure_reason,
            "baseline_telemetry": self.baseline_telemetry.to_dict(),
            "peak_telemetry": self.peak_telemetry.to_dict(),
            "post_teardown_telemetry": self.post_teardown_telemetry.to_dict(),
            "samples": [s.to_dict() for s in self.samples],
            "teardown_errors": list(self.teardown_errors),
            "duration_ms": self.duration_ms,
            "error": self.error,
            "focus_immunity_result": (
                None
                if self.focus_immunity_result is None
                else self.focus_immunity_result.to_dict()
            ),
        }


def run_live_hdesk_scaling_proof(
    requested_seats: int,
    *,
    allocator: VirtualDesktopAllocator | None = None,
    backend: VirtualDesktopBackend | None = None,
    workspace: str = "yv1_hdesk_proof",
    telemetry_fn: Callable[[int], ResourceTelemetrySnapshot] | None = None,
    pressure_provider: Callable[[], dict[str, float | int | bool]] | None = None,
    fail_after_n: int | None = None,
    verify_focus_immunity: bool = False,
    focus_probe_fn: Callable[[], Any] | None = None,
) -> HdeskScalingProofResult:
    """Allocate ``requested_seats`` hidden desktops, measure telemetry, and tear down.

    Guarantees ``try``/``finally`` teardown of every allocated desktop handle
    even on partial failure or raised exceptions.
    """
    if isinstance(requested_seats, bool) or requested_seats < 0:
        raise ValueError("requested_seats must be a non-negative integer")

    start = time.perf_counter()
    if allocator is None:
        if backend is None:
            win_backend = WindowsHiddenDesktopBackend()
            active_backend: VirtualDesktopBackend = (
                win_backend if win_backend.is_available() else NoopVirtualDesktopBackend()
            )
        else:
            active_backend = backend
        active_allocator = VirtualDesktopAllocator(
            backend=active_backend,
            workspace=workspace,
        )
    else:
        active_allocator = allocator
        active_backend = active_allocator._backend

    sample_telemetry = telemetry_fn or capture_telemetry_snapshot
    baseline = sample_telemetry(len(active_backend.list_desktops()))
    samples: list[SeatAllocationSample] = []
    allocated_seats = 0
    all_os_created = True
    backpressure_triggered = False
    backpressure_reason: str | None = None
    run_error: str | None = None
    released_seats = 0
    teardown_errors: list[str] = []
    peak = baseline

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
                snap = sample_telemetry(len(active_backend.list_desktops()))
                ram_used_pct = snap.ram_used_pct
                cpu_used_pct = snap.cpu_used_pct
                retry_after_ms = 0
                rate_limited = False

            seat_id = f"{workspace}-seat-{idx + 1}"
            t0 = time.perf_counter()
            result = active_allocator.allocate(
                seat_id=seat_id,
                agent_id=f"proof-agent-{idx + 1}",
                ram_used_pct=ram_used_pct,
                cpu_used_pct=cpu_used_pct,
                retry_after_ms=retry_after_ms,
                rate_limited=rate_limited,
            )
            latency_ms = (time.perf_counter() - t0) * 1000.0

            if result.admitted and result.allocation is not None:
                allocated_seats += 1
                if not result.allocation.os_desktop_created:
                    all_os_created = False
                samples.append(
                    SeatAllocationSample(
                        seat_id=seat_id,
                        desktop_id=result.allocation.desktop_id,
                        desktop_index=result.allocation.desktop_index,
                        allocated=True,
                        os_desktop_created=result.allocation.os_desktop_created,
                        latency_ms=latency_ms,
                        action=result.action,
                        reason=result.reason,
                    )
                )
            elif result.ok and not result.admitted:
                backpressure_triggered = True
                backpressure_reason = result.reason
                samples.append(
                    SeatAllocationSample(
                        seat_id=seat_id,
                        desktop_id=None,
                        desktop_index=None,
                        allocated=False,
                        os_desktop_created=False,
                        latency_ms=latency_ms,
                        action=result.action,
                        reason=result.reason,
                    )
                )
                break
            else:
                all_os_created = False
                run_error = result.reason
                samples.append(
                    SeatAllocationSample(
                        seat_id=seat_id,
                        desktop_id=(
                            None
                            if result.allocation is None
                            else result.allocation.desktop_id
                        ),
                        desktop_index=(
                            None
                            if result.allocation is None
                            else result.allocation.desktop_index
                        ),
                        allocated=False,
                        os_desktop_created=False,
                        latency_ms=latency_ms,
                        action=result.action,
                        reason=result.reason,
                        error=result.reason,
                    )
                )
                break

        peak = sample_telemetry(len(active_backend.list_desktops()))
    except Exception as exc:  # noqa: BLE001
        run_error = str(exc)
        peak = sample_telemetry(len(active_backend.list_desktops()))
    finally:
        teardown = active_allocator.teardown_all()
        released_seats = int(teardown.get("released_count", 0))
        for item in teardown.get("failed", []):
            teardown_errors.append(str(item.get("error") or item.get("reason") or item))

    post_teardown = sample_telemetry(len(active_backend.list_desktops()))
    leaked_handles = max(len(active_backend.list_desktops()), post_teardown.open_desktop_handles)

    live_verified = (
        allocated_seats > 0
        and all_os_created
        and leaked_handles == 0
        and not teardown_errors
        and run_error is None
    )

    if leaked_handles > 0:
        status = "leaked"
    elif run_error is not None or teardown_errors:
        status = "failed"
    elif backpressure_triggered:
        status = "backpressured"
    elif live_verified:
        status = "passed_live"
    else:
        status = "passed_simulated"

    focus_immunity_result: PopupFocusImmunitySoakResult | None = None
    if verify_focus_immunity:
        focus_immunity_result = run_popup_focus_immunity_soak(
            requested_seats,
            backend=active_backend,
            workspace=f"{workspace}_focus",
            focus_probe_fn=focus_probe_fn,
            pressure_provider=pressure_provider,
        )
        if (
            focus_immunity_result.focus_steals > 0
            or focus_immunity_result.stray_popups > 0
            or focus_immunity_result.leaked_handles > 0
            or focus_immunity_result.error is not None
        ):
            live_verified = False
            if status in {"passed_live", "passed_simulated", "backpressured"}:
                status = focus_immunity_result.status
        elif not focus_immunity_result.live_verified:
            live_verified = False
            if status == "passed_live":
                status = "passed_simulated"

    duration_ms = (time.perf_counter() - start) * 1000.0
    return HdeskScalingProofResult(
        status=status,
        requested_seats=requested_seats,
        allocated_seats=allocated_seats,
        released_seats=released_seats,
        leaked_handles=leaked_handles,
        live_verified=live_verified,
        backend_kind=active_backend.backend_kind,
        backpressure_triggered=backpressure_triggered,
        backpressure_reason=backpressure_reason,
        baseline_telemetry=baseline,
        peak_telemetry=peak,
        post_teardown_telemetry=post_teardown,
        samples=tuple(samples),
        teardown_errors=tuple(teardown_errors),
        duration_ms=duration_ms,
        error=run_error,
        focus_immunity_result=focus_immunity_result,
    )
