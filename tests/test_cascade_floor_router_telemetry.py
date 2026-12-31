"""Behavioral tests for cascade floor router and telemetry hardening."""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cascade.s2_floor_router import (
    DEFAULT_RETRY_AFTER_FALLBACK_SECONDS,
    ProviderCooldownTracker,
    TierHysteresisController,
    _build_fallback_tiers,
    route_s2_floor,
)
from fractalpus.cascade.telemetry import (
    CASCADE_TIERS,
    _summarize_latencies,
    build_bounded_telemetry_snapshot,
    collect_cascade_telemetry,
    compute_pareto_frontier,
    validate_cascade_tier,
)


def test_validate_cascade_tier_accepts_known_and_rejects_invalid() -> None:
    for tier in CASCADE_TIERS:
        assert validate_cascade_tier(tier) == tier

    for bad in ("", "unknown", "s0_unknown", "S0_BLOOD", "s1_jev ", None, 123, ["s0_blood"]):
        with pytest.raises(ValueError, match="Unsupported cascade tier"):
            validate_cascade_tier(bad)  # type: ignore[arg-type]


def test_build_fallback_tiers_strips_banned_and_fails_closed() -> None:
    tiers = _build_fallback_tiers(
        "vendor/allowed-primary:floor",
        extra=[
            "vendor/banned-alpha:floor",
            "vendor/allowed-secondary:floor",
            "vendor/allowed-primary:floor",
            "vendor/BANNED-BETA:floor",
        ],
        banned_substrings=("banned",),
    )
    assert tiers == ("vendor/allowed-primary:floor", "vendor/allowed-secondary:floor")

    with pytest.raises(ValueError, match="banned or invalid"):
        _build_fallback_tiers(
            "vendor/banned-primary:floor",
            extra=["vendor/banned-secondary:floor"],
            banned_substrings=("banned",),
        )


def test_route_s2_floor_fails_closed_when_all_candidates_banned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "fractalpus.cascade.s2_floor_router._get_banned_substrings",
        lambda _root=None: ("banned",),
    )
    monkeypatch.setattr(
        "fractalpus.cascade.s2_floor_router.resolve_s2_floor_config",
        lambda _root=None: {
            "model": "vendor/banned-primary:floor",
            "provider_sort": "price",
        },
    )

    transport_calls: list[dict[str, Any]] = []

    def fake_transport(**kwargs: Any) -> dict[str, Any]:
        transport_calls.append(kwargs)
        return {"ok": True, "text": "should never be called"}

    result = route_s2_floor(
        "hello",
        repo_root=tmp_path,
        transport=fake_transport,
        use_cache=False,
        fallback_models=["vendor/banned-fallback:floor"],
    )

    assert result.ok is False
    assert result.error is not None
    assert "banned" in result.error.lower()
    assert transport_calls == []


def test_provider_cooldown_tracker_monotonic_and_non_finite_guards() -> None:
    tracker = ProviderCooldownTracker()

    # Non-finite or negative retry_after_s falls back to DEFAULT_RETRY_AFTER_FALLBACK_SECONDS.
    for bad_delay in (math.nan, math.inf, -math.inf, -10.0):
        until = tracker.record_rate_limit("m/a", bad_delay, now=100.0)
        assert math.isfinite(until)
        assert until == pytest.approx(100.0 + DEFAULT_RETRY_AFTER_FALLBACK_SECONDS)
        assert tracker.is_cooling_down("m/a", now=100.0) is True
        tracker.clear()

    # Monotonic: an earlier out-of-order `now` must not shorten an existing cooldown.
    until_first = tracker.record_rate_limit("m/b", 30.0, now=100.0)
    until_second = tracker.record_rate_limit("m/b", 5.0, now=80.0)
    assert until_first == pytest.approx(130.0)
    assert until_second == pytest.approx(130.0)
    assert tracker.remaining_seconds("m/b", now=110.0) == pytest.approx(20.0)
    assert tracker.remaining_seconds("m/b", now=131.0) == 0.0
    assert tracker.is_cooling_down("m/b", now=131.0) is False

    # Non-finite or negative `now` is handled cleanly without crashing or returning NaN.
    tracker.record_rate_limit("m/c", 10.0, now=math.nan)
    rem = tracker.remaining_seconds("m/c", now=-math.inf)
    assert math.isfinite(rem)
    assert rem >= 0.0


