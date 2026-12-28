"""Red-team falsification tests for Online Conformal Risk Control & GRAPA E-Process.

Covers:
1. F_{t-1}-measurability / no-lookahead bit-identity.
2. Ville's inequality empirical Type-I error bound under continuous optional peeking.
3. Abrupt covariate-shift detection, continuous non-reset log-wealth, and regime receipts.
4. Horvitz-Thompson IPW unbiasedness, propensity validation, and selective-label Ville bound.
5. Dynamic Mondrian strata and opt-in wiring into verifier_brier_engine & capability_ledger.jsonl.
"""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import pytest

from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
)
from fractalpus.epistemic_calibration import (
    ConformalDecision,
    GRAPAEProcess,
    GRAPAStepReceipt,
    OnlineConformalCRC,
    RegimeChangeReceipt,
    build_decision_envelope,
    weighted_verifier_vote,
)


# ---------------------------------------------------------------------------
# 1. F_{t-1}-measurability / No-lookahead falsification
# ---------------------------------------------------------------------------


def test_lambda_1_is_strictly_zero() -> None:
    proc = GRAPAEProcess(alpha=0.1, delta=0.05, lambda_max=0.5, domain="t1-check")
    assert proc.compute_predictable_lambda() == 0.0
    assert proc.compute_predictable_lambda(propensity=0.25) == 0.0

    receipt = proc.update(1.0, propensity=1.0, observed=True)
    assert isinstance(receipt, GRAPAStepReceipt)
    assert receipt.step == 1
    assert receipt.lambda_t == 0.0
    assert receipt.log_wealth_before == 0.0
    assert receipt.log_wealth_after == 0.0
    assert receipt.e_value == 1.0


def test_no_lookahead_bit_identical_lambda_under_wild_loss_perturbation() -> None:
    history = [
        (0.0, 1.0, True),
        (1.0, 1.0, True),
        (0.25, 0.8, True),
        (0.0, 0.5, False),
        (0.9, 0.6, True),
        (0.4, 1.0, True),
        (1.0, 0.4, True),
    ]
    proc_a = GRAPAEProcess(alpha=0.1, delta=0.05, lambda_max=0.5, domain="lookahead-a")
    proc_b = GRAPAEProcess(alpha=0.1, delta=0.05, lambda_max=0.5, domain="lookahead-b")

    for loss, prop, obs in history:
        lam_a = proc_a.compute_predictable_lambda(propensity=prop)
        lam_b = proc_b.compute_predictable_lambda(propensity=prop)
        assert lam_a == lam_b

        ra = proc_a.update(loss, propensity=prop, observed=obs)
        rb = proc_b.update(loss, propensity=prop, observed=obs)
        assert ra.lambda_t == lam_a
        assert rb.lambda_t == lam_b
        assert ra.lambda_t == rb.lambda_t
        assert ra.log_wealth_after == rb.log_wealth_after

    # At step t, perturb L_t wildly (0.0 vs 1.0) across multiple propensities.
    for prop in (1.0, 0.5, 0.25):
        pa = GRAPAEProcess(alpha=0.1, delta=0.05, lambda_max=0.5, domain="perturb-a")
        pb = GRAPAEProcess(alpha=0.1, delta=0.05, lambda_max=0.5, domain="perturb-b")
        for loss, p_hist, obs in history:
            pa.update(loss, propensity=p_hist, observed=obs)
            pb.update(loss, propensity=p_hist, observed=obs)

        predicted_a = pa.compute_predictable_lambda(propensity=prop)
        predicted_b = pb.compute_predictable_lambda(propensity=prop)
        assert predicted_a == predicted_b

        ra = pa.update(0.0, propensity=prop, observed=True)
        rb = pb.update(1.0, propensity=prop, observed=True)
        assert ra.lambda_t == rb.lambda_t == predicted_a
        assert ra.log_wealth_before == rb.log_wealth_before
        # Different realized losses must move log_wealth apart when lambda_t > 0.
        assert ra.lambda_t > 0.0
        assert ra.log_wealth_after < rb.log_wealth_after


def test_no_lookahead_chain_continuity_across_steps() -> None:
    rng = random.Random(20261228)
    proc = GRAPAEProcess(alpha=0.15, delta=0.05, lambda_max=0.5, domain="chain")
    prev_wealth = 0.0
    for step in range(1, 31):
        prop = rng.choice([0.3, 0.5, 0.8, 1.0])
        observed = rng.random() < prop
        loss = float(rng.random() < 0.25)
        pred_lam = proc.compute_predictable_lambda(propensity=prop)
        rec = proc.update(loss, propensity=prop, observed=observed)
        assert rec.step == step
        assert rec.lambda_t == pred_lam
        assert rec.log_wealth_before == prev_wealth
        assert math.isfinite(rec.log_wealth_after)
        assert math.isfinite(rec.e_value)
        assert rec.threshold_log_wealth == pytest.approx(math.log(1.0 / 0.05))
        prev_wealth = rec.log_wealth_after


