"""Tests for P47.1 Blood S0 budget ledger aggregation, burn-rate anomaly, and cascade ROI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import (
    BudgetLedger,
    _find_budget_ledger_s0_binary,
    aggregate_token_cost_and_burn_rate,
)
from fractalpus.cost.roi import (
    ROI_SCHEMA_VERSION,
    compute_cascade_roi,
)


def _sample_events(now_ts: float) -> list[dict[str, Any]]:
    return [
        {
            "tier": "s1_jev",
            "provider": "hosted_jev",
            "input_tokens": 10000,
            "output_tokens": 0,
            "cached_tokens": 2000,
            "cost_usd": 0.00042,
            "cache_savings_usd": 0.000084,
            "latency_ms": 90.0,
            "ts": now_ts - 60.0,
        },
        {
            "tier": "s2a_openrouter",
            "provider": "openrouter",
            "input_tokens": 50000,
            "output_tokens": 10000,
            "cached_tokens": 10000,
            "cost_usd": 0.002,
            "cache_savings_usd": 0.0002,
            "latency_ms": 310.0,
            "ts": now_ts - 30.0,
        },
        {
            "tier": "s0_blood",
            "provider": "local_native",
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "cost_usd": 0.0,
            "cache_savings_usd": 0.0,
            "latency_ms": 2.0,
            "ts": now_ts - 10.0,
        },
        # Older event outside 300s burn-rate window
        {
            "tier": "s2a_openrouter",
            "provider": "openrouter",
            "input_tokens": 20000,
            "output_tokens": 5000,
            "cached_tokens": 0,
            "cost_usd": 0.0009,
            "cache_savings_usd": 0.0,
            "latency_ms": 250.0,
            "ts": now_ts - 900.0,
        },
    ]


def _sample_cascade_telemetry() -> dict[str, Any]:
    return {
        "observed": True,
        "tiers": {
            "s0_blood": {
                "observed": True,
                "calls": 10,
                "realized_spend_usd": 0.0,
                "cache_savings_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "cost_metered": True,
                "latency_ms": {"count": 10, "total": 50.0},
            },
            "s1_jev": {
                "observed": True,
                "calls": 4,
                "realized_spend_usd": 0.00084,
                "cache_savings_usd": 0.00021,
                "input_tokens": 20000,
                "output_tokens": 0,
                "cached_tokens": 5000,
                "cost_metered": True,
                "latency_ms": {"count": 4, "total": 400.0},
            },
            "s2a_openrouter": {
                "observed": True,
                "calls": 2,
                "realized_spend_usd": 0.004,
                "cache_savings_usd": 0.001,
                "input_tokens": 8000,
                "output_tokens": 2000,
                "cached_tokens": 1000,
                "cost_metered": True,
                "latency_ms": {"count": 2, "total": 600.0},
            },
            "s2b_swarm": {
                "observed": True,
                "calls": 1,
                "realized_spend_usd": 0.0,
                "cache_savings_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "cost_metered": False,
                "latency_ms": {"count": 0, "total": 0.0},
            },
        },
    }


def test_aggregate_token_cost_and_burn_rate_python_attribution(tmp_path: Path) -> None:
    now_ts = 1_760_000_000.0
    events = _sample_events(now_ts)

    res = aggregate_token_cost_and_burn_rate(
        events,
        now_ts=now_ts,
        burn_rate_window_seconds=300.0,
        burn_rate_alert_usd_per_hour=10.0,
        burn_rate_spike_multiplier=3.0,
        baseline_usd_per_hour=0.0,
        force_python=True,
    )
    assert res["ok"] is True
    assert res["engine"] == "python_fallback"
    assert res["total_events"] == 4
    assert res["total_input_tokens"] == 80000
    assert res["total_output_tokens"] == 15000
    assert res["total_cached_tokens"] == 12000
    assert res["total_cost_usd"] == pytest.approx(0.00332, abs=1e-6)
    assert res["total_cache_savings_usd"] == pytest.approx(0.000284, abs=1e-6)
    assert res["total_latency_ms"] == pytest.approx(652.0, abs=1e-3)
    assert res["avg_latency_ms"] == pytest.approx(163.0, abs=1e-3)
    assert res["window_events"] == 3
    assert res["window_cost_usd"] == pytest.approx(0.00242, abs=1e-6)
    # 0.00242 USD over 300s = 0.02904 USD/hr
    assert res["burn_rate_usd_per_hour"] == pytest.approx(0.02904, abs=1e-5)
    assert res["burn_rate_anomaly"] is False
    assert res["anomaly_reason"] == "none"
    assert res["hosted_jev_cost_usd"] == pytest.approx(0.00042, abs=1e-6)
    assert res["openrouter_cost_usd"] == pytest.approx(0.0029, abs=1e-6)
    assert res["s0_blood_cost_usd"] == pytest.approx(0.0, abs=1e-6)

    # BudgetLedger convenience method delegates cleanly
    with BudgetLedger(tmp_path / "ledger.db") as ledger:
        via_ledger = ledger.aggregate_burn_rate(events, now_ts=now_ts, force_python=True)
    assert via_ledger["total_cost_usd"] == pytest.approx(res["total_cost_usd"], abs=1e-6)
    assert via_ledger["burn_rate_usd_per_hour"] == pytest.approx(
        res["burn_rate_usd_per_hour"], abs=1e-6
    )


@pytest.mark.parametrize(
    ("window_cost", "threshold", "baseline", "spike_mult", "expected_anomaly", "expected_reason"),
    [
        (0.5, 10.0, 5.0, 3.0, False, "none"),  # 6 USD/hr < 10, ratio 1.2 < 3
        (1.0, 10.0, 5.0, 3.0, True, "threshold_exceeded"),  # 12 USD/hr >= 10, ratio 2.4 < 3
        (0.5, 20.0, 1.5, 3.0, True, "spike_exceeded"),  # 6 USD/hr < 20, ratio 4.0 >= 3
        (1.5, 10.0, 4.0, 3.0, True, "threshold_and_spike_exceeded"),  # 18 >= 10, ratio 4.5 >= 3
    ],
)
def test_burn_rate_anomaly_triggers(
    window_cost: float,
    threshold: float,
    baseline: float,
    spike_mult: float,
    expected_anomaly: bool,
    expected_reason: str,
) -> None:
    now_ts = 1_760_000_000.0
    events = [{"tier": "s2a_openrouter", "cost_usd": window_cost, "ts": now_ts - 10.0}]
    res = aggregate_token_cost_and_burn_rate(
        events,
        now_ts=now_ts,
        burn_rate_window_seconds=300.0,
        burn_rate_alert_usd_per_hour=threshold,
        burn_rate_spike_multiplier=spike_mult,
        baseline_usd_per_hour=baseline,
    )
    assert res["ok"] is True
    assert res["burn_rate_anomaly"] is expected_anomaly
    assert res["anomaly_reason"] == expected_reason


def test_graceful_fallback_when_binary_missing_or_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now_ts = 1_760_000_000.0
    events = _sample_events(now_ts)
    telemetry = _sample_cascade_telemetry()

    # Explicitly disabled via env var
    monkeypatch.setenv("FRACTALPUS_BUDGET_LEDGER_S0_BIN", "disabled")
    assert _find_budget_ledger_s0_binary() is None
    agg_disabled = aggregate_token_cost_and_burn_rate(events, now_ts=now_ts)
    assert agg_disabled["ok"] is True
    assert agg_disabled["engine"] == "python_fallback"

    roi_disabled = compute_cascade_roi(telemetry)
    assert roi_disabled["schema_version"] == ROI_SCHEMA_VERSION
    assert roi_disabled["observed"] is True
    assert roi_disabled["engine"] == "python_fallback"

    # Pointing to a nonexistent binary path
    missing_bin = tmp_path / "nonexistent_budget_ledger_s0.exe"
    monkeypatch.setenv("FRACTALPUS_BUDGET_LEDGER_S0_BIN", str(missing_bin))
    assert _find_budget_ledger_s0_binary() is None
    agg_missing = aggregate_token_cost_and_burn_rate(events, now_ts=now_ts)
    assert agg_missing["ok"] is True
    assert agg_missing["engine"] == "python_fallback"

    roi_missing = compute_cascade_roi(telemetry)
    assert roi_missing["observed"] is True
    assert roi_missing["engine"] == "python_fallback"


def test_s0_binary_vs_python_fallback_parity() -> None:
    now_ts = 1_760_000_000.0
    events = _sample_events(now_ts)
    telemetry = _sample_cascade_telemetry()

    agg_py = aggregate_token_cost_and_burn_rate(
        events,
        now_ts=now_ts,
        burn_rate_window_seconds=300.0,
        burn_rate_alert_usd_per_hour=0.02,
        burn_rate_spike_multiplier=2.0,
        baseline_usd_per_hour=0.01,
        force_python=True,
    )
    agg_live = aggregate_token_cost_and_burn_rate(
        events,
        now_ts=now_ts,
        burn_rate_window_seconds=300.0,
        burn_rate_alert_usd_per_hour=0.02,
        burn_rate_spike_multiplier=2.0,
        baseline_usd_per_hour=0.01,
        force_python=False,
    )

    roi_py = compute_cascade_roi(telemetry, force_python=True)
    roi_live = compute_cascade_roi(telemetry, force_python=False)

    if _find_budget_ledger_s0_binary() is not None:
        assert agg_live["engine"] == "blood_s0"
        assert roi_live["engine"] == "blood_s0"
    else:
        assert agg_live["engine"] == "python_fallback"
        assert roi_live["engine"] == "python_fallback"

    # Numeric parity between live dispatch and Python fallback
    for int_key in (
        "total_events",
        "total_input_tokens",
        "total_output_tokens",
        "total_cached_tokens",
        "window_events",
    ):
        assert agg_live[int_key] == agg_py[int_key]

    for float_key in (
        "total_cost_usd",
        "total_cache_savings_usd",
        "total_latency_ms",
        "avg_latency_ms",
        "window_cost_usd",
        "burn_rate_usd_per_hour",
        "threshold_usd_per_hour",
        "spike_ratio",
        "hosted_jev_cost_usd",
        "openrouter_cost_usd",
        "s0_blood_cost_usd",
    ):
        assert agg_live[float_key] == pytest.approx(agg_py[float_key], abs=1e-5)

    assert agg_live["burn_rate_anomaly"] == agg_py["burn_rate_anomaly"]
    assert agg_live["anomaly_reason"] == agg_py["anomaly_reason"]

    assert roi_live["observed"] == roi_py["observed"]
    assert roi_live["measured"]["total_calls"] == roi_py["measured"]["total_calls"]
    assert roi_live["measured"]["realized_spend_usd"] == pytest.approx(
        roi_py["measured"]["realized_spend_usd"], abs=1e-6
    )
    assert roi_live["counterfactual_baseline"]["baseline_usd"] == pytest.approx(
        roi_py["counterfactual_baseline"]["baseline_usd"], abs=1e-6
    )
    assert roi_live["delta"]["usd_saved"] == pytest.approx(
        roi_py["delta"]["usd_saved"], abs=1e-6
    )
    assert roi_live["delta"]["savings_pct"] == pytest.approx(
        roi_py["delta"]["savings_pct"], abs=1e-2
    )