def test_tier_hysteresis_controller_handles_non_finite_and_out_of_order_now() -> None:
    ctrl = TierHysteresisController(
        escalate_threshold=2,
        recover_threshold=2,
        dwell_seconds=30.0,
    )

    ctrl.record_outcome(healthy=False, num_tiers=3, now=100.0, reason="err1")
    escalated = ctrl.record_outcome(healthy=False, num_tiers=3, now=101.0, reason="err2")
    assert escalated["transitioned"] is True
    assert escalated["direction"] == "escalate"
    assert escalated["current_tier_index"] == 1

    # Out-of-order earlier timestamp must not shorten dwell or corrupt state.
    early = ctrl.record_outcome(healthy=True, num_tiers=3, now=10.0, reason="stale1")
    assert early["transitioned"] is False
    assert early["current_tier_index"] == 1
    assert early["dwell_remaining_s"] == pytest.approx(30.0)

    # Non-finite / negative timestamps must not crash or yield NaN/Inf.
    for bad_now in (math.nan, math.inf, -math.inf, -5.0):
        snap = ctrl.snapshot(now=bad_now)
        assert math.isfinite(snap["dwell_remaining_s"])
        assert snap["dwell_remaining_s"] >= 0.0

    # Once dwell expires at a valid later timestamp, recovery succeeds.
    rec = ctrl.record_outcome(healthy=True, num_tiers=3, now=140.0, reason="ok")
    assert rec["transitioned"] is True
    assert rec["direction"] == "recover"
    assert rec["current_tier_index"] == 0


def test_telemetry_numeric_guards_and_readonly_sqlite(tmp_path: Path) -> None:
    summary = _summarize_latencies([10.0, math.nan, math.inf, -5.0, 20.0, 30.0])  # type: ignore[list-item]
    assert summary["count"] == 3
    assert summary["total"] == pytest.approx(60.0)
    assert summary["avg"] == pytest.approx(20.0)
    assert summary["p50"] == pytest.approx(20.0)
    assert summary["p95"] == pytest.approx(30.0)

    empty_summary = _summarize_latencies([math.nan, math.inf, -1.0])
    assert empty_summary == {"count": 0, "total": 0.0, "avg": 0.0, "p50": 0.0, "p95": 0.0}

    pareto = compute_pareto_frontier(
        [
            {"id": "bad", "cost_usd": math.nan, "latency_ms": -3.0, "quality_score": math.inf},
            {"id": "slow", "cost_usd": 1.0, "latency_ms": 100.0, "quality_score": 0.5},
        ]
    )
    assert pareto["total_points"] == 2
    for pt in pareto["frontier"] + pareto["dominated"]:
        assert math.isfinite(pt["cost_usd"]) and pt["cost_usd"] >= 0.0
        assert math.isfinite(pt["latency_ms"]) and pt["latency_ms"] >= 0.0
        assert math.isfinite(pt["quality_score"]) and pt["quality_score"] >= 0.0

    snap = build_bounded_telemetry_snapshot(
        {
            "schema_version": "cascade_telemetry.v1",
            "since": "all",
            "observed": True,
            "tiers": {
                "s0_blood": {
                    "observed": True,
                    "calls": -4,
                    "realized_spend_usd": math.nan,
                    "cost_metered": True,
                    "latency_ms": {"p50": math.inf, "p95": -1.0},
                }
            },
            "verifiable_savings": {
                "total_requests": math.nan,
                "arbitrage_saved_usd": -2.5,
            },
            "pareto_frontier": {"frontier_count": math.inf},
        }
    )
    assert snap["tiers"]["s0_blood"]["calls"] == 0
    assert snap["tiers"]["s0_blood"]["realized_spend_usd"] == 0.0
    assert snap["tiers"]["s0_blood"]["p50_ms"] == 0.0
    assert snap["tiers"]["s0_blood"]["p95_ms"] == 0.0
    assert snap["verifiable_savings_total_requests"] == 0
    assert snap["verifiable_savings_arbitrage_saved_usd"] == 0.0
    assert snap["pareto_frontier_count"] == 0

    ops_dir = tmp_path / (".o" + "ps")
    ops_dir.mkdir(parents=True)
    db_path = ops_dir / "budget_ledger.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE reservations ("
            "scope_key TEXT, state TEXT, actual_usd REAL, "
            "created_at REAL, committed_at REAL, expired_at REAL, rolled_back_at REAL)"
        )
        conn.execute(
            "INSERT INTO reservations "
            "(scope_key, state, actual_usd, created_at, committed_at, expired_at, rolled_back_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("daily_jev", "COMMITTED", 0.0025, 1700000000.0, 1700000001.0, None, None),
        )
        conn.commit()
    finally:
        conn.close()

    telemetry = collect_cascade_telemetry(tmp_path, since="all")
    assert telemetry["schema_version"] == "cascade_telemetry.v1"
    assert telemetry["reconciliation"]["budget_ledger_observed"] is True
    assert telemetry["reconciliation"]["budget_ledger_error"] is None
    assert telemetry["tiers"]["s1_jev"]["budget_ledger"]["observed"] is True
    assert telemetry["tiers"]["s1_jev"]["budget_ledger"]["committed_count"] == 1
    assert telemetry["tiers"]["s1_jev"]["budget_ledger"]["actual_usd"] == pytest.approx(0.0025)
