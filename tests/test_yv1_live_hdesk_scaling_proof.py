"""Behavioral tests for live Windows hidden-desktop scaling proof harness (YV-1)."""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from fractalpus.desktop_pool.live_hdesk_scaling_proof import (
    HdeskScalingProofResult,
    ResourceTelemetrySnapshot,
    WindowsHiddenDesktopBackend,
    run_live_hdesk_scaling_proof,
)
from fractalpus.desktop_pool.virtual_desktop_allocator import (
    DesktopBackendResult,
    NoopVirtualDesktopBackend,
    VirtualDesktopAllocator,
)


class _LeakyBackend:
    """Backend that intentionally leaves one handle unreleased for leak detection."""

    backend_kind = "leaky_test_backend"

    def __init__(self, *, leak_after_n: int = 1, os_created: bool = True) -> None:
        self._lock = threading.RLock()
        self._desktops: list[str] = []
        self._leak_after_n = leak_after_n
        self._destroy_calls = 0
        self._os_created = os_created

    def create_desktop(self, desktop_index: int, name: str) -> DesktopBackendResult:
        desktop_id = f"leaky-{desktop_index}"
        with self._lock:
            self._desktops.append(desktop_id)
        return DesktopBackendResult(
            desktop_id=desktop_id,
            os_desktop_created=self._os_created,
            backend_kind=self.backend_kind,
            name=name,
        )

    def destroy_desktop(self, desktop_id: str) -> bool:
        with self._lock:
            self._destroy_calls += 1
            if self._destroy_calls > self._leak_after_n:
                return False
            if desktop_id in self._desktops:
                self._desktops.remove(desktop_id)
                return True
            return False

    def list_desktops(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._desktops)


def _fake_telemetry(open_handles: int) -> ResourceTelemetrySnapshot:
    return ResourceTelemetrySnapshot(
        timestamp_utc="2026-12-31T00:00:00+00:00",
        handle_count=100 + open_handles,
        rss_bytes=64 * 1024 * 1024,
        ram_used_pct=25.0,
        cpu_used_pct=10.0,
        open_desktop_handles=open_handles,
    )


def test_simulated_backend_reports_honest_non_live_status() -> None:
    backend = NoopVirtualDesktopBackend()
    result = run_live_hdesk_scaling_proof(
        4,
        backend=backend,
        telemetry_fn=_fake_telemetry,
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
    )
    assert isinstance(result, HdeskScalingProofResult)
    assert result.status == "passed_simulated"
    assert result.live_verified is False
    assert result.requested_seats == 4
    assert result.allocated_seats == 4
    assert result.released_seats == 4
    assert result.leaked_handles == 0
    assert result.backend_kind == "noop_in_memory"
    assert backend.list_desktops() == ()
    assert result.peak_telemetry.open_desktop_handles == 4
    assert result.post_teardown_telemetry.open_desktop_handles == 0


def test_partial_failure_still_tears_down_all_allocated_handles() -> None:
    backend = NoopVirtualDesktopBackend()
    result = run_live_hdesk_scaling_proof(
        5,
        backend=backend,
        telemetry_fn=_fake_telemetry,
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
        fail_after_n=2,
    )
    assert result.status == "failed"
    assert result.live_verified is False
    assert result.allocated_seats == 2
    assert result.released_seats == 2
    assert result.leaked_handles == 0
    assert result.error == "injected_failure_after_2_seats"
    assert backend.list_desktops() == ()


def test_leak_detection_catches_unreleased_handles() -> None:
    backend = _LeakyBackend(leak_after_n=1, os_created=True)
    result = run_live_hdesk_scaling_proof(
        3,
        backend=backend,
        telemetry_fn=_fake_telemetry,
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
    )
    assert result.status == "leaked"
    assert result.live_verified is False
    assert result.allocated_seats == 3
    assert result.leaked_handles == 2


def test_backpressure_stops_allocation_and_releases_admitted_seats() -> None:
    backend = NoopVirtualDesktopBackend()
    calls = {"count": 0}

    def _pressure() -> dict[str, float | int | bool]:
        calls["count"] += 1
        if calls["count"] <= 2:
            return {"ram_used_pct": 20.0, "cpu_used_pct": 10.0, "rate_limited": False}
        return {"ram_used_pct": 99.0, "cpu_used_pct": 95.0, "rate_limited": True}

    result = run_live_hdesk_scaling_proof(
        5,
        backend=backend,
        telemetry_fn=_fake_telemetry,
        pressure_provider=_pressure,
    )
    assert result.status == "backpressured"
    assert result.backpressure_triggered is True
    assert result.backpressure_reason is not None
    assert result.allocated_seats == 2
    assert result.released_seats == 2
    assert result.leaked_handles == 0
    assert backend.list_desktops() == ()


def test_allocator_wiring_hook_delegates_cleanly() -> None:
    backend = NoopVirtualDesktopBackend()
    allocator = VirtualDesktopAllocator(backend=backend, workspace="hook_test")
    result = allocator.run_hdesk_scaling_proof(
        2,
        telemetry_fn=_fake_telemetry,
        pressure_provider=lambda: {"ram_used_pct": 15.0, "cpu_used_pct": 5.0},
    )
    assert result.allocated_seats == 2
    assert result.released_seats == 2
    assert result.leaked_handles == 0
    assert result.to_dict()["status"] == "passed_simulated"


def test_windows_backend_reports_unavailable_honestly() -> None:
    backend = WindowsHiddenDesktopBackend()
    with patch.object(backend, "is_available", return_value=False):
        res = backend.create_desktop(2, "test_desk")
        assert res.os_desktop_created is False
        assert res.error == "win32_desktop_api_unavailable"
        assert backend.destroy_desktop(res.desktop_id) is False


def test_negative_requested_seats_rejected() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        run_live_hdesk_scaling_proof(-1)
