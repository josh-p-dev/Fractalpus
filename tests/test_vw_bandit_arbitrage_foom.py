"""Behavioral and performance tests for VW-1 (#7073) routing overhead collapse."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fractalpus.routing.bandit_calibration import (
    evaluate_calibration,
    load_calibration_observations,
)
from fractalpus.routing.s2_floor_arbitrage import (
    S2FloorArbitrageActivator,
    S2FloorDiskCache,
    resolve_s2_floor_model_slug,
)
from fractalpus.routing.thompson_bandit import (
    BanditObservation,
    ContextualThompsonBandit,
    EmpiricalOutcomeReceipt,
)


def test_pareto_snapshot_cache_hit_and_invalidation() -> None:
    bandit = ContextualThompsonBandit(seed=42)
    bandit.observe(
        BanditObservation(
            gear="eco",
            level="L2",
            role="builder",
            complexity_bucket="medium",
            repo_stack="python",
            pass_at_1=True,
            cost_usd=0.01,
            latency_s=1.0,
        )
    )
    snap1 = bandit.pareto_posterior_snapshot(
        level="L2", role="builder", complexity_bucket="medium", repo_stack="python"
    )
    snap2 = bandit.pareto_posterior_snapshot(
        level="L2", role="builder", complexity_bucket="medium", repo_stack="python"
    )
    assert snap1 is snap2

    # Mutating via ingest_empirical_receipt invalidates cached snapshot.
    ingested = bandit.ingest_empirical_receipt(
        EmpiricalOutcomeReceipt(
            gear="high",
            pass_at_1=True,
            level="L2",
            role="builder",
            complexity_bucket="medium",
            repo_stack="python",
            verified_cost_usd=0.05,
            duration_s=2.0,
            receipt_id="vw1-test-1",
        )
    )
    assert ingested is True
    snap3 = bandit.pareto_posterior_snapshot(
        level="L2", role="builder", complexity_bucket="medium", repo_stack="python"
    )
    assert snap3 is not snap1
    by_gear = {s.gear: s for s in snap3}
    assert by_gear["high"].observations == 1


def test_seeded_selection_determinism() -> None:
    b1 = ContextualThompsonBandit(seed=12345)
    b2 = ContextualThompsonBandit(seed=12345)
    sel1 = b1.select(
        level="L2", role="builder", complexity_bucket="medium", repo_stack="python"
    )
    sel2 = b2.select(
        level="L2", role="builder", complexity_bucket="medium", repo_stack="python"
    )
    assert sel1 == sel2


def test_calibration_cache_and_invalidation(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"
    rows = [
        {
            "arm_id": "builder:low",
            "pass_at_1": i % 4 != 0,
            "merged": i % 4 != 0,
            "predicted_prob": 0.75,
            "cost_usd": 0.01,
        }
        for i in range(40)
    ]
    ledger.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )

    obs1, total1, mal1, skip1 = load_calibration_observations(ledger)
    obs2, total2, mal2, skip2 = load_calibration_observations(ledger)
    assert obs1 == obs2
    assert (total1, mal1, skip1) == (total2, mal2, skip2) == (40, 0, 0)

    r1 = evaluate_calibration(ledger_path=ledger, replay_mode=True)
    r2 = evaluate_calibration(ledger_path=ledger, replay_mode=True)
    assert r1 is r2
    assert r1.valid_observations == 40

    # Appending invalidates stat-keyed cache cleanly.
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "arm_id": "builder:low",
                    "pass_at_1": True,
                    "merged": True,
                    "predicted_prob": 0.8,
                    "cost_usd": 0.02,
                }
            )
            + "\n"
        )
    r3 = evaluate_calibration(ledger_path=ledger, replay_mode=True)
    assert r3 is not r1
    assert r3.valid_observations == 41


def test_s2_floor_disk_cache_mem_hit_and_incremental_scorecard(tmp_path: Path) -> None:
    cache = S2FloorDiskCache(tmp_path / "cache")
    cache.put("abc123", {"output": "hello", "model": "test:floor"})
    assert cache.get("abc123") == {"output": "hello", "model": "test:floor"}
    # Modifying returned dict must not mutate internal cache.
    mutated = cache.get("abc123")
    assert mutated is not None
    mutated["output"] = "corrupted"
    assert cache.get("abc123") == {"output": "hello", "model": "test:floor"}

    activator = S2FloorArbitrageActivator(
        repo_root=tmp_path,
        cache_dir=tmp_path / "cache",
        receipts_path=tmp_path / "receipts.jsonl",
        model_slug="deepseek/deepseek-v4.1-flash-1214:floor",
    )
    res1 = activator.dispatch("log_compression", "sample log line")
    res2 = activator.dispatch("log_compression", "sample log line")
    assert res1["cache_hit"] is False
    assert res2["cache_hit"] is True

    sc1 = activator.scorecard()
    assert sc1["total_events"] == 2
    assert sc1["cache_hits"] == 1
    assert sc1["cache_misses"] == 1
    assert sc1["s2_floor_events"] == 2

    # Appending another dispatch updates scorecard incrementally.
    activator.dispatch("log_compression", "second log line")
    sc2 = activator.scorecard()
    assert sc2["total_events"] == 3
    assert sc2["cache_hits"] == 1
    assert sc2["cache_misses"] == 2

    # Slug resolver caches consistently for the same repo root.
    slug1 = resolve_s2_floor_model_slug(tmp_path)
    slug2 = resolve_s2_floor_model_slug(tmp_path)
    assert slug1 == slug2


def test_pareto_snapshot_repeated_call_is_sub_millisecond() -> None:
    bandit = ContextualThompsonBandit(seed=7)
    for i in range(10):
        bandit.observe(
            BanditObservation(
                gear="eco" if i % 2 == 0 else "cruise",
                level="L2",
                role="builder",
                complexity_bucket="medium",
                repo_stack="python",
                pass_at_1=(i % 3 != 0),
                cost_usd=0.01 * (i + 1),
                latency_s=0.5 * (i + 1),
            )
        )
    # Prime cache.
    bandit.pareto_posterior_snapshot(
        level="L2", role="builder", complexity_bucket="medium", repo_stack="python"
    )
    t0 = time.perf_counter()
    for _ in range(500):
        bandit.pareto_posterior_snapshot(
            level="L2", role="builder", complexity_bucket="medium", repo_stack="python"
        )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"expected 500 cached calls < 50ms, got {elapsed_ms:.2f}ms"
