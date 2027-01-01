"""Behavioral tests for live HDESK zero-focus-steal & popup-immunity soak (AD-3)."""

from __future__ import annotations

import threading

import pytest

from fractalpus.desktop_pool.live_hdesk_scaling_proof import (
    ResourceTelemetrySnapshot,
    run_live_hdesk_scaling_proof,
)
from fractalpus.desktop_pool.popup_focus_immunity_soak import (
    DesktopWindowSnapshot,
    FocusProbeSnapshot,
    PopupFocusImmunitySoakResult,
    run_popup_focus_immunity_soak,
)
from fractalpus.desktop_pool.virtual_desktop_allocator import (
    DesktopBackendResult,
    NoopVirtualDesktopBackend,
)


class _SimulatedOsCreatedBackend:
    """Test backend that simulates OS desktop creation for honesty-ladder tests."""

    backend_kind = "simulated_os_hdesk"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._desktops: list[str] = []

    def create_desktop(self, desktop_index: int, name: str) -> DesktopBackendResult:
        desktop_id = f"sim-hdesk-{desktop_index}"
        with self._lock:
            self._desktops.append(desktop_id)
        return DesktopBackendResult(
            desktop_id=desktop_id,
            os_desktop_created=True,
            backend_kind=self.backend_kind,
            name=name,
        )

    def destroy_desktop(self, desktop_id: str) -> bool:
        with self._lock:
            if desktop_id in self._desktops:
                self._desktops.remove(desktop_id)
                return True
            return False

    def list_desktops(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._desktops)


def _fake_telemetry(open_handles: int) -> ResourceTelemetrySnapshot:
    return ResourceTelemetrySnapshot(
        timestamp_utc="2027-01-01T00:00:00+00:00",
        handle_count=100 + open_handles,
        rss_bytes=64 * 1024 * 1024,
        ram_used_pct=20.0,
        cpu_used_pct=10.0,
        open_desktop_handles=open_handles,
    )


def _stable_probe(*, live_probe: bool = False) -> FocusProbeSnapshot:
    return FocusProbeSnapshot(
        timestamp_utc="2027-01-01T00:00:00+00:00",
        foreground_hwnd=1001,
        foreground_title="User Editor",
        desktop_id="desktop-1",
        visible_popups=(),
        live_probe=live_probe,
    )


def test_clean_simulated_soak_passes_honestly() -> None:
    backend = NoopVirtualDesktopBackend()
    workloads: list[tuple[str, str]] = []

    result = run_popup_focus_immunity_soak(
        4,
        backend=backend,
        focus_probe_fn=lambda: _stable_probe(live_probe=False),
        seat_workload_fn=lambda seat_id, desktop_id: workloads.append((seat_id, desktop_id)),
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
    )

    assert isinstance(result, PopupFocusImmunitySoakResult)
    assert result.status == "passed_simulated"
    assert result.unit_verified is True
    assert result.live_verified is False
    assert result.requested_seats == 4
    assert result.allocated_seats == 4
    assert result.released_seats == 4
    assert result.leaked_handles == 0
    assert result.focus_steals == 0
    assert result.stray_popups == 0
    assert result.violations == ()
    assert result.probe_samples == 6  # baseline + 4 seats + post-teardown
    assert len(workloads) == 4
    assert backend.list_desktops() == ()
    assert result.to_dict()["status"] == "passed_simulated"


def test_focus_steal_injection_fails_closed() -> None:
    backend = NoopVirtualDesktopBackend()
    call_count = {"n": 0}

    def _probe() -> FocusProbeSnapshot:
        call_count["n"] += 1
        if call_count["n"] == 3:
            return FocusProbeSnapshot(
                timestamp_utc="2027-01-01T00:00:01+00:00",
                foreground_hwnd=9999,
                foreground_title="Rogue Agent Window",
                desktop_id="desktop-1",
                visible_popups=(),
                live_probe=True,
            )
        return _stable_probe(live_probe=True)

    result = run_popup_focus_immunity_soak(
        3,
        backend=backend,
        focus_probe_fn=_probe,
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
    )

    assert result.status == "failed_focus_steal"
    assert result.focus_steals == 1
    assert result.stray_popups == 0
    assert result.unit_verified is False
    assert result.live_verified is False
    assert result.leaked_handles == 0
    assert len(result.violations) == 1
    assert result.violations[0].kind == "focus_steal"
    assert result.violations[0].hwnd == 9999
    assert backend.list_desktops() == ()


def test_stray_popup_injection_fails_closed() -> None:
    backend = NoopVirtualDesktopBackend()
    call_count = {"n": 0}

    def _probe() -> FocusProbeSnapshot:
        call_count["n"] += 1
        popups: tuple[DesktopWindowSnapshot, ...] = ()
        if call_count["n"] == 2:
            popups = (
                DesktopWindowSnapshot(
                    hwnd=4040,
                    title="Unexpected Dialog",
                    class_name="#32770",
                    desktop_id="desktop-1",
                    is_popup=True,
                    is_visible=True,
                    pid=4242,
                ),
            )
        return FocusProbeSnapshot(
            timestamp_utc="2027-01-01T00:00:02+00:00",
            foreground_hwnd=1001,
            foreground_title="User Editor",
            desktop_id="desktop-1",
            visible_popups=popups,
            live_probe=True,
        )

    result = run_popup_focus_immunity_soak(
        3,
        backend=backend,
        focus_probe_fn=_probe,
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
    )

    assert result.status == "failed_stray_popup"
    assert result.focus_steals == 0
    assert result.stray_popups == 1
    assert result.unit_verified is False
    assert result.live_verified is False
    assert result.leaked_handles == 0
    assert result.violations[0].kind == "stray_popup"
    assert result.violations[0].hwnd == 4040


