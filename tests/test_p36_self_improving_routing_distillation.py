"""Behavioral tests for P36.3 Self-Improving Routing & Prompt-Cache Distillation.

Exercises:
1. Closed-loop empirical Thompson/Pareto posterior updates from merged PR and
   live showcase receipts with idempotent deduplication.
2. Content-addressed SHA-256 prompt-cache distillation, hit-rate tracking,
   file-backed durability, schema-version isolation, and integration with
   ``CanonicalRouter.route`` and ``evaluate_semantic_coupling_route``.
3. Zero artificial spend/token/entry caps and full backwards compatibility.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from fractalpus.routing._model_slugs import MODEL_SLUG_JEV_1_16_0
from fractalpus.routing.canonical_router import (
    MODEL_SLUG_DEEPSEEK_FLOOR,
    PROMPT_CACHE_SCHEMA_VERSION,
    CanonicalRouter,
    CanonicalRouteRequest,
    CanonicalRouteResult,
    DistilledPromptCache,
    DistilledPromptCacheEntry,
    PromptCacheStats,
    build_default_router,
    evaluate_semantic_coupling_route,
)
from fractalpus.routing.subscription_arbitrage import (
    ArbitrageTaskSignal,
    SubstrateCapacitySignal,
)
from fractalpus.routing.thompson_bandit import (
    ContextualThompsonBandit,
    EmpiricalOutcomeReceipt,
    ParetoPosteriorSnapshot,
)


class _CountingSemanticAdvisor:
    """Real SemanticRouteAdvisor implementation counting invocations."""

    def __init__(
        self,
        scores: Mapping[str, float],
        *,
        model_slug: str = MODEL_SLUG_JEV_1_16_0,
    ) -> None:
        self._scores = dict(scores)
        self.model_slug = model_slug
        self.calls: int = 0

    def score_substrates(
        self,
        task: ArbitrageTaskSignal,
        capacities: Sequence[SubstrateCapacitySignal],
    ) -> Mapping[str, float]:
        self.calls += 1
        return {
            cap.substrate_id: self._scores.get(cap.substrate_id, 0.5)
            for cap in capacities
        }


def _sample_capacities() -> list[SubstrateCapacitySignal]:
    return [
        SubstrateCapacitySignal(
            substrate_id="gemini_antigravity_sub",
            pricing_tier="subscription",
            healthy=True,
            quota_headroom_ratio=0.92,
            observed_latency_ms=850.0,
        ),
        SubstrateCapacitySignal(
            substrate_id="openrouter_deepseek_floor",
            pricing_tier="openrouter_floor",
            healthy=True,
            quota_headroom_ratio=1.0,
            observed_latency_ms=1100.0,
            marginal_cost_per_1m_in_usd=0.25,
            marginal_cost_per_1m_out_usd=0.38,
            provider_sort="price",
        ),
    ]


# ---------------------------------------------------------------------------
# 1. Closed-Loop Empirical Thompson / Pareto Posterior Updates
# ---------------------------------------------------------------------------


def test_empirical_receipt_ingestion_and_idempotent_dedup() -> None:
    bandit = ContextualThompsonBandit()

    pr_receipt = EmpiricalOutcomeReceipt(
        gear="cruise",
        pass_at_1=True,
        level="L2",
        role="builder",
        complexity_bucket="medium",
        repo_stack="python",
        verified_cost_usd=0.012,
        latency_ms=2400.0,
        quality_score=0.94,
        pr_number=512,
        sha="a1b2c3d4e5f6",
        source="merged_pr",
    )
    showcase_mapping: dict[str, Any] = {
        "gear": "eco",
        "pass_at_1": True,
        "level": "L2",
        "role": "builder",
        "complexity_bucket": "medium",
        "repo_stack": "python",
        "verified_cost_usd": 0.004,
        "duration_s": 1.2,
        "quality_score": 0.88,
        "receipt_id": "showcase-run-2026-001",
        "source": "live_showcase",
    }

    assert pr_receipt.effective_latency_s() == pytest.approx(2.4)
    assert pr_receipt.effective_quality_score() == pytest.approx(0.94)

    parsed_showcase = EmpiricalOutcomeReceipt.from_mapping(showcase_mapping)
    assert parsed_showcase.effective_latency_s() == pytest.approx(1.2)
    assert parsed_showcase.effective_quality_score() == pytest.approx(0.88)

    assert bandit.ingest_empirical_receipt(pr_receipt) is True
    # Re-ingesting identical (pr_number, sha) must be idempotently deduplicated.
    assert bandit.ingest_empirical_receipt(pr_receipt) is False
    assert (
        bandit.ingest_empirical_receipt(
            {
                "gear": "cruise",
                "pass_at_1": True,
                "pr_number": 512,
                "sha": "A1B2C3D4E5F6",
            }
        )
        is False
    )

    batch_summary = bandit.ingest_empirical_receipts(
        [
            showcase_mapping,
            showcase_mapping,  # duplicate by receipt_id
            pr_receipt,  # duplicate by (pr_number, sha)
        ]
    )
    assert batch_summary["ingested"] == 1
    assert batch_summary["deduplicated"] == 2
    assert batch_summary["total_ingested_receipts"] == 2

    snapshots = bandit.pareto_posterior_snapshot(
        level="L2",
        role="builder",
        complexity_bucket="medium",
        repo_stack="python",
        gears=("eco", "cruise"),
    )
    by_gear = {snap.gear: snap for snap in snapshots}
    assert by_gear["cruise"].observations == 1
    assert by_gear["eco"].observations == 1


def test_pareto_posterior_snapshot_dominance_ranking() -> None:
    bandit = ContextualThompsonBandit()

    # Strong, fast, cheap gear ("cruise") should strictly dominate slow,
    # expensive, low-pass gear ("high").
    receipts: list[EmpiricalOutcomeReceipt] = []
    for idx in range(6):
        receipts.append(
            EmpiricalOutcomeReceipt(
                gear="cruise",
                pass_at_1=True,
                level="L2",
                role="builder",
                complexity_bucket="high",
                repo_stack="python",
                verified_cost_usd=0.01,
                duration_s=1.5,
                quality_score=0.95,
                receipt_id=f"med-{idx}",
            )
        )
        receipts.append(
            EmpiricalOutcomeReceipt(
                gear="high",
                pass_at_1=False,
                level="L2",
                role="builder",
                complexity_bucket="high",
                repo_stack="python",
                verified_cost_usd=0.25,
                duration_s=12.0,
                quality_score=0.30,
                receipt_id=f"high-{idx}",
            )
        )

    summary = bandit.ingest_empirical_receipts(receipts)
    assert summary["ingested"] == 12
    assert summary["deduplicated"] == 0

    snapshots = bandit.pareto_posterior_snapshot(
        level="L2",
        role="builder",
        complexity_bucket="high",
        repo_stack="python",
        gears=("cruise", "high"),
    )
    by_gear = {snap.gear: snap for snap in snapshots}
    assert isinstance(by_gear["cruise"], ParetoPosteriorSnapshot)
    assert by_gear["cruise"].pareto_optimal is True
    assert by_gear["cruise"].pareto_rank == 1
    assert by_gear["high"].pareto_optimal is False
    assert by_gear["high"].pareto_rank > 1
    assert snapshots[0].gear == "cruise"


def test_canonical_router_surfaces_pareto_posteriors_on_route() -> None:
    router = build_default_router()
    assert (
        router.ingest_empirical_receipt(
            {
                "gear": "cruise",
                "pass_at_1": True,
                "level": "L2",
                "role": "builder",
                "complexity_bucket": "medium",
                "repo_stack": "python",
                "verified_cost_usd": 0.015,
                "latency_ms": 1800.0,
                "quality_score": 0.92,
                "receipt_id": "router-rcpt-1",
            }
        )
        is True
    )
    batch = router.ingest_empirical_receipts(
        [
            {
                "gear": "cruise",
                "pass_at_1": True,
                "receipt_id": "router-rcpt-1",
            },
            {
                "gear": "eco",
                "pass_at_1": True,
                "level": "L2",
                "role": "builder",
                "complexity_bucket": "medium",
                "repo_stack": "python",
                "verified_cost_usd": 0.005,
                "duration_s": 0.9,
                "quality_score": 0.85,
                "pr_number": 701,
                "sha": "deadbeef01",
            },
        ]
    )
    assert batch["ingested"] == 1
    assert batch["deduplicated"] == 1

    request = CanonicalRouteRequest(
        task=ArbitrageTaskSignal(
            task_id="p36-pareto-route",
            complexity_bucket="medium",
            repo_stack="python",
        ),
        capacities=_sample_capacities(),
        level="L2",
        role="builder",
    )
    result = router.route(request)
    assert isinstance(result, CanonicalRouteResult)
    assert len(result.pareto_posteriors) >= 1
    assert all(
        isinstance(snap, ParetoPosteriorSnapshot) for snap in result.pareto_posteriors
    )
    assert any(snap.pareto_optimal for snap in result.pareto_posteriors)


# ---------------------------------------------------------------------------
# 2. Content-Addressed SHA-256 Prompt-Cache Distillation
# ---------------------------------------------------------------------------


def test_distilled_prompt_cache_sha256_keys_and_hit_rate() -> None:
    base_key, sys_h, usr_h = DistilledPromptCache.compute_cache_key(
        model_slug=MODEL_SLUG_JEV_1_16_0,
        system_prompt="You are a calibrated S1 router.",
        user_prompt='{"task":"route-1"}',
        schema_version=PROMPT_CACHE_SCHEMA_VERSION,
    )
    assert len(base_key) == 64
    assert len(sys_h) == 64
    assert len(usr_h) == 64
    assert int(base_key, 16) >= 0

    diff_model, _, _ = DistilledPromptCache.compute_cache_key(
        model_slug=MODEL_SLUG_DEEPSEEK_FLOOR,
        system_prompt="You are a calibrated S1 router.",
        user_prompt='{"task":"route-1"}',
        schema_version=PROMPT_CACHE_SCHEMA_VERSION,
    )
    diff_system, _, _ = DistilledPromptCache.compute_cache_key(
        model_slug=MODEL_SLUG_JEV_1_16_0,
        system_prompt="You are a different S1 router.",
        user_prompt='{"task":"route-1"}',
        schema_version=PROMPT_CACHE_SCHEMA_VERSION,
    )
    diff_user, _, _ = DistilledPromptCache.compute_cache_key(
        model_slug=MODEL_SLUG_JEV_1_16_0,
        system_prompt="You are a calibrated S1 router.",
        user_prompt='{"task":"route-2"}',
        schema_version=PROMPT_CACHE_SCHEMA_VERSION,
    )
    diff_schema, _, _ = DistilledPromptCache.compute_cache_key(
        model_slug=MODEL_SLUG_JEV_1_16_0,
        system_prompt="You are a calibrated S1 router.",
        user_prompt='{"task":"route-1"}',
        schema_version="2.0",
    )

    distinct_keys = {base_key, diff_model, diff_system, diff_user, diff_schema}
    assert len(distinct_keys) == 5

    cache = DistilledPromptCache()
    assert (
        cache.get(
            model_slug=MODEL_SLUG_JEV_1_16_0,
            system_prompt="sys",
            user_prompt="usr",
        )
        is None
    )
    stored = cache.put(
        model_slug=MODEL_SLUG_JEV_1_16_0,
        system_prompt="sys",
        user_prompt="usr",
        payload={"scores": {"gemini_antigravity_sub": 0.91}},
    )
    assert isinstance(stored, DistilledPromptCacheEntry)
    hit = cache.get(
        model_slug=MODEL_SLUG_JEV_1_16_0,
        system_prompt="sys",
        user_prompt="usr",
    )
    assert hit is not None
    assert hit.payload["scores"]["gemini_antigravity_sub"] == pytest.approx(0.91)

    stats = cache.stats()
    assert isinstance(stats, PromptCacheStats)
    assert stats.hits == 1
    assert stats.misses == 1
    assert stats.stores == 1
    assert stats.entries == 1
    assert stats.hit_rate == pytest.approx(0.5)


def test_distilled_prompt_cache_file_durability_and_schema_isolation(
    tmp_path: Path,
) -> None:
    cache_file = tmp_path / "distilled_prompt_cache.json"
    writer = DistilledPromptCache(cache_path=cache_file, schema_version="1.0")
    writer.put(
        model_slug=MODEL_SLUG_JEV_1_16_0,
        system_prompt="s1-system",
        user_prompt="s1-user",
        payload={"topology": "sniper_fast_lane", "coupling_score": 0.1},
    )
    assert cache_file.exists()

    # Reload with matching schema_version -> cache hit.
    reloaded = DistilledPromptCache(cache_path=cache_file, schema_version="1.0")
    entry = reloaded.get(
        model_slug=MODEL_SLUG_JEV_1_16_0,
        system_prompt="s1-system",
        user_prompt="s1-user",
    )
    assert entry is not None
    assert entry.payload["topology"] == "sniper_fast_lane"

    # Reload with a newer schema_version -> stale entries ignored cleanly.
    upgraded = DistilledPromptCache(cache_path=cache_file, schema_version="2.0")
    stale_entry = upgraded.get(
        model_slug=MODEL_SLUG_JEV_1_16_0,
        system_prompt="s1-system",
        user_prompt="s1-user",
    )
    assert stale_entry is None
    assert upgraded.stats().entries == 0


def test_canonical_router_distilled_prompt_cache_integration(tmp_path: Path) -> None:
    cache = DistilledPromptCache(cache_path=tmp_path / "router_cache.json")
    advisor = _CountingSemanticAdvisor(
        {
            "gemini_antigravity_sub": 0.96,
            "openrouter_deepseek_floor": 0.42,
        },
        model_slug=MODEL_SLUG_JEV_1_16_0,
    )
    router = build_default_router(s1_advisor=advisor, prompt_cache=cache)
    request = CanonicalRouteRequest(
        task=ArbitrageTaskSignal(
            task_id="p36-cache-hit-test",
            semantic_class="architecture_review",
            complexity_bucket="high",
            repo_stack="python",
        ),
        capacities=_sample_capacities(),
        level="L1",
        role="reviewer",
    )

    first = router.route(request)
    assert first.prompt_cache_hit is False
    assert first.prompt_cache_key is not None
    assert len(first.prompt_cache_key) == 64
    assert advisor.calls == 1

    second = router.route(request)
    assert second.prompt_cache_hit is True
    assert second.prompt_cache_key == first.prompt_cache_key
    assert advisor.calls == 1
    assert router.prompt_cache_stats().hit_rate > 0.0


def test_evaluate_semantic_coupling_route_uses_distilled_prompt_cache() -> None:
    cache = DistilledPromptCache()
    calls = {"count": 0}

    def _jev_advisor(**kwargs: Any) -> dict[str, Any]:
        calls["count"] += 1
        assert kwargs["model"] == MODEL_SLUG_JEV_1_16_0
        return {
            "topology": "sniper_fast_lane",
            "requires_planner_council": False,
            "coupling_score": 0.15,
            "blast_radius": "isolated",
            "reason": "jev_s1_cached_verdict",
        }

    first = evaluate_semantic_coupling_route(
        target_paths=["fractalpus/routing/canonical_router.py"],
        jev_advisor=_jev_advisor,
        prompt_cache=cache,
    )
    second = evaluate_semantic_coupling_route(
        target_paths=["fractalpus/routing/canonical_router.py"],
        jev_advisor=_jev_advisor,
        prompt_cache=cache,
    )

    assert first.topology == "sniper_fast_lane"
    assert second.topology == "sniper_fast_lane"
    assert calls["count"] == 1
    assert cache.stats().hits >= 1


# ---------------------------------------------------------------------------
# 3. Zero Artificial Spend / Token / Entry Caps & Backwards Compatibility
# ---------------------------------------------------------------------------


def test_zero_artificial_caps_and_backwards_compatibility() -> None:
    cache = DistilledPromptCache()
    # Store 250 distinct prompts with no eviction or artificial entry cap.
    for idx in range(250):
        cache.put(
            model_slug=MODEL_SLUG_JEV_1_16_0,
            system_prompt="unbounded-distillation",
            user_prompt=f"prompt-{idx}",
            payload={"idx": idx},
        )
    assert cache.stats().entries == 250

    # Backwards-compatible CanonicalRouter instantiation without prompt_cache.
    router = CanonicalRouter()
    result = router.route(
        CanonicalRouteRequest(
            task=ArbitrageTaskSignal(
                task_id="p36-backcompat",
                estimated_input_tokens=500_000,
                estimated_output_tokens=100_000,
            ),
            capacities=_sample_capacities(),
        )
    )
    assert result.decision.selected_substrate in {
        "gemini_antigravity_sub",
        "openrouter_deepseek_floor",
    }
    assert result.s0_capacity_count == 2
    assert result.prompt_cache_hit is False
