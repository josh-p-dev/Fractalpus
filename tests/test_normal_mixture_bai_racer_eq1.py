"""Behavioral-delta tests for Issue #3378 (REV81-D3-E5-S10):

Exact Equation 1 Normal-Mixture Confidence-Sequence BAI Racer & bandit.py integration.
1. Exact Eq. 1 radius math (rho=30.0, K=1024 -> delta'=alpha/1023, monotonicity, input validation).
2. Anytime-valid elimination emits tamper-evident BAIEliminationReceiptV1 receipts while
   non-dominated arms survive; Placebo-beaten arms log to negative_ledger.jsonl.
3. calibrate_sigma_from_pilot & epsilon-best stopping edge cases (K=1, equal means, small pilot).
4. ContextualSpecializationBandit live bai_race integration, persistence, and backward compatibility.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pytest

from fractalpus.specialization.bai_racing import (
    DEFAULT_BAI_ALPHA,
    DEFAULT_BAI_RHO,
    BAIEliminationReceiptV1,
    NormalMixtureBAIRacer,
    calibrate_sigma_from_pilot,
    format_bai_arm_key,
    normal_mixture_cs_width,
    validate_bai_context_key,
)
from fractalpus.specialization.bandit import (
    ContextualSpecializationBandit,
    default_cold_start_priors,
)


def _expected_eq1_width(n: int, *, sigma: float, rho: float, delta_prime: float) -> float:
    return sigma * math.sqrt(((n + rho) / (n * n)) * math.log((n + rho) / (rho * (delta_prime**2))))


def _canonical_receipt_digest(receipt: BAIEliminationReceiptV1) -> str:
    payload = receipt.to_dict()
    payload.pop("receipt_sha256", None)
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Exact Eq. 1 Radius Math (K=1024 -> delta'=alpha/1023, rho=30.0)
# ---------------------------------------------------------------------------


def test_eq1_radius_matches_closed_form_for_k1024_and_rho30() -> None:
    assert DEFAULT_BAI_RHO == 30.0
    alpha = DEFAULT_BAI_ALPHA
    k = 1024
    expected_delta_prime = alpha / 1023.0
    sigma = 2.5

    arm_ids = [format_bai_arm_key(f"pair_{i:04d}", "a_2", "eq1_math") for i in range(k)]
    racer = NormalMixtureBAIRacer(arm_ids, sigma=sigma, rho=DEFAULT_BAI_RHO, alpha=alpha)
    assert racer.k == 1024
    assert racer.delta_prime == pytest.approx(expected_delta_prime, rel=1e-15)

    for n in (1, 2, 10, 30, 100, 500):
        expected = _expected_eq1_width(
            n,
            sigma=sigma,
            rho=30.0,
            delta_prime=expected_delta_prime,
        )
        assert racer.width_for(n) == pytest.approx(expected, rel=1e-12)
        assert normal_mixture_cs_width(
            n, sigma=sigma, rho=30.0, delta_prime=expected_delta_prime
        ) == pytest.approx(expected, rel=1e-12)

    # Monotonically shrinks as sample size n grows
    assert racer.width_for(100) < racer.width_for(30) < racer.width_for(10) < racer.width_for(1)
    # Tighter delta_prime widens the confidence sequence
    w_tight = normal_mixture_cs_width(25, sigma=sigma, rho=30.0, delta_prime=alpha / 1023.0)
    w_loose = normal_mixture_cs_width(25, sigma=sigma, rho=30.0, delta_prime=alpha / 2.0)
    assert w_tight > w_loose


def test_eq1_radius_rejects_invalid_parameters() -> None:
    with pytest.raises(ValueError):
        normal_mixture_cs_width(0, sigma=1.0, rho=30.0, delta_prime=0.05)
    with pytest.raises(ValueError):
        normal_mixture_cs_width(10, sigma=0.0, rho=30.0, delta_prime=0.05)
    with pytest.raises(ValueError):
        normal_mixture_cs_width(10, sigma=1.0, rho=0.0, delta_prime=0.05)
    with pytest.raises(ValueError):
        normal_mixture_cs_width(10, sigma=1.0, rho=30.0, delta_prime=0.0)
    with pytest.raises(ValueError):
        normal_mixture_cs_width(10, sigma=1.0, rho=30.0, delta_prime=1.0)


# ---------------------------------------------------------------------------
# 2. Anytime-Valid Elimination, Receipts & Non-Dominated Survival
# ---------------------------------------------------------------------------


def test_anytime_valid_elimination_emits_verifiable_receipts_and_keeps_survivors(
    tmp_path: Path,
) -> None:
    neg_ledger = tmp_path / ".ops" / "specialization" / "negative_ledger.jsonl"
    arm_strong_a = format_bai_arm_key("+++++__+-+-+", "a_2", "code_review")
    arm_strong_b = format_bai_arm_key("++-++__+-+-+", "a_2", "code_review")
    arm_placebo = format_bai_arm_key("+++++__+++++", "a_2", "code_review")
    arm_weak = format_bai_arm_key("-----__-----", "a_2", "code_review")

    racer = NormalMixtureBAIRacer(
        [arm_strong_a, arm_strong_b, arm_weak],
        sigma=0.05,
        rho=DEFAULT_BAI_RHO,
        alpha=DEFAULT_BAI_ALPHA,
        placebo_arm_id=arm_placebo,
        negative_ledger_path=neg_ledger,
    )

    assert set(racer.active_arms) == {arm_strong_a, arm_strong_b, arm_placebo, arm_weak}

    for _ in range(25):
        racer.record(arm_strong_a, 0.92)
        racer.record(arm_strong_b, 0.91)
        racer.record(arm_placebo, 0.88)
        racer.record(arm_weak, 0.05)

    # Weak arm is eliminated; two close strong arms survive (no premature collapse).
    assert arm_weak in racer.eliminated_arms
    assert arm_strong_a in racer.active_arms
    assert arm_strong_b in racer.active_arms
    assert racer.winner is None

    weak_receipts = [r for r in racer.elimination_receipts if r.arm_id == arm_weak]
    assert len(weak_receipts) == 1
    rcpt = weak_receipts[0]
    assert isinstance(rcpt, BAIEliminationReceiptV1)
    assert rcpt.previous_status == "ACTIVE"
    assert rcpt.new_status == "ELIMINATED"
    assert rcpt.beaten_by_placebo is True
    assert rcpt.receipt_sha256 == _canonical_receipt_digest(rcpt)

    # Round-trip receipt dict -> object (to_dict rounds floats to 6 decimal places)
    roundtripped = BAIEliminationReceiptV1.from_dict(rcpt.to_dict())
    assert roundtripped.arm_id == rcpt.arm_id
    assert roundtripped.leader_arm_id == rcpt.leader_arm_id
    assert roundtripped.beaten_by_placebo == rcpt.beaten_by_placebo
    assert roundtripped.receipt_sha256 == rcpt.receipt_sha256
    assert roundtripped.arm_width == pytest.approx(rcpt.arm_width, abs=1e-6)
    assert roundtripped.leader_width == pytest.approx(rcpt.leader_width, abs=1e-6)

    # Negative ledger records the Placebo-beaten elimination
    assert neg_ledger.is_file()
    rows = [json.loads(line) for line in neg_ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(row["arm_id"] == arm_weak and row["beaten_by_placebo"] is True for row in rows)


def test_asynchronous_arm_observations_eliminate_clearly_dominated_arm() -> None:
    arm_fast = format_bai_arm_key("+++++__+-+-+", "a_2", "async_eval")
    arm_slow = format_bai_arm_key("-----__-----", "a_2", "async_eval")
    racer = NormalMixtureBAIRacer([arm_fast, arm_slow], sigma=0.04, rho=30.0, alpha=0.05)

    for _ in range(30):
        racer.record(arm_fast, 0.95)
    for _ in range(15):
        racer.record(arm_slow, 0.10)

    assert arm_slow in racer.eliminated_arms
    assert racer.winner == arm_fast


# ---------------------------------------------------------------------------
# 3. Pilot Sigma Calibration & Epsilon-Best Stopping Edge Cases
# ---------------------------------------------------------------------------


def test_calibrate_sigma_from_pilot_edge_cases() -> None:
    # Empty or single-sample pilot falls back safely to positive finite 1.0
    assert calibrate_sigma_from_pilot([]) == 1.0
    assert calibrate_sigma_from_pilot([0.5]) == 1.0
    assert calibrate_sigma_from_pilot([float("nan"), float("inf")]) == 1.0

    # Constant samples yield small positive floor rather than zero
    assert calibrate_sigma_from_pilot([3.0, 3.0, 3.0, 3.0]) == pytest.approx(1e-3)

    # Heavy-tailed pilot inflates sigma above normal-like pilot
    compact = [0.50, 0.51, 0.49, 0.50, 0.52, 0.48, 0.50, 0.51]
    heavy = [0.50] * 18 + [5.0, -4.0]
    sigma_compact = calibrate_sigma_from_pilot(compact)
    sigma_heavy = calibrate_sigma_from_pilot(heavy)
    assert math.isfinite(sigma_compact) and sigma_compact > 0.0
    assert sigma_heavy > sigma_compact

    # Grouped mapping calibration ignores bools/non-finite values
    grouped = {"a": [0.1, 0.2, 0.3, True], "b": [0.5, 0.8, 0.65, float("nan")]}  # type: ignore[list-item]
    sigma_grp = calibrate_sigma_from_pilot(grouped)
    assert math.isfinite(sigma_grp) and sigma_grp > 0.0


def test_single_arm_k1_and_equal_means_epsilon_stopping() -> None:
    solo_arm = format_bai_arm_key("+++++__+-+-+", "a_2", "solo_eval")
    solo = NormalMixtureBAIRacer([solo_arm], sigma=0.2, rho=30.0, alpha=0.05)
    assert solo.k == 1
    assert solo.delta_prime == pytest.approx(0.05)
    assert solo.winner == solo_arm

    arm_a = format_bai_arm_key("+++++__+-+-+", "a_2", "tie_eval")
    arm_b = format_bai_arm_key("++-++__+-+-+", "a_2", "tie_eval")

    # With epsilon=0.0, equal means never falsely eliminate or stop.
    strict_tie = NormalMixtureBAIRacer([arm_a, arm_b], sigma=0.1, epsilon=0.0)
    for _ in range(25):
        strict_tie.record(arm_a, 0.50)
        strict_tie.record(arm_b, 0.50)
    assert strict_tie.eliminated_arms == ()
    assert strict_tie.winner is None

    # With epsilon>0.0, equal means stop once CI width drops within epsilon.
    eps_tie = NormalMixtureBAIRacer([arm_a, arm_b], sigma=0.05, epsilon=0.25)
    stopped = False
    for _ in range(60):
        eps_tie.record(arm_a, 0.50)
        out = eps_tie.record(arm_b, 0.50)
        if out["stopped"]:
            stopped = True
            break
    assert stopped is True
    assert eps_tie.winner in {arm_a, arm_b}
    assert eps_tie.eliminated_arms == ()


def test_context_key_rejects_global_laundering() -> None:
    with pytest.raises(ValueError):
        validate_bai_context_key("builder", "a_2", "general")
    with pytest.raises(ValueError):
        validate_bai_context_key("worker", "a_1", "general")
    with pytest.raises(ValueError):
        validate_bai_context_key("*", "a_2", "routing")


# ---------------------------------------------------------------------------
# 4. ContextualSpecializationBandit Live bai_race & Backward Compatibility
# ---------------------------------------------------------------------------


def test_bandit_live_bai_race_integration_and_persistence(tmp_path: Path) -> None:
    bandit = ContextualSpecializationBandit(algorithm="bai_race", seed=7)
    assert bandit.algorithm == "bai_race"
    assert bandit.policy_mode == "active"

    racer = bandit.register_dyad_race(
        position_slot="a_2",
        task_family="eq1_integration",
        dyad_pair_ids=["+++++__+-+-+", "-----__-----"],
        sigma=0.05,
        placebo_pair_id="+++++__+++++",
    )
    assert len(racer.active_arms) == 3

    for _ in range(25):
        bandit.observe_dyad_outcome(
            "+++++",
            "+-+-+",
            0.95,
            position_slot="a_2",
            task_family="eq1_integration",
        )
        bandit.observe_dyad_outcome(
            "-----",
            "-----",
            0.05,
            position_slot="a_2",
            task_family="eq1_integration",
        )
        bandit.observe_dyad_outcome(
            "+++++",
            "+++++",
            0.50,
            position_slot="a_2",
            task_family="eq1_integration",
        )

    assert bandit.select_active_dyad(position_slot="a_2", task_family="eq1_integration") == (
        "+++++__+-+-+|a_2|eq1_integration"
    )

    # Unverified behavior receives 0.0 effective reward rather than inflated credit.
    res_unverified = bandit.observe_dyad_outcome(
        "+++++",
        "+++++",
        1.0,
        position_slot="a_2",
        task_family="eq1_unverified",
        utilized_behavior_verified=False,
    )
    assert res_unverified["mean"] == 0.0

    # Save / load round-trip preserves active BAI racer state.
    state_path = tmp_path / "bandit_state.json"
    bandit.save(state_path)
    loaded = ContextualSpecializationBandit.load(state_path)
    assert loaded.algorithm == "bai_race"
    assert loaded.select_active_dyad(position_slot="a_2", task_family="eq1_integration") == (
        "+++++__+-+-+|a_2|eq1_integration"
    )


def test_bandit_backward_compatibility_for_thompson_ucb_and_ranking() -> None:
    priors = default_cold_start_priors()
    assert len(priors) > 0

    for algo in ("thompson", "ucb", "hybrid", "bai_race"):
        b = ContextualSpecializationBandit(algorithm=algo, seed=11)
        st = b.observe("builder", 0.9, overlay_ids=("ov_a",), model_tier="worker", task_family="rust")
        assert st.n_observations == 1
        ranked = b.rank_combinations(
            [
                {"role": "builder", "overlay_ids": ("ov_a",), "model_tier": "worker"},
                {"role": "verifier", "overlay_ids": ("ov_b",), "model_tier": "l3"},
            ],
            task_family="rust",
        )
        assert len(ranked) == 2
        assert all(math.isfinite(c.score) for c in ranked)
