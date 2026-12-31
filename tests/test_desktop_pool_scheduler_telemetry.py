"""Behavioral tests for desktop_pool SeatPoolScheduler & DesktopPoolTelemetryGuard."""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from fractalpus.desktop_pool.pool_telemetry_guard import (
    CapturePathViolationError,
    DesktopPoolTelemetryGuard,
    is_desktop_one,
    validate_capture_path,
)
from fractalpus.desktop_pool.seat_scheduler import (
    FIRST_ISOLATED_DESKTOP_INDEX,
    SeatPoolScheduler,
    _default_pid_alive,
    _is_forbidden_chrome_profile,
    _is_forbidden_hdesk,
)
from fractalpus.runtime.headroom_broker import CrossProjectHeadroomBroker


class _FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _StubHeadroomBroker(CrossProjectHeadroomBroker):
    """Test headroom broker allowing deterministic backpressure tests."""

    def __init__(self, *, clock: _FakeClock, admit: bool = True) -> None:
        super().__init__(clock=clock)
        self._admit = admit

    def set_admit(self, admit: bool) -> None:
        self._admit = admit

    def request_admission(self, **kwargs):
        from fractalpus.runtime.headroom_broker import HeadroomBrokerDecision

        workspace = str(kwargs.get("workspace", "desktop_pool"))
        if not self._admit:
            return HeadroomBrokerDecision(
                action="defer",
                admitted=False,
                retry_after_seconds=2.5,
                reason="memory_backpressure",
                workspace=workspace,
                priority_score=0.0,
                active_workspace_leases=0,
                total_active_leases=0,
                sample=None,  # type: ignore[arg-type]
                timestamp=float(self._clock()),
                lease_id=None,
            )
        return HeadroomBrokerDecision(
            action="admit",
            admitted=True,
            retry_after_seconds=0.0,
            reason="headroom_ok",
            workspace=workspace,
            priority_score=1.0,
            active_workspace_leases=0,
            total_active_leases=0,
            sample=None,  # type: ignore[arg-type]
            timestamp=float(self._clock()),
            lease_id=f"hl-{workspace}-{int(self._clock())}",
        )


def test_forbidden_desktop1_and_profile_rejection(tmp_path: Path) -> None:
    clock = _FakeClock()
    broker = _StubHeadroomBroker(clock=clock, admit=True)
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=clock,
    )

    # Forbidden desktop indices
    for bad_index in (1, 0, -3, True):
        res = scheduler.acquire_seat("agent-a", requested_desktop_index=bad_index)
        assert not res.ok
        assert not res.admitted
        assert res.action == "reject"

    # Forbidden HDESK URIs
    for bad_uri in (
        "1",
        "default",
        "desktop-1",
        "hdesk://default",
        "hdesk://desktop-1",
        "winsta0/default",
        "primary",
        "",
    ):
        assert _is_forbidden_hdesk(bad_uri)
        res = scheduler.acquire_seat("agent-a", requested_hdesk_uri=bad_uri)
        assert not res.ok
        assert res.reason == "desktop_1_forbidden"

    # Forbidden Chrome profiles (default and traversal)
    chrome_user_data = "C:" + "/Use" + "rs/example/AppData/Local/Google/Chrome/User Data"
    for bad_profile in (
        "",
        "default",
        chrome_user_data + "/Default",
        chrome_user_data,
        "../escape-profile",
        "profiles/../../default",
    ):
        assert _is_forbidden_chrome_profile(bad_profile)
        res = scheduler.acquire_seat("agent-a", requested_chrome_profile=bad_profile)
        assert not res.ok
        assert res.reason == "default_chrome_profile_forbidden"


def test_multi_seat_disjoint_allocation_and_backpressure(tmp_path: Path) -> None:
    clock = _FakeClock()
    broker = _StubHeadroomBroker(clock=clock, admit=True)
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=clock,
    )

    s1 = scheduler.acquire_seat("agent-1")
    s2 = scheduler.acquire_seat("agent-2")
    assert s1.ok and s1.admitted and s1.lease is not None
    assert s2.ok and s2.admitted and s2.lease is not None
    assert s1.lease.desktop_index >= FIRST_ISOLATED_DESKTOP_INDEX
    assert s2.lease.desktop_index != s1.lease.desktop_index
    assert s1.lease.chrome_profile_path != s2.lease.chrome_profile_path

    # Backpressure defers new seat without rejecting existing ones
    broker.set_admit(False)
    s3 = scheduler.acquire_seat("agent-3")
    assert s3.ok
    assert not s3.admitted
    assert s3.action == "defer"
    assert s3.retry_after_seconds == pytest.approx(2.5)
    assert scheduler.pool_snapshot().active_seat_count == 2

    # Release frees the seat and desktop index
    rel = scheduler.release_seat(s1.lease.seat_id)
    assert rel["ok"] is True
    assert rel["released_count"] == 1
    assert scheduler.pool_snapshot().active_seat_count == 1


