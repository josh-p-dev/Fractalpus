"""Tests for FR-2 #9014 Cross-OS Adaptive Daemon RSS-Leak Watchdog."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.heartbeat_quorum_guard import evaluate_heartbeat_quorum
from fractalpus.autopilot.rss_leak_watchdog import (
    RSSSample,
    RSSWatchdogVerdict,
    detect_total_host_ram_bytes,
    evaluate_rss_leak_watchdog,
)

_GIB = 1024**3
_BASE_TIME = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _ts(offset_seconds: float) -> str:
    return (_BASE_TIME + timedelta(seconds=offset_seconds)).isoformat().replace(
        "+00:00", "Z"
    )


def _sample(offset_seconds: float, rss_bytes: int, **kwargs: Any) -> RSSSample:
    return RSSSample(
        observed_utc=_ts(offset_seconds),
        rss_bytes=rss_bytes,
        **kwargs,
    )


def _healthy_quorum_heartbeats() -> list[dict[str, Any]]:
    now_iso = _ts(60)
    return [
        {
            "supervisor_id": "sup-a",
            "epoch": 3,
            "fencing_token": 10,
            "observed_utc": now_iso,
            "is_primary": True,
            "role": "primary",
        },
        {
            "supervisor_id": "sup-b",
            "epoch": 3,
            "fencing_token": 10,
            "observed_utc": now_iso,
            "is_primary": False,
            "role": "witness",
        },
        {
            "supervisor_id": "sup-c",
            "epoch": 3,
            "fencing_token": 10,
            "observed_utc": now_iso,
            "is_primary": False,
            "role": "witness",
        },
    ]


def test_steady_flat_rss_is_healthy() -> None:
    samples = [_sample(t * 10, 100 * 1024**2) for t in range(5)]
    verdict = evaluate_rss_leak_watchdog(samples, total_host_ram_bytes=4 * _GIB)
    assert verdict.leak_detected is False
    assert verdict.action == "healthy"
    assert verdict.monotonic_streak == 0
    assert verdict.slope_bytes_per_second == pytest.approx(0.0)
    assert verdict.reason == "bounded_or_sawtooth_rss"


def test_sawtooth_gc_reclaimed_rss_resets_streak() -> None:
    mib = 1024**2
    values = [100 * mib, 140 * mib, 180 * mib, 110 * mib, 150 * mib]
    samples = [_sample(t * 10, v) for t, v in enumerate(values)]
    verdict = evaluate_rss_leak_watchdog(samples, total_host_ram_bytes=1 * _GIB)
    assert verdict.leak_detected is False
    assert verdict.action == "healthy"
    assert verdict.monotonic_streak == 1


def test_sustained_monotonic_growth_triggers_rotate_daemon() -> None:
    mib = 1024**2
    step = 20 * mib
    samples = [_sample(t * 10, (100 + t * 20) * mib) for t in range(5)]
    host_ram = 1 * _GIB
    verdict = evaluate_rss_leak_watchdog(samples, total_host_ram_bytes=host_ram)
    assert verdict.leak_detected is True
    assert verdict.action == "rotate_daemon"
    assert verdict.monotonic_streak == 4
    assert verdict.slope_bytes_per_second == pytest.approx(step / 10.0)
    assert verdict.host_ram_ratio == pytest.approx((180 * mib) / host_ram)
    assert verdict.headroom_ratio == pytest.approx(1.0 - (180 * mib) / host_ram)
    assert verdict.host_ram_ratio_delta == pytest.approx((80 * mib) / host_ram)
    assert verdict.reason == "sustained_monotonic_rss_growth"


def test_host_ram_proportional_scaling() -> None:
    mib = 1024**2
    samples = [_sample(t * 10, (100 + t * 20) * mib) for t in range(5)]
    small_host = evaluate_rss_leak_watchdog(samples, total_host_ram_bytes=1 * _GIB)
    large_host = evaluate_rss_leak_watchdog(samples, total_host_ram_bytes=64 * _GIB)
    assert small_host.leak_detected is True
    assert small_host.action == "rotate_daemon"
    assert large_host.leak_detected is False
    assert large_host.action == "observe"
    assert large_host.reason == "monotonic_growth_within_headroom"


@pytest.mark.parametrize("count", [0, 1])
def test_insufficient_samples_observe(count: int) -> None:
    samples = [_sample(0, 50 * 1024**2)] if count == 1 else []
    verdict = evaluate_rss_leak_watchdog(samples, total_host_ram_bytes=4 * _GIB)
    assert verdict.leak_detected is False
    assert verdict.action == "observe"
    assert verdict.sample_count == count
    assert verdict.reason == "insufficient_samples"


def test_unsorted_input_timestamps_are_sorted() -> None:
    mib = 1024**2
    samples = [
        _sample(40, 180 * mib),
        _sample(10, 120 * mib),
        _sample(30, 160 * mib),
        _sample(0, 100 * mib),
        _sample(20, 140 * mib),
    ]
    verdict = evaluate_rss_leak_watchdog(samples, total_host_ram_bytes=1 * _GIB)
    assert verdict.leak_detected is True
    assert verdict.action == "rotate_daemon"
    assert verdict.monotonic_streak == 4
    assert verdict.slope_bytes_per_second == pytest.approx((20 * mib) / 10.0)


@pytest.mark.parametrize("bad_rss", [True, False, -1, 1.5, float("nan"), float("inf")])
def test_rejects_invalid_rss_bytes(bad_rss: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        RSSSample(observed_utc=_ts(0), rss_bytes=bad_rss)


@pytest.mark.parametrize("bad_ram", [True, False, 0, -100])
def test_rejects_invalid_total_host_ram_bytes(bad_ram: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        RSSSample(observed_utc=_ts(0), rss_bytes=1024, total_host_ram_bytes=bad_ram)


@pytest.mark.parametrize("bad_pid", [True, False, 0, -5])
def test_rejects_invalid_pid(bad_pid: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        RSSSample(observed_utc=_ts(0), rss_bytes=1024, pid=bad_pid)


@pytest.mark.parametrize(
    "bad_ts",
    [
        datetime(2026, 6, 1, 12, 0, 0),  # naive datetime
        "2026-06-01T12:00:00",  # naive ISO string
        "   ",
        "",
    ],
)
def test_rejects_invalid_timestamps(bad_ts: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        RSSSample(observed_utc=bad_ts, rss_bytes=1024)


def test_rejects_invalid_mapping_type() -> None:
    with pytest.raises(TypeError):
        RSSSample.from_mapping("not-a-mapping")  # type: ignore[arg-type]


def test_round_trip_serialization() -> None:
    sample = _sample(
        10,
        128 * 1024**2,
        total_host_ram_bytes=4 * _GIB,
        pid=4321,
        daemon_name="autopilot",
    )
    assert RSSSample.from_mapping(sample.to_dict()) == sample

    verdict = evaluate_rss_leak_watchdog(
        [_sample(t * 10, (100 + t * 20) * 1024**2) for t in range(5)],
        total_host_ram_bytes=1 * _GIB,
    )
    assert RSSWatchdogVerdict.from_mapping(verdict.to_dict()) == verdict


def test_detect_total_host_ram_bytes_positive() -> None:
    total = detect_total_host_ram_bytes()
    assert isinstance(total, int)
    assert total > 0


def test_heartbeat_quorum_backward_compat_when_rss_samples_none() -> None:
    decision = evaluate_heartbeat_quorum(
        _healthy_quorum_heartbeats(),
        now_utc=_ts(60),
    )
    assert decision.granted is True
    assert decision.reason == "quorum_granted"
    assert "rss_watchdog" not in decision.receipt


def test_heartbeat_quorum_with_healthy_rss_samples() -> None:
    samples = [_sample(t * 10, 100 * 1024**2) for t in range(5)]
    decision = evaluate_heartbeat_quorum(
        _healthy_quorum_heartbeats(),
        now_utc=_ts(60),
        rss_samples=samples,
        total_host_ram_bytes=4 * _GIB,
    )
    assert decision.granted is True
    assert decision.reason == "quorum_granted"
    assert decision.receipt["rss_watchdog"]["action"] == "healthy"


def test_heartbeat_quorum_fails_closed_on_rss_leak() -> None:
    mib = 1024**2
    samples = [_sample(t * 10, (100 + t * 20) * mib) for t in range(5)]
    decision = evaluate_heartbeat_quorum(
        _healthy_quorum_heartbeats(),
        now_utc=_ts(60),
        rss_samples=samples,
        total_host_ram_bytes=1 * _GIB,
    )
    assert decision.granted is False
    assert decision.reason == "rss_leak_rotation_required"
    assert decision.quorum_reached is True
    assert decision.winning_primary_id == "sup-a"
    assert decision.receipt["rss_watchdog"]["action"] == "rotate_daemon"


def test_heartbeat_quorum_fails_closed_on_malformed_rss_samples() -> None:
    decision = evaluate_heartbeat_quorum(
        _healthy_quorum_heartbeats(),
        now_utc=_ts(60),
        rss_samples=[{"observed_utc": _ts(0), "rss_bytes": True}],
        total_host_ram_bytes=1 * _GIB,
    )
    assert decision.granted is False
    assert decision.reason == "invalid_rss_samples"


def test_zero_eta_fields_in_verdict() -> None:
    verdict = evaluate_rss_leak_watchdog(
        [_sample(t * 10, (100 + t * 20) * 1024**2) for t in range(5)],
        total_host_ram_bytes=1 * _GIB,
    )
    payload = verdict.to_dict()
    for key, value in payload.items():
        assert "eta" not in key.lower()
        if isinstance(value, str):
            assert "eta" not in value.lower()


def test_no_utf8_bom_in_owned_files() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    for rel in (
        "fractalpus/autopilot/rss_leak_watchdog.py",
        "fractalpus/autopilot/heartbeat_quorum_guard.py",
        "tests/test_fr2_rss_leak_watchdog.py",
    ):
        raw = (repo_root / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {rel}"
