"""Behavioral tests for VR-3 (#5863): Thompson bandit determinism & canonical ban enforcement."""

from __future__ import annotations

import math
import random

import pytest

from fractalpus._paths import load_plugin_script
from fractalpus.routing._model_slugs import MODEL_SLUG_JEV_1_16_0
from fractalpus.routing.canonical_router import (
    DistilledPromptCache,
    _CachingSemanticAdvisorAdapter,
    assert_model_not_banned,
)
from fractalpus.routing.thompson_bandit import (
    BanditObservation,
    ContextualThompsonBandit,
    EmpiricalOutcomeReceipt,
)

_config_loader = load_plugin_script("config_loader")


def test_select_is_deterministic_with_explicit_seed() -> None:
    bandit = ContextualThompsonBandit()
    first = bandit.select(
        level="L2",
        role="builder",
        complexity_bucket="medium",
        seed=42,
        emit_ledger=False,
    )
    second = bandit.select(
        level="L2",
        role="builder",
        complexity_bucket="medium",
        seed=42,
        emit_ledger=False,
    )
    assert first.selected_gear == second.selected_gear
    assert first.sampled_pass_prob == second.sampled_pass_prob
    assert first.sampled_utility == second.sampled_utility


def test_select_default_seed_is_deterministic() -> None:
    b1 = ContextualThompsonBandit(seed=1337)
    b2 = ContextualThompsonBandit(seed=1337)
    s1 = b1.select(level="L2", role="builder", complexity_bucket="medium", emit_ledger=False)
    s2 = b2.select(level="L2", role="builder", complexity_bucket="medium", emit_ledger=False)
    assert s1.selected_gear == s2.selected_gear
    assert s1.sampled_pass_prob == s2.sampled_pass_prob
    assert s1.sampled_utility == s2.sampled_utility


def test_select_isolated_from_global_random_state() -> None:
    bandit = ContextualThompsonBandit()
    random.seed(999)
    expected_next = random.random()

    random.seed(999)
    sel_a = bandit.select(
        level="L2",
        role="builder",
        complexity_bucket="high",
        seed=7,
        emit_ledger=False,
    )
    actual_next = random.random()
    assert actual_next == expected_next

    random.seed(123456)
    _ = [random.random() for _ in range(10)]
    sel_b = bandit.select(
        level="L2",
        role="builder",
        complexity_bucket="high",
        seed=7,
        emit_ledger=False,
    )
    assert sel_a.selected_gear == sel_b.selected_gear
    assert sel_a.sampled_pass_prob == sel_b.sampled_pass_prob
    assert sel_a.sampled_utility == sel_b.sampled_utility


@pytest.mark.parametrize(
    "bad_value",
    [math.nan, math.inf, -math.inf, 0.0, -1.0, True],
)
def test_init_rejects_invalid_priors_fail_closed(bad_value: object) -> None:
    with pytest.raises(ValueError, match="prior_alpha"):
        ContextualThompsonBandit(prior_alpha=bad_value)
    with pytest.raises(ValueError, match="prior_beta"):
        ContextualThompsonBandit(prior_beta=bad_value)


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, -0.01, False])
@pytest.mark.parametrize(
    "param",
    ["cost_floor", "latency_floor", "utility_floor", "cost_weight", "latency_weight"],
)
def test_init_rejects_invalid_weights_and_floors(param: str, bad_value: object) -> None:
    with pytest.raises(ValueError, match=param):
        ContextualThompsonBandit(**{param: bad_value})


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, -0.5])
def test_observe_rejects_invalid_cost_and_latency(bad_value: float) -> None:
    bandit = ContextualThompsonBandit()
    with pytest.raises(ValueError, match="cost_usd"):
        bandit.observe(
            BanditObservation(
                gear="eco",
                level="L2",
                role="builder",
                complexity_bucket="low",
                repo_stack="python",
                pass_at_1=True,
                cost_usd=bad_value,
            )
        )
    with pytest.raises(ValueError, match="latency_s"):
        bandit.observe(
            BanditObservation(
                gear="eco",
                level="L2",
                role="builder",
                complexity_bucket="low",
                repo_stack="python",
                pass_at_1=True,
                latency_s=bad_value,
            )
        )


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, -1.0])
def test_empirical_receipt_rejects_invalid_metrics(bad_value: float) -> None:
    with pytest.raises(ValueError, match="verified_cost_usd"):
        EmpiricalOutcomeReceipt(gear="eco", pass_at_1=True, verified_cost_usd=bad_value)
    with pytest.raises(ValueError, match="latency_ms"):
        EmpiricalOutcomeReceipt(gear="eco", pass_at_1=True, latency_ms=bad_value)
    with pytest.raises(ValueError, match="duration_s"):
        EmpiricalOutcomeReceipt(gear="eco", pass_at_1=True, duration_s=bad_value)
    with pytest.raises(ValueError, match="quality_score"):
        EmpiricalOutcomeReceipt(gear="eco", pass_at_1=True, quality_score=bad_value)


def test_select_rejects_invalid_seed_and_overrides() -> None:
    bandit = ContextualThompsonBandit()
    with pytest.raises(ValueError, match="seed"):
        bandit.select(
            level="L2",
            role="builder",
            complexity_bucket="medium",
            seed="not-an-int",  # type: ignore[arg-type]
            emit_ledger=False,
        )
    with pytest.raises(ValueError, match="cost_weight"):
        bandit.select(
            level="L2",
            role="builder",
            complexity_bucket="medium",
            cost_weight=math.nan,
            emit_ledger=False,
        )
    with pytest.raises(ValueError, match="latency_weight"):
        bandit.select(
            level="L2",
            role="builder",
            complexity_bucket="medium",
            latency_weight=-1.0,
            emit_ledger=False,
        )


def test_canonical_router_rejects_banned_models_fail_closed() -> None:
    banned_sample = f"vendor/{_config_loader.CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS[0]}-test"
    with pytest.raises(ValueError, match="banned"):
        assert_model_not_banned(banned_sample)

    cache = DistilledPromptCache()
    with pytest.raises(ValueError, match="banned"):
        cache.put(
            model_slug=banned_sample,
            system_prompt="sys",
            user_prompt="usr",
            payload={"scores": {}},
        )

    class _FakeBannedAdvisor:
        model_slug = banned_sample

        def score_substrates(self, task: object, capacities: object) -> dict[str, float]:
            return {}

    with pytest.raises(ValueError, match="banned"):
        _CachingSemanticAdvisorAdapter(_FakeBannedAdvisor(), cache)


def test_canonical_router_allows_valid_canonical_slug() -> None:
    assert_model_not_banned(MODEL_SLUG_JEV_1_16_0)
    cache = DistilledPromptCache()
    entry = cache.put(
        model_slug=MODEL_SLUG_JEV_1_16_0,
        system_prompt="sys",
        user_prompt="usr",
        payload={"scores": {"primary": 1.0}},
    )
    assert entry.model_slug == MODEL_SLUG_JEV_1_16_0
