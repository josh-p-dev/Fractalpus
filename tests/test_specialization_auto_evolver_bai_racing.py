"""Behavioral tests for fail-closed BAI racing and specialist auto-evolution (#5934)."""

from __future__ import annotations

import math
from typing import Any

import pytest

from fractalpus.specialization.auto_evolver import (
    _extract_holdout_score,
    evolve_specialist_variants_with_bai,
)
from fractalpus.specialization.bai_racing import (
    NormalMixtureBAIRacer,
    normal_mixture_cs_width,
    race_specialist_variants,
)

_BAD_REWARDS: list[Any] = [
    float("nan"),
    float("inf"),
    float("-inf"),
    True,
    False,
    "0.5",
    "bad",
    object(),
]


@pytest.mark.parametrize("bad_reward", _BAD_REWARDS)
def test_racer_record_rejects_non_finite_and_bool_rewards(bad_reward: Any) -> None:
    racer = NormalMixtureBAIRacer(["arm_a|a_1|python", "arm_b|a_1|python"], sigma=0.5)
    with pytest.raises(ValueError):
        racer.record("arm_a|a_1|python", bad_reward)
    stats = racer.arm_stats("arm_a|a_1|python")
    assert stats["n"] == 0
    assert stats["mean"] == 0.0


@pytest.mark.parametrize("bad_reward", _BAD_REWARDS)
def test_race_specialist_variants_rejects_non_finite_and_bool_rewards(bad_reward: Any) -> None:
    with pytest.raises(ValueError):
        race_specialist_variants(
            {
                "arm_a|a_1|python": [1.0, bad_reward, 0.9],
                "arm_b|a_1|python": [0.1, 0.2, 0.1],
            },
            sigma=0.25,
        )


@pytest.mark.parametrize("bad_reward", _BAD_REWARDS)
def test_extract_holdout_score_rejects_invalid_values(bad_reward: Any) -> None:
    with pytest.raises(ValueError):
        _extract_holdout_score({"holdout_score": bad_reward}, verified=True)


@pytest.mark.parametrize("bad_reward", _BAD_REWARDS)
def test_evolve_specialist_variants_rejects_invalid_holdout_rewards(bad_reward: Any) -> None:
    variants = [
        {"variant_id": "v_a|a_1|python", "state": "PROPOSED"},
        {"variant_id": "v_b|a_1|python", "state": "PROPOSED"},
    ]
    with pytest.raises(ValueError):
        evolve_specialist_variants_with_bai(
            variants,
            {
                "v_a|a_1|python": [0.9, bad_reward],
                "v_b|a_1|python": [0.1, 0.1],
            },
            sigma=0.2,
        )


@pytest.mark.parametrize(
    ("kwargs",),
    [
        ({"alpha": 0.0},),
        ({"alpha": 1.0},),
        ({"alpha": -0.05},),
        ({"alpha": 1.2},),
        ({"alpha": float("nan")},),
        ({"alpha": float("inf")},),
        ({"alpha": True},),
        ({"rho": 0.0},),
        ({"rho": -1.0},),
        ({"rho": float("nan")},),
        ({"rho": float("inf")},),
        ({"rho": False},),
        ({"sigma": 0.0},),
        ({"sigma": -0.5},),
        ({"sigma": float("nan")},),
        ({"sigma": float("-inf")},),
        ({"sigma": True},),
        ({"epsilon": -0.01},),
        ({"epsilon": float("nan")},),
        ({"epsilon": False},),
    ],
)
def test_bai_hyperparameter_validation_fail_closed(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        NormalMixtureBAIRacer(["a|a_1|py", "b|a_1|py"], **kwargs)
    with pytest.raises(ValueError):
        evolve_specialist_variants_with_bai([], {}, **kwargs)


def test_cs_width_and_race_are_deterministic_and_reproducible() -> None:
    w1 = normal_mixture_cs_width(15, sigma=0.4, rho=25.0, delta_prime=0.05)
    w2 = normal_mixture_cs_width(15, sigma=0.4, rho=25.0, delta_prime=0.05)
    assert math.isfinite(w1) and w1 > 0.0
    assert w1 == w2

    scores = {
        "strong|a_1|python": [0.95] * 25,
        "weak|a_1|python": [0.10] * 25,
    }
    ts = "2026-12-31T00:00:00Z"
    res1 = race_specialist_variants(scores, sigma=0.2, rho=20.0, alpha=0.05, now_utc=ts)
    res2 = race_specialist_variants(scores, sigma=0.2, rho=20.0, alpha=0.05, now_utc=ts)

    assert res1 == res2
    assert res1["verified"] is True
    assert res1["winner_arm_id"] == "strong|a_1|python"
    assert res1["eliminated_arms"] == ["weak|a_1|python"]
    assert len(res1["retirement_receipts"]) == 1
    assert res1["retirement_receipts"][0]["arm_id"] == "weak|a_1|python"
    assert res1["retirement_receipts"][0]["receipt_sha256"]


def test_evolve_specialist_variants_promotes_winner_and_retires_dominated() -> None:
    variants = [
        {"variant_id": "v_good|a_1|python", "state": "SHADOW_EVAL"},
        {"variant_id": "v_bad|a_1|python", "state": "ACTIVE"},
    ]
    metrics = {
        "v_good|a_1|python": [0.96] * 25,
        "v_bad|a_1|python": [0.12] * 25,
    }
    res = evolve_specialist_variants_with_bai(
        variants,
        metrics,
        sigma=0.2,
        rho=20.0,
        alpha=0.05,
        now_utc="2026-12-31T00:00:00Z",
    )
    assert res["verified"] is True
    assert res["winner_id"] == "v_good|a_1|python"
    assert res["promoted_ids"] == ["v_good|a_1|python"]
    assert res["retired_ids"] == ["v_bad|a_1|python"]
    by_id = {v["variant_id"]: v for v in res["variants"]}
    assert by_id["v_good|a_1|python"]["state"] == "ACTIVE"
    assert by_id["v_bad|a_1|python"]["state"] == "RETIRED"
    assert by_id["v_bad|a_1|python"]["bai_retirement_receipt"]["arm_id"] == "v_bad|a_1|python"
