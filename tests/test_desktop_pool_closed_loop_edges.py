"""Edge and fail-closed behavioral tests for SeatPoolScheduler and ClosedLoopAgent."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.desktop_pool.seat_scheduler import SeatPoolScheduler
from fractalpus.ghost_hands.closed_loop_agent import (
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
    _extract_bbox_tuple,
    encode_png_rgb,
)
from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    MachineHeadroomSample,
    RetryAfterWindow,
)


def _make_idle_broker(tmp_path: Path, timestamp: float = 1000.0) -> CrossProjectHeadroomBroker:
    def _sampler(windows: tuple[RetryAfterWindow, ...]) -> MachineHeadroomSample:
        return MachineHeadroomSample(
            cpu_pct=20.0,
            ram_pct=30.0,
            ram_available_mb=32768.0,
            ram_total_mb=65536.0,
            source="synthetic_headroom_test",
            timestamp=timestamp,
            gpu=None,
            active_429_windows=tuple(windows),
        )

    return CrossProjectHeadroomBroker(
        state_file=tmp_path / "headroom_state.json",
        headroom_sampler=_sampler,
        clock=lambda: timestamp,
    )


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    r, g, b = rgb
    return encode_png_rgb(width, height, bytes([r, g, b]) * (width * height))


class _SeqClock:
    def __init__(self, values: list[float]) -> None:
        self._values = list(values)
        self._idx = 0

    def __call__(self) -> float:
        if self._idx < len(self._values):
            val = self._values[self._idx]
            self._idx += 1
            return val
        return self._values[-1]


# ---------------------------------------------------------------------------
# SeatPoolScheduler edge & fail-closed tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_ttl",
    [float("nan"), float("inf"), float("-inf"), 0.0, -5.0, True],
)
def test_scheduler_rejects_invalid_default_lease_ttl(bad_ttl: Any, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="default_lease_ttl_seconds"):
        SeatPoolScheduler(
            profile_root=tmp_path / "profiles",
            use_native_broker=False,
            default_lease_ttl_seconds=bad_ttl,
        )


def test_scheduler_accepts_valid_default_lease_ttl(tmp_path: Path) -> None:
    sched = SeatPoolScheduler(
        headroom_broker=_make_idle_broker(tmp_path, 1000.0),
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=lambda: 1000.0,
        default_lease_ttl_seconds=10.0,
    )
    res = sched.acquire_seat("agent-ttl", requested_desktop_index=2)
    assert res.ok is True
    assert res.admitted is True
    assert res.lease is not None
    assert res.lease.expires_at == pytest.approx(1010.0)


@pytest.mark.parametrize("bad_age", [float("nan"), float("inf"), -1.0])
def test_register_waiter_rejects_invalid_wait_age(bad_age: float, tmp_path: Path) -> None:
    sched = SeatPoolScheduler(
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=lambda: 100.0,
    )
    with pytest.raises(ValueError, match="wait_age_seconds"):
        sched.register_waiter("agent-a", wait_age_seconds=bad_age)


def test_register_waiter_non_string_and_aging_order(tmp_path: Path) -> None:
    sched = SeatPoolScheduler(
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=lambda: 500.0,
    )
    assert sched.register_waiter(12345) == 0.0  # type: ignore[arg-type]
    assert sched.register_waiter(None) == 0.0  # type: ignore[arg-type]
    assert sched.next_fair_waiter() is None

    sched.register_waiter("younger-agent", wait_age_seconds=2.0)
    sched.register_waiter("older-agent", wait_age_seconds=15.0)
    assert sched.next_fair_waiter() == "older-agent"


@pytest.mark.parametrize("bad_now", [float("nan"), float("inf")])
def test_waiter_and_metrics_raise_on_non_finite_clock(bad_now: float, tmp_path: Path) -> None:
    sched = SeatPoolScheduler(
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=lambda: bad_now,
    )
    with pytest.raises(ValueError, match="non-finite"):
        sched.next_fair_waiter()
    with pytest.raises(ValueError, match="non-finite"):
        sched.fairness_metrics()


@pytest.mark.parametrize(
    ("agent_id", "kwargs", "expected_reason"),
    [
        ("", {}, "invalid_agent_id"),
        ("agent-a", {"requested_desktop_index": 1}, "desktop_1_forbidden"),
        ("agent-a", {"requested_desktop_index": 0}, "invalid_desktop_index"),
        ("agent-a", {"requested_desktop_index": True}, "invalid_desktop_index"),
        ("agent-a", {"wait_age_seconds": float("nan")}, "invalid_wait_age"),
        ("agent-a", {"lease_ttl_seconds": -1.0}, "invalid_lease_ttl"),
        ("agent-a", {"owner_pid": 0}, "invalid_owner_pid"),
    ],
)
def test_acquire_seat_fail_closed_rejections(
    agent_id: str,
    kwargs: dict[str, Any],
    expected_reason: str,
    tmp_path: Path,
) -> None:
    sched = SeatPoolScheduler(
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=lambda: 1000.0,
    )
    res = sched.acquire_seat(agent_id, **kwargs)
    assert res.ok is False
    assert res.admitted is False
    assert res.action == "reject"
    assert res.reason == expected_reason
    assert res.lease is None


def test_acquire_seat_non_finite_clock_returns_invalid_clock(tmp_path: Path) -> None:
    # Use a separate finite idle broker so only SeatPoolScheduler's
    # acquired_at call sees math.nan (after reclaim_stale_leases and register_waiter).
    broker = _make_idle_broker(tmp_path, 1000.0)
    clock = _SeqClock([1000.0, 1000.0, math.nan])
    sched = SeatPoolScheduler(
        headroom_broker=broker,
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=clock,
    )
    res = sched.acquire_seat("agent-clock", requested_desktop_index=2)
    assert res.ok is False
    assert res.admitted is False
    assert res.action == "reject"
    assert res.reason == "invalid_clock"
    assert res.lease is None


def test_acquire_and_release_isolated_seat_happy_path(tmp_path: Path) -> None:
    sched = SeatPoolScheduler(
        headroom_broker=_make_idle_broker(tmp_path, 2000.0),
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=lambda: 2000.0,
    )
    res = sched.acquire_seat("agent-happy", requested_desktop_index=2)
    assert res.ok is True
    assert res.admitted is True
    assert res.lease is not None
    assert res.lease.desktop_index >= 2

    snap = sched.pool_snapshot()
    assert snap.active_seat_count == 1
    assert snap.active_desktop_indices == (2,)
    assert snap.active_agent_ids == ("agent-happy",)
    assert snap.desktop_1_protected is True

    rel = sched.release_seat(res.lease.seat_id)
    assert rel["ok"] is True
    assert rel["released_count"] == 1
    assert rel["active_seat_count"] == 0

    after = sched.pool_snapshot()
    assert after.active_seat_count == 0
    assert after.desktop_1_protected is True


# ---------------------------------------------------------------------------
# ClosedLoopAgent edge & fail-closed tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_retries", [True, 0, -1])
def test_closed_loop_agent_rejects_invalid_max_retries(bad_retries: Any) -> None:
    with pytest.raises(ValueError, match="max_retries"):
        ClosedLoopAgent(max_retries=bad_retries)


def test_closed_loop_agent_accepts_valid_max_retries() -> None:
    agent = ClosedLoopAgent(max_retries=2)
    assert agent.max_retries == 2


@pytest.mark.parametrize("bad_action", [{"intent": "click save"}, None])
def test_closed_loop_step_rejects_non_input_action_spec(bad_action: Any) -> None:
    agent = ClosedLoopAgent(max_retries=2)
    with pytest.raises(TypeError, match="InputActionSpec"):
        agent.step(bad_action)


@pytest.mark.parametrize(
    "bad_bbox",
    [
        (True, 10, 20, 30),
        (10, False, 20, 30),
        (float("nan"), 10, 20, 30),
        (10, float("inf"), 20, 30),
        (10, 20, float("-inf"), 30),
        {"x": True, "y": 10, "w": 20, "h": 30},
        {"x": 10, "y": float("nan"), "w": 20, "h": 30},
        {"x": 10, "y": 20, "w": float("inf"), "h": 30},
    ],
)
def test_extract_bbox_tuple_rejects_bool_and_non_finite(bad_bbox: Any) -> None:
    assert _extract_bbox_tuple(bad_bbox) is None


def test_extract_bbox_tuple_accepts_valid_sequence_and_mapping() -> None:
    assert _extract_bbox_tuple((10, 20, 30, 40)) == (10, 20, 30, 40)
    assert _extract_bbox_tuple({"x": 5, "y": 6, "w": 70, "h": 80}) == (5, 6, 70, 80)


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"bbox_px": (1, 2, 10, 10), "cost_usd": float("nan"), "confidence": 0.9},
        {"bbox_px": (1, 2, 10, 10), "cost_usd": float("inf"), "confidence": 0.9},
        {"bbox_px": (1, 2, 10, 10), "cost_usd": -0.01, "confidence": 0.9},
        {"bbox_px": (1, 2, 10, 10), "cost_usd": 0.001, "confidence": float("nan")},
        {"bbox_px": (1, 2, 10, 10), "cost_usd": 0.001, "confidence": float("inf")},
        {"bbox_px": (1, 2, 10, 10), "cost_usd": 0.001, "confidence": -0.5},
    ],
)
def test_ground_gear_1_and_2_fail_closed_on_invalid_metrics(bad_payload: dict[str, Any]) -> None:
    obs = ObservationFrame(
        window_title="Editor",
        frame_png=_solid_png(16, 16, (10, 10, 10)),
    )
    action = InputActionSpec(intent="Click Export Button", action_type="click")

    agent_g1 = ClosedLoopAgent(jev_vision_fn=lambda _png, _intent, _obs: bad_payload)
    res_g1 = agent_g1._ground_gear_1(action, obs)
    assert res_g1[0] == "none"
    assert res_g1[1] is None
    assert res_g1[2] == 0.0
    assert res_g1[3] == "local_zero_cost"
    assert res_g1[4] is None

    agent_g2 = ClosedLoopAgent(vlm_planner_fn=lambda _png, _intent, _obs: bad_payload)
    res_g2 = agent_g2._ground_gear_2(action, obs)
    assert res_g2[0] == "none"
    assert res_g2[1] is None
    assert res_g2[2] == 0.0
    assert res_g2[3] == "local_zero_cost"
    assert res_g2[4] is None


def test_gear_0_uia_step_happy_path_with_real_pixel_delta() -> None:
    before_png = _solid_png(16, 16, (20, 20, 20))
    after_png = _solid_png(16, 16, (200, 200, 200))
    before_obs = ObservationFrame(
        window_title="Workspace",
        frame_png=before_png,
        uia_elements=({"name": "Export Report", "bbox_px": (2, 2, 10, 6)},),
    )
    after_obs = ObservationFrame(
        window_title="Workspace",
        frame_png=after_png,
    )
    dispatched: list[dict[str, Any]] = []
    agent = ClosedLoopAgent(
        actuator=lambda _action, target: (dispatched.append(target) or {"ok": True}),
        max_retries=2,
        popup_recovery_enabled=False,
    )
    res = agent.step(
        InputActionSpec(intent="Export Report", action_type="click"),
        observation=before_obs,
        post_observation=after_obs,
    )
    assert res.success is True
    assert res.dispatched is True
    assert res.gear == 0
    assert res.grounding_source == "uia"
    assert res.delta is not None
    assert res.delta.verified is True
    assert res.delta.method == "pixel_diff"
    assert res.delta.pixel_delta_ratio > 0.0
    assert len(dispatched) == 1