# ---------------------------------------------------------------------------
# 2. Ville's inequality empirical Type-I error bound
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "true_rate,seed",
    [
        (0.10, 1001),  # Boundary null: E[L_t] == alpha
        (0.04, 1002),  # Strict null: E[L_t] < alpha
    ],
)
def test_villes_inequality_type_i_error_bernoulli_null(true_rate: float, seed: int) -> None:
    alpha = 0.10
    delta = 0.05
    n_trials = 300
    horizon = 120
    rng = random.Random(seed)

    false_alarms = 0
    for _ in range(n_trials):
        proc = GRAPAEProcess(alpha=alpha, delta=delta, lambda_max=0.5, domain="null")
        alarmed = False
        for _t in range(horizon):
            loss = 1.0 if rng.random() < true_rate else 0.0
            rec = proc.update(loss, propensity=1.0, observed=True)
            if rec.alarm_triggered:
                alarmed = True
                break
        if alarmed:
            false_alarms += 1

    empirical_rate = false_alarms / n_trials
    assert empirical_rate <= delta, (
        f"Ville bound violated: empirical false-alarm rate {empirical_rate:.4f} > delta={delta} "
        f"(true_rate={true_rate}, n_trials={n_trials}, horizon={horizon})"
    )


def test_villes_inequality_type_i_error_continuous_null() -> None:
    alpha = 0.20
    delta = 0.05
    n_trials = 250
    horizon = 100
    rng = random.Random(202604)

    false_alarms = 0
    for _ in range(n_trials):
        proc = GRAPAEProcess(alpha=alpha, delta=delta, lambda_max=0.5, domain="continuous-null")
        alarmed = False
        for _t in range(horizon):
            # Beta(1, 4) has mean 0.20 == alpha and support [0, 1].
            loss = rng.betavariate(1.0, 4.0)
            rec = proc.update(loss)
            if rec.alarm_triggered:
                alarmed = True
                break
        if alarmed:
            false_alarms += 1

    assert (false_alarms / n_trials) <= delta


def test_dual_safe_certification_under_low_loss_stream() -> None:
    alpha = 0.20
    delta = 0.05
    rng = random.Random(4242)
    proc = GRAPAEProcess(alpha=alpha, delta=delta, lambda_max=0.5, domain="safe-stream")

    ever_alarmed = False
    ever_certified = False
    for _ in range(150):
        loss = 1.0 if rng.random() < 0.01 else 0.0
        rec = proc.update(loss)
        ever_alarmed = ever_alarmed or rec.alarm_triggered
        ever_certified = ever_certified or rec.safe_certified

    assert not ever_alarmed
    assert ever_certified


# ---------------------------------------------------------------------------
# 3. Abrupt covariate-shift adaptation
# ---------------------------------------------------------------------------


def test_abrupt_covariate_shift_detection_and_continuous_wealth() -> None:
    alpha = 0.10
    delta = 0.05
    gamma = 0.05
    rng = random.Random(7777)

    crc = OnlineConformalCRC(
        alpha=alpha,
        delta=delta,
        gamma=gamma,
        exp_decay=0.95,
        initial_tau=0.4,
        lambda_max=0.5,
    )
    domain = "shift_detector"
    pre_tau_values: list[float] = []
    receipts: list[GRAPAStepReceipt] = []

    # Pre-shift: low defect rate (0.05) for 40 steps.
    for _ in range(40):
        loss = 1.0 if rng.random() < 0.05 else 0.0
        receipts.append(crc.update(domain, loss))
        pre_tau_values.append(crc.predict_threshold(domain))

    pre_decision = crc.calibrate_jev_outcome(0.60, domain=domain)
    pre_abstention_width = pre_decision.abstention_width
    pre_tau = crc.predict_threshold(domain)

    # Abrupt shift: defect rate jumps 7x (0.05 -> 0.35) for 120 steps.
    for _ in range(120):
        loss = 1.0 if rng.random() < 0.35 else 0.0
        receipts.append(crc.update(domain, loss))

    post_stratum = crc.get_stratum(domain)
    post_decision = crc.calibrate_jev_outcome(0.60, domain=domain)

    # Drift detected rapidly and alarm triggered.
    assert post_stratum["alarm_triggered"] is True
    first_alarm_step = next(r.step for r in receipts if r.alarm_triggered)
    assert first_alarm_step > 40
    assert first_alarm_step <= 140

    # RegimeChangeReceipt emitted explicitly with valid schema.
    assert len(crc.regime_receipts) >= 1
    first_regime = crc.regime_receipts[0]
    assert isinstance(first_regime, RegimeChangeReceipt)
    assert first_regime.domain == domain
    assert first_regime.regime_id >= 1
    assert first_regime.step == first_alarm_step
    assert first_regime.log_wealth_at_transition >= math.log(1.0 / delta)
    assert first_regime.cumulative_max_log_wealth >= first_regime.log_wealth_at_transition
    assert first_regime.ts_utc
    rdict = first_regime.to_dict()
    assert rdict["domain"] == domain
    assert rdict["regime_id"] == first_regime.regime_id

    # Wealth history is continuous: NEVER silently reset to 0.
    for i in range(1, len(receipts)):
        assert receipts[i].log_wealth_before == receipts[i - 1].log_wealth_after

    # Threshold tau and abstention band widen after covariate shift.
    assert post_stratum["tau"] > pre_tau
    assert post_decision.abstention_width >= pre_abstention_width
    assert post_decision.alarm_triggered is True
    assert post_decision.decision in ("escalate", "hold")


