"""Behavioral tests for P58 S2 floor cascade routing, caching, Pareto frontier, and telemetry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.cascade.s2_floor_router import (
    ProviderCooldownTracker,
    parse_retry_after_seconds,
    resolve_s2_floor_config,
    route_s2_floor,
)
from fractalpus.cascade.telemetry import (
    collect_cascade_telemetry,
    compute_pareto_frontier,
    summarize_verifiable_savings,
)


def _read_ledger(repo_root: Path) -> list[dict[str, Any]]:
    ledger_path = repo_root / ".ops" / "routing_ledger.jsonl"
    if not ledger_path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def test_429_retry_after_automatic_fallback_and_receipt(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    def transport(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if len(calls) == 1:
            return {
                "ok": False,
                "status_code": 429,
                "headers": {"Retry-After": "12"},
                "error": "HTTP 429 rate limited",
            }
        return {
            "ok": True,
            "text": "recovered",
            "input_tokens": 100,
            "output_tokens": 50,
            "latency_ms": 42.0,
        }

    tracker = ProviderCooldownTracker()
    result = route_s2_floor(
        prompt="Summarize cascade fallback behavior.",
        system="You are concise.",
        task_kind="summary",
        repo_root=tmp_path,
        transport=transport,
        cooldown_tracker=tracker,
    )

    assert result.ok is True
    assert result.fallback_used is True
    assert result.rate_limited_429 is True
    assert result.fallback_tier_index >= 1
    assert result.retry_after_s == 12.0
    assert len(result.fallback_attempts) >= 1
    assert len(calls) == 2

    rows = _read_ledger(tmp_path)
    assert len(rows) >= 1
    receipt = rows[-1]
    assert receipt["fallback_used"] is True
    assert receipt["rate_limited_429"] is True
    assert "arbitrage_saved_usd" in receipt
    assert "frontier_baseline_usd" in receipt


def test_parse_retry_after_seconds_variants() -> None:
    assert parse_retry_after_seconds("15") == 15.0
    assert parse_retry_after_seconds(3.5) == 3.5
    assert parse_retry_after_seconds("not-a-duration") is None
    assert parse_retry_after_seconds(None) is None


def test_provider_cooldown_tracker_skips_cooling_tier(tmp_path: Path) -> None:
    tracker = ProviderCooldownTracker()
    cfg = resolve_s2_floor_config(tmp_path)
    primary_model = cfg["fallback_tiers"][0]
    tracker.record_rate_limit(primary_model, retry_after_s=60.0)
    assert tracker.is_cooling_down(primary_model) is True
    assert tracker.remaining_seconds(primary_model) > 0.0

    called_models: list[str] = []

    def transport(**kwargs: Any) -> dict[str, Any]:
        called_models.append(str(kwargs.get("model", "")))
        return {
            "ok": True,
            "text": "ok-from-fallback",
            "input_tokens": 50,
            "output_tokens": 20,
            "latency_ms": 25.0,
        }

    result = route_s2_floor(
        prompt="Route while primary is cooling down.",
        task_kind="test",
        repo_root=tmp_path,
        transport=transport,
        cooldown_tracker=tracker,
    )

    assert result.ok is True
    assert primary_model not in called_models
    assert result.fallback_used is True
    assert result.fallback_tier_index >= 1

    tracker.clear()
    assert tracker.is_cooling_down(primary_model) is False


def test_disk_cache_hit_miss_determinism(tmp_path: Path) -> None:
    call_count = 0

    def transport(**kwargs: Any) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        return {
            "ok": True,
            "text": "cached response body",
            "input_tokens": 200,
            "output_tokens": 80,
            "latency_ms": 30.0,
        }

    first = route_s2_floor(
        prompt="Deterministic cache prompt.",
        system="System instruction.",
        task_kind="analysis",
        repo_root=tmp_path,
        transport=transport,
    )
    second = route_s2_floor(
        prompt="Deterministic cache prompt.",
        system="System instruction.",
        task_kind="analysis",
        repo_root=tmp_path,
        transport=transport,
    )

    assert call_count == 1
    assert first.cache_hit is False
    assert second.cache_hit is True
    assert first.cache_key == second.cache_key
    assert second.cost_usd == 0.0
    assert second.frontier_baseline_usd > 0.0
    assert second.arbitrage_saved_usd == second.frontier_baseline_usd


def test_compute_pareto_frontier_classifies_points() -> None:
    points = [
        {"model": "cheap-fast", "cost_usd": 0.001, "latency_ms": 100.0, "quality_score": 0.90},
        {"model": "high-quality", "cost_usd": 0.010, "latency_ms": 120.0, "quality_score": 0.98},
        {"model": "dominated-slow", "cost_usd": 0.005, "latency_ms": 200.0, "quality_score": 0.85},
    ]

    result = compute_pareto_frontier(points)
    frontier_models = {p["model"] for p in result["frontier"]}
    dominated_models = {p["model"] for p in result["dominated"]}

    assert frontier_models == {"cheap-fast", "high-quality"}
    assert dominated_models == {"dominated-slow"}
    assert result["total_points"] == 3
    assert result["frontier_count"] == 2
    assert result["dominated_count"] == 1
    assert all(p["pareto_optimal"] is True for p in result["frontier"])
    assert all(p["pareto_optimal"] is False for p in result["dominated"])


def test_verifiable_savings_and_cascade_telemetry(tmp_path: Path) -> None:
    calls = 0

    def transport_fallback(**kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "ok": False,
                "status_code": 429,
                "headers": {"Retry-After": "5"},
                "error": "HTTP 429 rate limited",
            }
        return {
            "ok": True,
            "text": "ok",
            "input_tokens": 120,
            "output_tokens": 60,
            "latency_ms": 40.0,
        }

    # First call triggers 429 fallback and populates cache; second hits cache.
    res1 = route_s2_floor(
        prompt="Telemetry aggregation prompt.",
        task_kind="telemetry",
        repo_root=tmp_path,
        transport=transport_fallback,
        quality_score=0.92,
    )
    res2 = route_s2_floor(
        prompt="Telemetry aggregation prompt.",
        task_kind="telemetry",
        repo_root=tmp_path,
        transport=transport_fallback,
        quality_score=0.92,
    )
    assert res1.ok is True and res1.fallback_used is True
    assert res2.ok is True and res2.cache_hit is True

    savings = summarize_verifiable_savings(tmp_path)
    assert savings["observed"] is True
    assert savings["arbitrage_saved_usd"] > 0.0
    assert savings["frontier_baseline_usd"] > 0.0
    assert savings["realized_spend_usd"] >= 0.0
    assert savings["cache_hit_rate"] > 0.0
    assert savings["429_fallback_count"] >= 1

    telemetry = collect_cascade_telemetry(tmp_path)
    assert telemetry["verifiable_savings"]["arbitrage_saved_usd"] > 0.0
    assert telemetry["pareto_frontier"]["frontier_count"] >= 1


def test_zero_artificial_cap_enforcement(tmp_path: Path) -> None:
    cfg = resolve_s2_floor_config(tmp_path)
    assert cfg["provider_sort"] == "price"
    assert cfg["daily_budget_usd"] is None
    assert cfg["max_tokens"] is None

    router_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "cascade"
        / "s2_floor_router.py"
    )
    source = router_path.read_text(encoding="utf-8")
    assert "HARD_CAP_" not in source
    assert "MAX_TOKENS" not in source
    assert "MAX_RETRIES" not in source


def test_missing_and_corrupt_ledger_handled_gracefully(tmp_path: Path) -> None:
    empty_savings = summarize_verifiable_savings(tmp_path)
    assert empty_savings["observed"] is False
    assert empty_savings["total_requests"] == 0

    empty_telemetry = collect_cascade_telemetry(tmp_path)
    assert "verifiable_savings" in empty_telemetry
    assert "pareto_frontier" in empty_telemetry

    ledger_path = tmp_path / ".ops" / "routing_ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(
        "{corrupt json line\nnot even json\n\n",
        encoding="utf-8",
    )

    corrupt_savings = summarize_verifiable_savings(tmp_path)
    assert corrupt_savings["total_requests"] == 0

    corrupt_telemetry = collect_cascade_telemetry(tmp_path)
    assert "verifiable_savings" in corrupt_telemetry
    assert "pareto_frontier" in corrupt_telemetry