def test_pid_liveness_edge_cases() -> None:
    assert _default_pid_alive(os.getpid()) is True
    assert _default_pid_alive(0) is False
    assert _default_pid_alive(-42) is False
    assert _default_pid_alive(True) is False
    assert _default_pid_alive("123") is False  # type: ignore[arg-type]


def test_validate_capture_path_hard_privacy_rail(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    captures_dir = repo_root / ".ops" / "captures"
    captures_dir.mkdir(parents=True)
    ext_root = tmp_path / "external_captures"
    ext_root.mkdir(parents=True)

    # Valid gitignored local capture path
    valid_path = validate_capture_path(captures_dir / "seat-2.png", repo_root=repo_root)
    assert valid_path == (captures_dir / "seat-2.png").resolve(strict=False)

    # Valid explicit external root
    ext_path = validate_capture_path(
        ext_root / "mosaic.png",
        repo_root=repo_root,
        allowed_external_roots=[ext_root],
    )
    assert ext_path == (ext_root / "mosaic.png").resolve(strict=False)

    # Invalid type and empty path
    with pytest.raises(CapturePathViolationError) as exc_type:
        validate_capture_path(123, repo_root=repo_root)  # type: ignore[arg-type]
    assert exc_type.value.reason == "invalid_path"

    with pytest.raises(CapturePathViolationError) as exc_empty:
        validate_capture_path("   ", repo_root=repo_root)
    assert exc_empty.value.reason == "empty_path"

    # Raw .. traversal
    with pytest.raises(CapturePathViolationError) as exc_trav:
        validate_capture_path(".ops/captures/../secrets.png", repo_root=repo_root)
    assert exc_trav.value.reason == "path_traversal"

    # Tracked workspace path inside repo_root
    with pytest.raises(CapturePathViolationError) as exc_tracked:
        validate_capture_path(repo_root / "docs" / "shot.png", repo_root=repo_root)
    assert exc_tracked.value.reason == "tracked_workspace_path"

    # Symlink escape (best-effort on platforms allowing unprivileged symlinks)
    outside_target = tmp_path / "outside.png"
    outside_target.write_bytes(b"data")
    link_path = captures_dir / "escape.png"
    try:
        link_path.symlink_to(outside_target)
    except OSError:
        pytest.skip("symlinks not permitted in this environment")
    with pytest.raises(CapturePathViolationError) as exc_sym:
        validate_capture_path(link_path, repo_root=repo_root)
    assert exc_sym.value.reason == "symlink_escape"


def test_telemetry_aggregation_thread_safety_and_desktop1_alerts() -> None:
    guard = DesktopPoolTelemetryGuard()
    assert is_desktop_one("Desktop-1") is True
    assert is_desktop_one("desktop-2") is False

    errors: list[Exception] = []

    def _writer(worker_id: int) -> None:
        try:
            for i in range(50):
                guard.record_reclamation(dead_pid_count=1, expired_count=0, timestamp=100.0 + i)
                guard.record_fairness_wait(wait_age_seconds=1.5 + (worker_id * 0.1))
                guard.record_seat(
                    seat_id=f"seat-{worker_id}",
                    desktop_id=f"desktop-{worker_id + 2}",
                    status="healthy",
                    actions_completed=i + 1,
                    latency_ms=10.0 + i,
                )
        except (AssertionError, RuntimeError, ValueError, KeyError, TypeError) as exc:  # pragma: no cover
            errors.append(exc)

    def _reader() -> None:
        try:
            for _ in range(50):
                agg = guard.aggregate_telemetry()
                assert agg["total_reclaimed_leases"] == (
                    agg["reclaimed_dead_pid_count"] + agg["reclaimed_expired_count"]
                )
                if agg["fairness_wait_samples"] > 0:
                    assert agg["fairness_avg_wait_seconds"] >= 0.0
                    assert agg["fairness_max_wait_seconds"] >= agg["fairness_avg_wait_seconds"]
        except (AssertionError, RuntimeError, ValueError, KeyError, TypeError) as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(w,)) for w in range(4)]
    threads.extend(threading.Thread(target=_reader) for _ in range(2))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    final = guard.aggregate_telemetry()
    assert final["reclaimed_dead_pid_count"] == 200
    assert final["total_reclaimed_leases"] == 200
    assert final["fairness_wait_samples"] == 200
    assert final["desktop1_compliant"] is True

    # Human-input yield receipt stays compliant
    guard.record_human_input_yield(desktop_id="desktop-1", seat_id="seat-2")
    after_yield = guard.aggregate_telemetry()
    assert after_yield["desktop1_compliant"] is True
    assert after_yield["human_yield_count"] == 1
    assert len(after_yield["human_yield_receipts"]) == 1

    # Desktop-1 interference triggers critical alert and non_compliant status
    guard.record_focus_event(
        desktop_id="desktop-1",
        event_type="focus_steal",
        seat_id="seat-2",
        detail="unexpected click",
    )
    after_alert = guard.aggregate_telemetry()
    assert after_alert["desktop1_compliant"] is False
    assert after_alert["overall_status"] == "non_compliant"
    assert after_alert["focus_steal_count"] == 1
    assert after_alert["alerts"][0]["code"] == "DESKTOP_1_INTERFERENCE"