# ---------------------------------------------------------------------------
# 4. IPW unbiasedness / selective-label propensity
# ---------------------------------------------------------------------------


def test_ipw_effective_loss_and_propensity_logged() -> None:
    proc = GRAPAEProcess(alpha=0.1, delta=0.05, lambda_max=0.5, domain="ipw-log", ipw_clip_min=0.1)

    r1 = proc.update(0.4, propensity=1.0, observed=True)
    assert r1.propensity == 1.0
    assert r1.effective_loss == 0.4

    r2 = proc.update(0.4, propensity=0.5, observed=True)
    assert r2.propensity == 0.5
    assert r2.effective_loss == pytest.approx(0.8)

    r3 = proc.update(0.9, propensity=0.5, observed=False)
    assert r3.propensity == 0.5
    assert r3.effective_loss == 0.0

    # Propensity below ipw_clip_min gets clipped in effective_loss denominator.
    r4 = proc.update(0.2, propensity=0.01, observed=True)
    assert r4.propensity == 0.01
    assert r4.effective_loss == pytest.approx(0.2 / 0.1)


@pytest.mark.parametrize(
    "bad_prop",
    [0.0, -0.01, -1.0, 1.0001, 2.0, True, False, float("nan"), float("inf"), float("-inf")],
)
def test_invalid_propensity_rejected(bad_prop: object) -> None:
    proc = GRAPAEProcess(alpha=0.1, delta=0.05)
    with pytest.raises(ValueError):
        proc.compute_predictable_lambda(propensity=bad_prop)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        proc.update(0.5, propensity=bad_prop)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_loss",
    [-0.01, 1.01, True, False, float("nan"), float("inf"), float("-inf")],
)
def test_invalid_loss_rejected(bad_loss: object) -> None:
    proc = GRAPAEProcess(alpha=0.1, delta=0.05)
    with pytest.raises(ValueError):
        proc.update(bad_loss)  # type: ignore[arg-type]


def test_constructor_validation() -> None:
    with pytest.raises(ValueError):
        GRAPAEProcess(alpha=0.0)
    with pytest.raises(ValueError):
        GRAPAEProcess(alpha=1.0)
    with pytest.raises(ValueError):
        GRAPAEProcess(delta=0.0)
    with pytest.raises(ValueError):
        GRAPAEProcess(delta=1.0)
    with pytest.raises(ValueError):
        GRAPAEProcess(lambda_max=0.0)
    with pytest.raises(ValueError):
        GRAPAEProcess(ipw_clip_min=0.0)
    with pytest.raises(ValueError):
        GRAPAEProcess(domain="")
    with pytest.raises(ValueError):
        GRAPAEProcess(alpha=True)  # type: ignore[arg-type]


def test_villes_bound_preserved_under_selective_label_ipw() -> None:
    alpha = 0.10
    delta = 0.05
    p_obs = 0.5
    n_trials = 250
    horizon = 120
    rng = random.Random(9001)

    false_alarms = 0
    for _ in range(n_trials):
        proc = GRAPAEProcess(alpha=alpha, delta=delta, lambda_max=0.5, domain="ipw-null")
        alarmed = False
        for _t in range(horizon):
            true_loss = 1.0 if rng.random() < alpha else 0.0
            observed = rng.random() < p_obs
            rec = proc.update(true_loss if observed else 0.0, propensity=p_obs, observed=observed)
            if rec.alarm_triggered:
                alarmed = True
                break
        if alarmed:
            false_alarms += 1

    assert (false_alarms / n_trials) <= delta