def test_both_focus_steal_and_stray_popup_fails_closed() -> None:
    backend = NoopVirtualDesktopBackend()
    call_count = {"n": 0}

    def _probe() -> FocusProbeSnapshot:
        call_count["n"] += 1
        if call_count["n"] == 2:
            return FocusProbeSnapshot(
                timestamp_utc="2027-01-01T00:00:03+00:00",
                foreground_hwnd=7777,
                foreground_title="Stolen Focus",
                desktop_id="desktop-1",
                visible_popups=(
                    DesktopWindowSnapshot(
                        hwnd=8888,
                        title="Stray Popup",
                        class_name="#32770",
                        desktop_id="desktop-1",
                        is_popup=True,
                        is_visible=True,
                    ),
                ),
                live_probe=True,
            )
        return _stable_probe(live_probe=True)

    result = run_popup_focus_immunity_soak(
        2,
        backend=backend,
        focus_probe_fn=_probe,
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
    )

    assert result.status == "failed_both"
    assert result.focus_steals == 1
    assert result.stray_popups == 1
    assert result.unit_verified is False
    assert result.live_verified is False
    assert result.leaked_handles == 0


def test_preexisting_baseline_popup_is_not_flagged() -> None:
    backend = NoopVirtualDesktopBackend()
    baseline_popup = DesktopWindowSnapshot(
        hwnd=5050,
        title="Existing Tray Tooltip",
        class_name="tooltips_class32",
        desktop_id="desktop-1",
        is_popup=True,
        is_visible=True,
    )

    def _probe() -> FocusProbeSnapshot:
        return FocusProbeSnapshot(
            timestamp_utc="2027-01-01T00:00:04+00:00",
            foreground_hwnd=1001,
            foreground_title="User Editor",
            desktop_id="desktop-1",
            visible_popups=(baseline_popup,),
            live_probe=False,
        )

    result = run_popup_focus_immunity_soak(
        3,
        backend=backend,
        focus_probe_fn=_probe,
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
    )

    assert result.status == "passed_simulated"
    assert result.stray_popups == 0
    assert result.focus_steals == 0
    assert result.unit_verified is True


def test_exception_mid_soak_tears_down_all_handles() -> None:
    backend = NoopVirtualDesktopBackend()
    result = run_popup_focus_immunity_soak(
        5,
        backend=backend,
        focus_probe_fn=lambda: _stable_probe(live_probe=False),
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
        fail_after_n=2,
    )

    assert result.status == "failed"
    assert result.allocated_seats == 2
    assert result.released_seats == 2
    assert result.leaked_handles == 0
    assert result.unit_verified is False
    assert result.live_verified is False
    assert result.error == "injected_failure_after_2_seats"
    assert backend.list_desktops() == ()


def test_honesty_ladder_live_verified_requires_both_os_desktop_and_live_probe() -> None:
    # OS desktop created + live_probe=False => live_verified MUST be False
    os_backend = _SimulatedOsCreatedBackend()
    non_live_probe_result = run_popup_focus_immunity_soak(
        2,
        backend=os_backend,
        focus_probe_fn=lambda: _stable_probe(live_probe=False),
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
    )
    assert non_live_probe_result.status == "passed_simulated"
    assert non_live_probe_result.unit_verified is True
    assert non_live_probe_result.live_verified is False

    # OS desktop created + live_probe=True => live_verified is True
    live_result = run_popup_focus_immunity_soak(
        2,
        backend=os_backend,
        focus_probe_fn=lambda: _stable_probe(live_probe=True),
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
    )
    assert live_result.status == "passed_live"
    assert live_result.unit_verified is True
    assert live_result.live_verified is True
    assert live_result.leaked_handles == 0


def test_live_hdesk_scaling_proof_wiring_clean_and_fail_closed() -> None:
    backend = NoopVirtualDesktopBackend()
    clean = run_live_hdesk_scaling_proof(
        3,
        backend=backend,
        telemetry_fn=_fake_telemetry,
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
        verify_focus_immunity=True,
        focus_probe_fn=lambda: _stable_probe(live_probe=False),
    )
    assert clean.status == "passed_simulated"
    assert clean.focus_immunity_result is not None
    assert clean.focus_immunity_result.unit_verified is True
    assert clean.focus_immunity_result.focus_steals == 0
    assert clean.to_dict()["focus_immunity_result"]["status"] == "passed_simulated"

    # Now inject a focus steal through the wired proof runner
    calls = {"n": 0}

    def _stealing_probe() -> FocusProbeSnapshot:
        calls["n"] += 1
        if calls["n"] == 2:
            return FocusProbeSnapshot(
                timestamp_utc="2027-01-01T00:00:05+00:00",
                foreground_hwnd=6543,
                foreground_title="Hijacked",
                desktop_id="desktop-1",
                visible_popups=(),
                live_probe=True,
            )
        return _stable_probe(live_probe=True)

    failed = run_live_hdesk_scaling_proof(
        2,
        backend=backend,
        telemetry_fn=_fake_telemetry,
        pressure_provider=lambda: {"ram_used_pct": 20.0, "cpu_used_pct": 10.0},
        verify_focus_immunity=True,
        focus_probe_fn=_stealing_probe,
    )
    assert failed.status == "failed_focus_steal"
    assert failed.live_verified is False
    assert failed.focus_immunity_result is not None
    assert failed.focus_immunity_result.focus_steals == 1
    assert failed.leaked_handles == 0


def test_negative_requested_seats_rejected() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        run_popup_focus_immunity_soak(-1)
