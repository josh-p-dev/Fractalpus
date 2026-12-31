"""Fail-closed edge tests for cascade s2_floor_router and telemetry."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cascade.s2_floor_router import (
    TierHysteresisController,
    _build_fallback_tiers,
    get_s2_floor_status,
    parse_retry_after_seconds,
    route_s2_floor,
)
from fractalpus.cascade.telemetry import (
    build_bounded_telemetry_snapshot,
    compute_pareto_frontier,
    summarize_verifiable_savings,
    validate_cascade_tier,
)


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf"])
def test_parse_retry_after_seconds_rejects_non_finite(bad_value: Any) -> None:
    assert parse_retry_after_seconds(bad_value) is None


@pytest.mark.parametrize("bad_dwell", [float("nan"), float("inf"), float("-inf"), -1.0])
def test_hysteresis_rejects_non_finite_or_negative_dwell(bad_dwell: float) -> None:
    with pytest.raises(ValueError, match="dwell_seconds"):
        TierHysteresisController(dwell_seconds=bad_dwell)


def test_build_fallback_tiers_rejects_all_empty_candidates() -> None:
    with pytest.raises(ValueError, match="banned or invalid"):
        _build_fallback_tiers("", extra=["", "   "])


def test_route_s2_floor_fails_closed_on_non_finite_cost_and_latency(tmp_path: Path) -> None:
    for payload in (
        {"ok": True, "text": "hi", "model": "deepseek/test", "cost_usd": float("nan")},
        {"ok": True, "text": "hi", "model": "deepseek/test", "cost_usd": float("inf")},
        {"ok": True, "text": "hi", "model": "deepseek/test", "latency_ms": float("nan")},
        {"ok": True, "text": "hi", "model": "deepseek/test", "latency_ms": float("-inf")},
    ):
        res = route_s2_floor(
            "hello",
            repo_root=tmp_path,
            use_cache=False,
            transport=lambda _p=payload, **_: _p,
        )
        assert res.ok is False
        assert res.error is not None
        assert "non-finite" in res.error


def test_route_s2_floor_fails_closed_on_malformed_transport_response(tmp_path: Path) -> None:
    res = route_s2_floor(
        "hello",
        repo_root=tmp_path,
        use_cache=False,
        transport=lambda **_: "not-a-mapping",  # type: ignore[arg-type,return-value]
    )
    assert res.ok is False
    assert res.error is not None


def test_get_s2_floor_status_ignores_non_finite_ledger_values(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    ledger = ops / "routing_ledger.jsonl"
    ledger.write_text(
        '{"system":"s2_deepseek_floor","cost_usd":0.25,"arbitrage_saved_usd":1.5}\n'
        '{"system":"s2_deepseek_floor","cost_usd":NaN,"arbitrage_saved_usd":Infinity}\n'
        "not-json\n",
        encoding="utf-8",
    )
    status = get_s2_floor_status(tmp_path)
    assert math.isfinite(status["cumulative_cost_usd"])
    assert math.isfinite(status["cumulative_arbitrage_saved_usd"])
    assert status["cumulative_cost_usd"] == pytest.approx(0.25)
    assert status["cumulative_arbitrage_saved_usd"] == pytest.approx(1.5)


def test_pareto_frontier_skips_malformed_events_and_non_finite_scores() -> None:
    result = compute_pareto_frontier(
        [
            "malformed",  # type: ignore[list-item]
            None,  # type: ignore[list-item]
            {
                "tier": "bad",
                "cost_usd": float("nan"),
                "latency_ms": float("inf"),
                "quality_score": float("-inf"),
            },
            {
                "tier": "good",
                "cost_usd": 0.01,
                "latency_ms": 50.0,
                "quality_score": 0.9,
            },
        ]
    )
    assert result["total_points"] == 2
    assert all(math.isfinite(p["cost_usd"]) for p in result["frontier"])
    assert all(math.isfinite(p["latency_ms"]) for p in result["frontier"])
    assert all(math.isfinite(p["quality_score"]) for p in result["frontier"])


def test_summarize_verifiable_savings_handles_malformed_events_and_missing_model(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    ledger = ops / "routing_ledger.jsonl"
    ledger.write_text(
        "\n".join(
            [
                "corrupt-line",
                json.dumps("scalar-json"),
                json.dumps(
                    {
                        "cost_usd": "NaN",
                        "latency_ms": "inf",
                        "quality_score": "-inf",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    summary = summarize_verifiable_savings(tmp_path)
    assert summary["total_requests"] == 1
    assert "unknown" in summary["by_tier"]
    tier = summary["by_tier"]["unknown"]
    assert tier["avg_cost_usd"] == 0.0
    assert tier["avg_latency_ms"] == 0.0
    assert tier["avg_quality_score"] == 0.0


def test_build_bounded_telemetry_snapshot_rejects_non_mapping() -> None:
    with pytest.raises(TypeError, match="mapping"):
        build_bounded_telemetry_snapshot(None)  # type: ignore[arg-type]


def test_validate_cascade_tier_rejects_unknown_tier() -> None:
    with pytest.raises(ValueError, match="Unsupported cascade tier"):
        validate_cascade_tier("s9_invalid")