# ---------------------------------------------------------------------------
# 5. Dynamic Mondrian strata & consumer wiring
# ---------------------------------------------------------------------------


def test_dynamic_mondrian_strata_arbitrary_domains_and_isolation() -> None:
    crc = OnlineConformalCRC(alpha=0.1, delta=0.05, gamma=0.05, initial_tau=0.5)
    novel_domains = [
        "quantum_routing_v9",
        "biosafety/wetlab:alpha",
        "custom.domain-42",
        "日本語ドメイン",
    ]
    for dom in novel_domains:
        crc.update(dom, 0.0)

    listed = crc.list_domains()
    for dom in novel_domains:
        assert dom in listed

    # Mutating one domain heavily must not affect any other domain.
    baseline_other = crc.get_stratum("quantum_routing_v9")["log_wealth"]
    for _ in range(10):
        crc.update("custom.domain-42", 1.0)
    assert crc.get_stratum("quantum_routing_v9")["log_wealth"] == baseline_other
    assert crc.get_stratum("custom.domain-42")["log_wealth"] > baseline_other

    summary = crc.status_summary()
    assert isinstance(summary, dict)
    assert len(crc.list_domains()) == len(novel_domains)


def test_build_decision_envelope_conformal_opt_in() -> None:
    crc = OnlineConformalCRC(alpha=0.1, delta=0.05)
    decision = crc.calibrate_jev_outcome(0.85, domain="envelope_test")
    assert isinstance(decision, ConformalDecision)

    _c_none, eff_none = build_decision_envelope(
        "test_organ",
        "test_consumer",
        "test_action",
        before={"tau": 0.5},
        after={"tau": 0.5},
        receipt_id="rcpt-none",
        provenance="synthetic_test",
        effective=True,
        conformal_decision=None,
    )
    assert "conformal_decision" not in eff_none

    c_with, eff_with = build_decision_envelope(
        "test_organ",
        "test_consumer",
        "test_action",
        before={"tau": 0.5},
        after={"tau": decision.tau},
        receipt_id="rcpt-with",
        provenance="synthetic_test",
        effective=True,
        conformal_decision=decision.to_dict(),
    )
    assert c_with["schema_version"] == DECISION_CONTRACT_SCHEMA
    assert eff_with["schema_version"] == DECISION_EFFECT_SCHEMA
    assert eff_with["conformal_decision"] == decision.to_dict()


def test_weighted_verifier_vote_opt_in_wiring_and_ledger(tmp_path: Path) -> None:
    votes = {"verifier_alpha": 0.2, "verifier_beta": 0.3}
    weights = {"verifier_alpha": 0.6, "verifier_beta": 0.4}

    # Backward-compatible path: conformal_crc=None leaves keys untouched.
    base_res = weighted_verifier_vote(votes, weights, block_threshold=0.5)
    for opt_key in ("conformal_decision", "conformal_tau", "grapa_log_wealth", "grapa_alarm"):
        assert opt_key not in base_res
    assert base_res["verdict"] == "pass"

    # Opt-in path: attaches conformal metadata and writes capability_ledger.jsonl.
    crc = OnlineConformalCRC(alpha=0.1, delta=0.05, gamma=0.05)
    crc.update("verifier_vote_test", 0.2)
    wired_res = weighted_verifier_vote(
        votes,
        weights,
        block_threshold=0.5,
        conformal_crc=crc,
        domain="verifier_vote_test",
        record_activation=True,
        ops_dir=tmp_path,
    )
    assert wired_res["weighted_p_bug"] == pytest.approx(base_res["weighted_p_bug"])
    assert wired_res["weighted_p_pass"] == pytest.approx(base_res["weighted_p_pass"])
    assert wired_res["verdict"] == base_res["verdict"]

    cd = wired_res["conformal_decision"]
    assert cd["domain"] == "verifier_vote_test"
    assert wired_res["conformal_tau"] == cd["tau"]
    assert wired_res["grapa_log_wealth"] == cd["log_wealth"]
    assert wired_res["grapa_alarm"] == cd["alarm_triggered"]

    contract = cd["decision_contract"]
    effect = cd["decision_effect"]
    assert contract["schema_version"] == DECISION_CONTRACT_SCHEMA
    assert effect["schema_version"] == DECISION_EFFECT_SCHEMA
    assert contract["identified_consumer"] == "verifier_brier_engine.weighted_verifier_vote"

    ledger_path = tmp_path / "capability_ledger.jsonl"
    assert ledger_path.exists()
    rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) >= 1
    assert any("verifier_brier_engine.weighted_verifier_vote" in json.dumps(r) for r in rows)
