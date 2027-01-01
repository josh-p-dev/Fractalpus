"""Parity tests for Pure-Blood S0 autopilot fast-tick pressure digest."""

from __future__ import annotations

import math

import pytest

from fractalpus.autopilot.native_tick_bridge import (
    FALLBACK_BACKEND,
    compute_pressure_digest_python,
    run_native_pressure_digest,
)


def _sample_payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "heartbeat_elapsed_ms": 10.0,
        "heartbeat_budget_ms": 100.0,
        "active_lanes": 4,
        "stalled_lanes": 0,
        "free_gb": 50.0,
        "min_free_gb": 10.0,
        "total_worktrees": 10,
        "prune_candidates": 0,
        "dirty_worktrees": 0,
        "consecutive_failures": 0,
        "failure_threshold": 3,
    }
    base.update(overrides)
    return base


def test_pressure_digest_nominal_band() -> None:
    res = compute_pressure_digest_python(_sample_payload())
    assert res["ok"] is True
    assert res["backend"] == FALLBACK_BACKEND
    assert res["tick"] == "pressure_digest"
    assert res["pressure_band"] == "nominal"
    assert res["recommended_action"] == "steady"
    assert res["digest"] == "pd-v1:nominal:1000:0:0:0:350"


def test_pressure_digest_elevated_band_prune_worktrees() -> None:
    res = compute_pressure_digest_python(
        _sample_payload(heartbeat_elapsed_ms=80.0, free_gb=10.0, prune_candidates=6)
    )
    assert res["ok"] is True
    assert res["pressure_band"] == "elevated"
    assert res["recommended_action"] == "prune_worktrees"
    assert res["digest"].startswith("pd-v1:elevated:")


def test_pressure_digest_critical_band_emergency_pause() -> None:
    res = compute_pressure_digest_python(
        _sample_payload(
            heartbeat_elapsed_ms=120.0,
            stalled_lanes=3,
            free_gb=2.0,
            prune_candidates=5,
            dirty_worktrees=2,
            consecutive_failures=1,
        )
    )
    assert res["ok"] is True
    assert res["pressure_band"] == "critical"
    assert res["recommended_action"] == "emergency_pause"
    assert res["digest"].startswith("pd-v1:critical:")


@pytest.mark.parametrize(
    "bad_override",
    [
        {"heartbeat_elapsed_ms": -1.0},
        {"free_gb": float("nan")},
        {"min_free_gb": float("inf")},
        {"active_lanes": -1},
        {"stalled_lanes": True},
    ],
)
def test_pressure_digest_rejects_invalid_metrics(bad_override: dict[str, object]) -> None:
    res = compute_pressure_digest_python(_sample_payload(**bad_override))
    assert res["ok"] is False
    assert res["error"] == "invalid_metric"
    assert res["digest"] == "pd-v1:invalid"


def test_run_native_pressure_digest_fallback_honesty() -> None:
    res = run_native_pressure_digest(_sample_payload(), prefer_native=False)
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["backend"] == FALLBACK_BACKEND
    assert res["fallback_reason"] == "prefer_native_disabled"
    assert res["digest"] == "pd-v1:nominal:1000:0:0:0:350"
    assert math.isfinite(res["composite_score"])
