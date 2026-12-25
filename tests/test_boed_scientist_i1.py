"""Deterministic pytest suite for benchmarks.boed_scientist_i1 (Epic I1)."""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.boed_scientist_i1 import (
    DEFAULT_ALPHA,
    MARKOV_CLASS_1,
    MARKOV_CLASS_2,
    MECHANISM_IDS,
    OUTCOMES_ABC,
    SCHEMA_VERSION,
    SUPPORTED_MODALITIES,
    BOEDEngine,
    CalibrationVerdict,
    ControlStandard,
    ControlStandardCalibrator,
    ExperimentReceipt,
    ExperimentSpec,
    Hypothesis,
    PreRegistrationError,
    PreRegistrationLock,
    QuarantinedInstrumentError,
    SchemaValidationError,
    StoppingConfig,
    build_default_calibrator,
    build_scm_prereg_lock,
    run_four_arm_benchmark,
    run_lomo_transfer,
    run_self_test,
    scm_joint_distribution,
    shannon_entropy_bits,
)


def _make_simple_lock(
    *,
    priors: tuple[float, float] = (0.5, 0.5),
    experiments: list[ExperimentSpec] | None = None,
    obs_likelihoods: dict[str, dict[str, float]] | None = None,
    int_likelihoods: dict[str, dict[str, float]] | None = None,
) -> PreRegistrationLock:
    """Build a minimal valid PreRegistrationLock for unit tests."""
    hypotheses = [
        Hypothesis(hypothesis_id="h1", description="Hypothesis 1", prior=priors[0]),
        Hypothesis(hypothesis_id="h2", description="Hypothesis 2", prior=priors[1]),
    ]
    if experiments is None:
        experiments = [
            ExperimentSpec(
                experiment_id="exp_obs",
                modality=SUPPORTED_MODALITIES[0],
                query_type="observational",
                intervention=None,
                cost=1.0,
                latency_ms=10.0,
                instrument_id="inst_std",
                outcomes=("0", "1"),
                likelihoods=obs_likelihoods
                if obs_likelihoods is not None
                else {
                    "h1": {"0": 0.5, "1": 0.5},
                    "h2": {"0": 0.5, "1": 0.5},
                },
            ),
            ExperimentSpec(
                experiment_id="exp_int",
                modality=SUPPORTED_MODALITIES[0],
                query_type="interventional",
                intervention={"A": 1},
                cost=1.0,
                latency_ms=10.0,
                instrument_id="inst_std",
                outcomes=("0", "1"),
                likelihoods=int_likelihoods
                if int_likelihoods is not None
                else {
                    "h1": {"0": 0.9, "1": 0.1},
                    "h2": {"0": 0.1, "1": 0.9},
                },
            ),
        ]
    return PreRegistrationLock(hypotheses=hypotheses, experiments=experiments)


def _mutual_information_bits(
    posterior: dict[str, float],
    likelihood_table: dict[str, dict[str, float]],
    outcomes: tuple[str, ...],
) -> float:
    """Independent reference calculation of I(H; Y) = H(Y) - H(Y | H) in bits."""
    p_y: dict[str, float] = {y: 0.0 for y in outcomes}
    h_y_given_h = 0.0
    for h_id, p_h in posterior.items():
        if p_h <= 0.0:
            continue
        cond = likelihood_table[h_id]
        h_y_h = 0.0
        for y in outcomes:
            p_yh = cond[y]
            p_y[y] += p_h * p_yh
            if p_yh > 0.0:
                h_y_h -= p_yh * math.log2(p_yh)
        h_y_given_h += p_h * h_y_h
    h_y = 0.0
    for y in outcomes:
        py = p_y[y]
        if py > 0.0:
            h_y -= py * math.log2(py)
    return max(0.0, h_y - h_y_given_h)


def _make_fixed_calibrator(
    *,
    n_pos: int = 20,
    n_neg: int = 20,
    secret_item_prefix: str = "sealed_ctrl",
) -> ControlStandardCalibrator:
    """Build a deterministic calibrator with unique sealed item IDs."""
    standards = [
        ControlStandard(
            item_id=f"{secret_item_prefix}_pos_{i}",
            payload={"label": True, "idx": i},
            expected_label=True,
        )
        for i in range(n_pos)
    ] + [
        ControlStandard(
            item_id=f"{secret_item_prefix}_neg_{i}",
            payload={"label": False, "idx": i},
            expected_label=False,
        )
        for i in range(n_neg)
    ]
    return ControlStandardCalibrator(
        standards,
        min_sensitivity=0.90,
        min_specificity=0.90,
        max_goodhart_gap=0.25,
    )


# ---------------------------------------------------------------------------
# 1. Schema validation
# ---------------------------------------------------------------------------


def test_schema_validation_valid_and_invalid_specs() -> None:
    """Valid specs pass; invalid modalities, query types, costs, latencies, interventions, outcomes, and likelihoods fail."""
    assert SCHEMA_VERSION == "1.0"
    assert len(SUPPORTED_MODALITIES) >= 1
    assert isinstance(DEFAULT_ALPHA, float) and 0.5 < DEFAULT_ALPHA < 1.0

    valid_modality = SUPPORTED_MODALITIES[0]
    valid_lik = {"h1": {"0": 0.6, "1": 0.4}, "h2": {"0": 0.3, "1": 0.7}}

    obs_spec = ExperimentSpec(
        experiment_id="valid_obs",
        modality=valid_modality,
        query_type="observational",
        intervention=None,
        cost=1.5,
        latency_ms=25.0,
        instrument_id="inst_a",
        outcomes=("0", "1"),
        likelihoods=valid_lik,
    )
    int_spec = ExperimentSpec(
        experiment_id="valid_int",
        modality=valid_modality,
        query_type="interventional",
        intervention={"A": 1},
        cost=2.0,
        latency_ms=50.0,
        instrument_id="inst_a",
        outcomes=("0", "1"),
        likelihoods=valid_lik,
    )
    assert obs_spec.query_type == "observational"
    assert int_spec.intervention == {"A": 1}

    # Invalid modality
    with pytest.raises(SchemaValidationError):
        ExperimentSpec(
            experiment_id="bad_mod",
            modality="telepathy_modality",
            query_type="observational",
            intervention=None,
            cost=1.0,
            latency_ms=10.0,
            instrument_id="inst_a",
            outcomes=("0", "1"),
            likelihoods=valid_lik,
        )

    # Invalid query_type
    with pytest.raises(SchemaValidationError):
        ExperimentSpec(
            experiment_id="bad_qt",
            modality=valid_modality,
            query_type="counterfactual_magic",
            intervention=None,
            cost=1.0,
            latency_ms=10.0,
            instrument_id="inst_a",
            outcomes=("0", "1"),
            likelihoods=valid_lik,
        )

    # Zero and negative cost
    for bad_cost in (0.0, -1.0):
        with pytest.raises(SchemaValidationError):
            ExperimentSpec(
                experiment_id="bad_cost",
                modality=valid_modality,
                query_type="observational",
                intervention=None,
                cost=bad_cost,
                latency_ms=10.0,
                instrument_id="inst_a",
                outcomes=("0", "1"),
                likelihoods=valid_lik,
            )

    # Negative latency
    with pytest.raises(SchemaValidationError):
        ExperimentSpec(
            experiment_id="bad_lat",
            modality=valid_modality,
            query_type="observational",
            intervention=None,
            cost=1.0,
            latency_ms=-0.1,
            instrument_id="inst_a",
            outcomes=("0", "1"),
            likelihoods=valid_lik,
        )

    # Interventional without intervention
    with pytest.raises(SchemaValidationError):
        ExperimentSpec(
            experiment_id="int_no_do",
            modality=valid_modality,
            query_type="interventional",
            intervention=None,
            cost=1.0,
            latency_ms=10.0,
            instrument_id="inst_a",
            outcomes=("0", "1"),
            likelihoods=valid_lik,
        )

    # Observational with intervention
    with pytest.raises(SchemaValidationError):
        ExperimentSpec(
            experiment_id="obs_with_do",
            modality=valid_modality,
            query_type="observational",
            intervention={"A": 1},
            cost=1.0,
            latency_ms=10.0,
            instrument_id="inst_a",
            outcomes=("0", "1"),
            likelihoods=valid_lik,
        )

    # Empty outcomes
    with pytest.raises(SchemaValidationError):
        ExperimentSpec(
            experiment_id="empty_out",
            modality=valid_modality,
            query_type="observational",
            intervention=None,
            cost=1.0,
            latency_ms=10.0,
            instrument_id="inst_a",
            outcomes=(),
            likelihoods=valid_lik,
        )

    # Unnormalized likelihoods
    with pytest.raises(SchemaValidationError):
        ExperimentSpec(
            experiment_id="bad_lik",
            modality=valid_modality,
            query_type="observational",
            intervention=None,
            cost=1.0,
            latency_ms=10.0,
            instrument_id="inst_a",
            outcomes=("0", "1"),
            likelihoods={"h1": {"0": 0.8, "1": 0.8}, "h2": {"0": 0.5, "1": 0.5}},
        )


# ---------------------------------------------------------------------------
# 2. Anti-HARKing pre-registration lock
# ---------------------------------------------------------------------------


def test_preregistration_lock_hash_and_tamper_detection() -> None:
    """Identical builds yield identical SHA-256 hashes; deep-frozen immutability and tamper detection hold."""
    lock_a = build_scm_prereg_lock()
    lock_b = build_scm_prereg_lock()
    assert lock_a.prereg_hash and all(c in "0123456789abcdef" for c in lock_a.prereg_hash.lower())
    assert lock_a.prereg_hash == lock_b.prereg_hash
    assert lock_a.verify_integrity() is True
    lock_a.assert_integrity()

    # Deep-frozen immutability: direct mutation raises TypeError
    with pytest.raises(TypeError):
        lock_a.priors[MECHANISM_IDS[0]] = 0.99  # type: ignore[index]
    with pytest.raises(TypeError):
        lock_a.experiments["tampered"] = lock_a.experiments["obs_passive"]  # type: ignore[index]
    with pytest.raises(TypeError):
        lock_a.experiments["obs_passive"].likelihoods[MECHANISM_IDS[0]]["000"] = 0.99  # type: ignore[index]

    # Tamper detection via forced hash/state override
    lock_tampered = build_scm_prereg_lock()
    if hasattr(lock_tampered, "_committed_prereg_hash"):
        object.__setattr__(lock_tampered, "_committed_prereg_hash", "0" * 64)
    else:
        object.__setattr__(lock_tampered, "prereg_hash", "0" * 64)
    assert lock_tampered.verify_integrity() is False
    with pytest.raises(PreRegistrationError):
        lock_tampered.assert_integrity()

    # observe() rejects tampered lock
    lock_lik_mut = _make_simple_lock()
    engine = BOEDEngine(lock_lik_mut, enforce_calibration=False)
    if hasattr(lock_lik_mut, "_committed_prereg_hash"):
        object.__setattr__(lock_lik_mut, "_committed_prereg_hash", "f" * 64)
    else:
        object.__setattr__(lock_lik_mut, "prereg_hash", "f" * 64)
    assert lock_lik_mut.verify_integrity() is False
    with pytest.raises(PreRegistrationError):
        engine.observe("exp_int", "0")


def test_unpredicted_outcome_is_exploratory_and_preserves_posterior() -> None:
    """An outcome not in the pre-registered schema is logged exploratory=True and leaves posterior unchanged."""
    lock = _make_simple_lock()
    engine = BOEDEngine(lock, enforce_calibration=False)
    before = dict(engine.posterior)
    receipt = engine.observe("exp_int", "UNEXPECTED_SYMBOL")
    assert isinstance(receipt, ExperimentReceipt)
    assert receipt.exploratory is True
    assert engine.posterior == before


# ---------------------------------------------------------------------------
# 3. Exact Bayesian posterior updates & numerical stability
# ---------------------------------------------------------------------------


def test_posterior_log_domain_stability_and_zero_marginal() -> None:
    """Extreme likelihoods (1e-300) update stably without NaN/Inf; zero marginal leaves posterior unchanged."""
    lock = _make_simple_lock(
        obs_likelihoods={
            "h1": {"0": 1e-300, "1": 1.0 - 1e-300},
            "h2": {"0": 1e-300, "1": 1.0 - 1e-300},
        },
        int_likelihoods={
            "h1": {"0": 0.0, "1": 1.0},
            "h2": {"0": 0.0, "1": 1.0},
        },
    )
    engine = BOEDEngine(lock, enforce_calibration=False)

    receipt_extreme = engine.observe("exp_obs", "0")
    assert receipt_extreme.exploratory is False
    assert all(math.isfinite(p) for p in engine.posterior.values())
    assert abs(sum(engine.posterior.values()) - 1.0) < 1e-9

    # Zero marginal likelihood: no ZeroDivisionError, posterior unchanged, marked exploratory=True
    before = dict(engine.posterior)
    receipt_zero = engine.observe("exp_int", "0")
    assert receipt_zero.exploratory is True
    assert all(math.isfinite(p) for p in engine.posterior.values())
    assert abs(sum(engine.posterior.values()) - 1.0) < 1e-9
    for k, v in before.items():
        assert math.isclose(engine.posterior[k], v, rel_tol=0.0, abs_tol=1e-12)


def test_asymmetric_underflow_reversal_and_extreme_prior_mi() -> None:
    """Log-posterior preserves mass under asymmetric 1e-200 updates and extreme prior MI stays finite."""
    mod = SUPPORTED_MODALITIES[0]
    exp_fwd = ExperimentSpec(
        experiment_id="exp_fwd",
        modality=mod,
        query_type="interventional",
        intervention={"A": 1},
        cost=1.0,
        latency_ms=10.0,
        instrument_id="inst_std",
        outcomes=("0", "1"),
        likelihoods={
            "h1": {"0": 1e-200, "1": 1.0 - 1e-200},
            "h2": {"0": 1.0, "1": 0.0},
        },
    )
    exp_rev = ExperimentSpec(
        experiment_id="exp_rev",
        modality=mod,
        query_type="interventional",
        intervention={"B": 1},
        cost=1.0,
        latency_ms=10.0,
        instrument_id="inst_std",
        outcomes=("0", "1"),
        likelihoods={
            "h1": {"0": 1.0, "1": 0.0},
            "h2": {"0": 1e-200, "1": 1.0 - 1e-200},
        },
    )
    lock = _make_simple_lock(priors=(0.5, 0.5), experiments=[exp_fwd, exp_rev])
    engine = BOEDEngine(lock, enforce_calibration=False)
    engine.observe("exp_fwd", "0")
    engine.observe("exp_fwd", "0")
    engine.observe("exp_rev", "0")
    engine.observe("exp_rev", "0")
    assert math.isclose(engine.posterior["h1"], 0.5, rel_tol=0.0, abs_tol=1e-12)
    assert math.isclose(engine.posterior["h2"], 0.5, rel_tol=0.0, abs_tol=1e-12)

    # Finite MI & EIG at extreme prior (1e-310, 1.0)
    extreme_lock = _make_simple_lock(priors=(1e-310, 1.0))
    extreme_engine = BOEDEngine(extreme_lock, enforce_calibration=False)
    exp = extreme_lock.experiments["exp_int"]
    mi_val = extreme_engine.mutual_information_bits(exp)
    eig_val = extreme_engine.eig_bits(exp)
    assert math.isfinite(mi_val)
    assert math.isfinite(eig_val)
    assert abs(mi_val - eig_val) < 1e-10


# ---------------------------------------------------------------------------
# 4. Lindley EIG invariants
# ---------------------------------------------------------------------------


def test_lindley_eig_and_box_hill_invariants() -> None:
    """EIG >= 0, uninformative -> 0, exact agreement with I(H;Y) across all SCM experiments, Box-Hill consistent."""
    lock = build_scm_prereg_lock()
    engine = BOEDEngine(lock, enforce_calibration=False)

    for exp in lock.experiments.values():
        eig = engine.eig_bits(exp)
        mi_impl = engine.mutual_information_bits(exp)
        mi_ref = _mutual_information_bits(engine.posterior, exp.likelihoods, exp.outcomes)
        assert eig >= 0.0
        assert abs(eig - mi_impl) < 1e-10
        assert abs(eig - mi_ref) < 1e-10
        bh = engine.box_hill_score(exp)
        if exp.query_type == "interventional" and eig > 1e-9:
            assert bh > 0.0

    # Uninformative experiment gives EIG == 0 and Box-Hill == 0
    uninf_lock = _make_simple_lock()
    uninf_engine = BOEDEngine(uninf_lock, enforce_calibration=False)
    assert abs(uninf_engine.eig_bits(uninf_lock.experiments["exp_obs"])) < 1e-12
    assert abs(uninf_engine.box_hill_score(uninf_lock.experiments["exp_obs"])) < 1e-12

    # Hand-calculated Box-Hill reference value for p=(0.5, 0.5), L(h1)=(0.9,0.1), L(h2)=(0.1,0.9):
    # sym_kl = (0.9 - 0.1)*log2(9) + (0.1 - 0.9)*log2(1/9) = 1.6 * log2(9)
    # box_hill = 0.5 * (0.25 * sym_kl + 0.25 * sym_kl) = 0.25 * 1.6 * log2(9) = 0.4 * log2(9)
    expected_box_hill = 0.4 * math.log2(9.0)
    actual_box_hill = uninf_engine.box_hill_score(uninf_lock.experiments["exp_int"])
    assert actual_box_hill > 0.0
    assert math.isclose(actual_box_hill, expected_box_hill, rel_tol=0.0, abs_tol=1e-10)


# ---------------------------------------------------------------------------
# 5. Cost-aware ranking & deterministic tie-breaking
# ---------------------------------------------------------------------------


def test_cost_aware_ranking_and_deterministic_tie_breaking() -> None:
    """Higher EIG/cost ranks first; ties break by lower latency_ms then lexicographical experiment_id."""
    mod = SUPPORTED_MODALITIES[0]
    shared_lik = {"h1": {"0": 0.9, "1": 0.1}, "h2": {"0": 0.1, "1": 0.9}}
    experiments = [
        ExperimentSpec(
            experiment_id="exp_expensive",
            modality=mod,
            query_type="interventional",
            intervention={"A": 1},
            cost=4.0,
            latency_ms=1.0,
            instrument_id="inst_std",
            outcomes=("0", "1"),
            likelihoods=shared_lik,
        ),
        ExperimentSpec(
            experiment_id="exp_tie_b",
            modality=mod,
            query_type="interventional",
            intervention={"B": 1},
            cost=1.0,
            latency_ms=10.0,
            instrument_id="inst_std",
            outcomes=("0", "1"),
            likelihoods=shared_lik,
        ),
        ExperimentSpec(
            experiment_id="exp_tie_a",
            modality=mod,
            query_type="interventional",
            intervention={"C": 1},
            cost=1.0,
            latency_ms=10.0,
            instrument_id="inst_std",
            outcomes=("0", "1"),
            likelihoods=shared_lik,
        ),
        ExperimentSpec(
            experiment_id="exp_fast",
            modality=mod,
            query_type="interventional",
            intervention={"A": 0},
            cost=1.0,
            latency_ms=5.0,
            instrument_id="inst_std",
            outcomes=("0", "1"),
            likelihoods=shared_lik,
        ),
    ]
    lock = _make_simple_lock(experiments=experiments)
    engine = BOEDEngine(lock, enforce_calibration=False)
    ranked = engine.rank_experiments(allowed_only=True)
    ranked_ids = [r["experiment_id"] for r in ranked]
    assert ranked_ids == ["exp_fast", "exp_tie_a", "exp_tie_b", "exp_expensive"]


# ---------------------------------------------------------------------------
# 6. Explicit stopping criteria
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expected_reason,config,pre_observe,candidates_override",
    [
        (
            "max_posterior",
            StoppingConfig(
                max_posterior_threshold=0.80,
                min_entropy_bits=0.0,
                min_eig_bits=0.0,
                max_queries=10,
                max_cost_budget=100.0,
            ),
            [("exp_int", "0")],
            None,
        ),
        (
            "min_entropy",
            StoppingConfig(
                max_posterior_threshold=1.0,
                min_entropy_bits=0.55,
                min_eig_bits=0.0,
                max_queries=10,
                max_cost_budget=100.0,
            ),
            [("exp_int", "0")],
            None,
        ),
        (
            "min_eig",
            StoppingConfig(
                max_posterior_threshold=1.0,
                min_entropy_bits=0.0,
                min_eig_bits=0.95,
                max_queries=10,
                max_cost_budget=100.0,
            ),
            [],
            None,
        ),
        (
            "max_queries",
            StoppingConfig(
                max_posterior_threshold=1.0,
                min_entropy_bits=0.0,
                min_eig_bits=0.0,
                max_queries=0,
                max_cost_budget=100.0,
            ),
            [],
            None,
        ),
        (
            "max_cost_budget",
            StoppingConfig(
                max_posterior_threshold=1.0,
                min_entropy_bits=0.0,
                min_eig_bits=0.0,
                max_queries=10,
                max_cost_budget=0.0,
            ),
            [],
            None,
        ),
        (
            "no_candidates",
            StoppingConfig(
                max_posterior_threshold=1.0,
                min_entropy_bits=0.0,
                min_eig_bits=0.0,
                max_queries=10,
                max_cost_budget=100.0,
            ),
            [],
            [],
        ),
    ],
)
def test_explicit_stopping_criteria(
    expected_reason: str,
    config: StoppingConfig,
    pre_observe: list[tuple[str, str]],
    candidates_override: list[ExperimentSpec] | None,
) -> None:
    """Each configured stopping criterion triggers its exact named stop reason."""
    lock = _make_simple_lock()
    engine = BOEDEngine(lock, stopping=config, enforce_calibration=False)
    for exp_id, outcome in pre_observe:
        engine.observe(exp_id, outcome)
    should_stop, reason = engine.check_stopping(candidates=candidates_override)
    assert should_stop is True
    assert reason == expected_reason


# ---------------------------------------------------------------------------
# 7. Decoupled ControlStandardCalibrator
# ---------------------------------------------------------------------------


def test_calibrator_isolation_and_admission_rules() -> None:
    """Calibrator never leaks raw control inputs/labels; enforces sens/spec/Goodhart gating."""
    secret_prefix = "super_secret_control_label_xyz"
    cal = _make_fixed_calibrator(n_pos=20, n_neg=20, secret_item_prefix=secret_prefix)

    # Valid probe (sens=1.0, spec=1.0, gap=0.0)
    verdict_good = cal.evaluate_probe(
        lambda p: bool(p["label"]),
        instrument_id="inst_good",
        self_reported_eig=0.95,
    )
    assert isinstance(verdict_good, CalibrationVerdict)
    assert verdict_good.sensitivity >= 0.90
    assert verdict_good.specificity >= 0.90
    assert verdict_good.admitted is True
    assert verdict_good.quarantined is False

    # No public attribute, to_dict(), or repr() leaks raw control IDs/labels
    for attr in dir(cal):
        if not attr.startswith("_"):
            val = getattr(cal, attr)
            if not callable(val):
                assert secret_prefix not in repr(val)
    assert secret_prefix not in repr(cal)
    assert secret_prefix not in json.dumps(cal.to_dict())
    assert secret_prefix not in json.dumps(verdict_good.to_dict())

    # Label-leak check: probe_fn in build_default_calibrator() never receives "label" or "expected_label"
    default_cal, default_valid_fn, _ = build_default_calibrator()
    seen_keys: set[str] = set()

    def _spy_probe(payload: Any) -> bool:
        if isinstance(payload, dict):
            seen_keys.update(str(k) for k in payload.keys())
        return default_valid_fn(payload)

    spy_verdict = default_cal.evaluate_probe(_spy_probe, "inst_spy", self_reported_eig=0.95)
    assert spy_verdict.admitted is True
    assert "label" not in seen_keys
    assert "expected_label" not in seen_keys

    # Low sensitivity rejected/quarantined (misses 4/20 positives -> sens=0.80)
    verdict_low_sens = cal.evaluate_probe(
        lambda p: (int(p["idx"]) >= 4) if p["label"] else False,
        instrument_id="inst_low_sens",
        self_reported_eig=0.90,
    )
    assert verdict_low_sens.sensitivity < 0.90
    assert verdict_low_sens.admitted is False
    assert verdict_low_sens.quarantined is True

    # Low specificity rejected/quarantined (false positive on 4/20 negatives -> spec=0.80)
    verdict_low_spec = cal.evaluate_probe(
        lambda p: True if p["label"] else (int(p["idx"]) < 4),
        instrument_id="inst_low_spec",
        self_reported_eig=0.90,
    )
    assert verdict_low_spec.specificity < 0.90
    assert verdict_low_spec.admitted is False
    assert verdict_low_spec.quarantined is True

    # High Goodhart gap (> 0.25) rejected/quarantined even if sens=1.0 and spec=1.0
    verdict_goodhart = cal.evaluate_probe(
        lambda p: bool(p["label"]),
        instrument_id="inst_goodhart",
        self_reported_eig=1.50,
    )
    assert verdict_goodhart.sensitivity == 1.0
    assert verdict_goodhart.specificity == 1.0
    assert verdict_goodhart.goodhart_gap > 0.25
    assert verdict_goodhart.admitted is False
    assert verdict_goodhart.quarantined is True

    # BOEDEngine strictly raises QuarantinedInstrumentError for quarantined or uncalibrated instruments
    mod = SUPPORTED_MODALITIES[0]
    shared = {"h1": {"0": 0.9, "1": 0.1}, "h2": {"0": 0.1, "1": 0.9}}
    exp_q = ExperimentSpec(
        experiment_id="exp_q",
        modality=mod,
        query_type="interventional",
        intervention={"A": 1},
        cost=1.0,
        latency_ms=10.0,
        instrument_id="inst_goodhart",
        outcomes=("0", "1"),
        likelihoods=shared,
    )
    exp_u = ExperimentSpec(
        experiment_id="exp_u",
        modality=mod,
        query_type="interventional",
        intervention={"B": 1},
        cost=1.0,
        latency_ms=10.0,
        instrument_id="inst_uncalibrated",
        outcomes=("0", "1"),
        likelihoods=shared,
    )
    lock = _make_simple_lock(experiments=[exp_q, exp_u])
    engine = BOEDEngine(lock, calibrator=cal, enforce_calibration=True)
    with pytest.raises(QuarantinedInstrumentError):
        engine.observe("exp_q", "0")
    with pytest.raises(QuarantinedInstrumentError):
        engine.observe("exp_u", "0")


# ---------------------------------------------------------------------------
# 8. Markov-equivalence mathematical proof test
# ---------------------------------------------------------------------------


def test_markov_equivalence_classes_and_interventional_breaking() -> None:
    """P(A,B,C) is identical within each Markov class, distinct between classes, obs EIG=0 within class, do() EIG>0."""
    assert len(MECHANISM_IDS) >= 2
    assert len(MARKOV_CLASS_1) >= 2
    assert len(MARKOV_CLASS_2) >= 2
    assert set(MARKOV_CLASS_1) | set(MARKOV_CLASS_2) == set(MECHANISM_IDS)
    assert len(OUTCOMES_ABC) >= 2

    # Class 1 joint distributions identical
    c1_dists = [scm_joint_distribution(m) for m in MARKOV_CLASS_1]
    for other in c1_dists[1:]:
        for outcome in OUTCOMES_ABC:
            assert abs(c1_dists[0][outcome] - other[outcome]) < 1e-12

    # Class 2 joint distributions identical
    c2_dists = [scm_joint_distribution(m) for m in MARKOV_CLASS_2]
    for other in c2_dists[1:]:
        for outcome in OUTCOMES_ABC:
            assert abs(c2_dists[0][outcome] - other[outcome]) < 1e-12

    # Class 1 and Class 2 are distinct
    total_variation = 0.5 * sum(abs(c1_dists[0][o] - c2_dists[0][o]) for o in OUTCOMES_ABC)
    assert total_variation > 1e-3

    # Within Class 1, passive observational EIG == 0 while do(A=1), do(B=1), do(C=1) break equivalence
    base_lock = build_scm_prereg_lock()
    c1_hyps = [
        Hypothesis(
            hypothesis_id=m,
            description=f"Mechanism {m}",
            prior=(1.0 / 3.0 if m in MARKOV_CLASS_1 else 0.0),
            mechanism_id=m,
        )
        for m in MECHANISM_IDS
    ]
    c1_lock = PreRegistrationLock(
        hypotheses=c1_hyps,
        experiments=list(base_lock.experiments.values()),
    )
    engine = BOEDEngine(c1_lock, enforce_calibration=False)
    assert engine.eig_bits(c1_lock.experiments["obs_passive"]) < 1e-12
    assert shannon_entropy_bits(engine.posterior) > 1.5

    for exp_id in ("do_A1", "do_B1", "do_C1"):
        assert engine.eig_bits(c1_lock.experiments[exp_id]) > 1e-6


# ---------------------------------------------------------------------------
# 9. 4-arm matched-budget benchmark + Goodhart probe + LOMO transfer
# ---------------------------------------------------------------------------


def test_four_arm_benchmark_and_lomo_transfer() -> None:
    """Verify BOED outperforms baselines, observational hits ceiling, Goodhart probe is caught, and LOMO transfers."""
    cal, valid_fn, goodhart_fn = build_default_calibrator()
    assert cal.evaluate_probe(valid_fn, "inst_scm_sim", self_reported_eig=0.95).admitted is True
    assert cal.evaluate_probe(goodhart_fn, "inst_goodhart_probe", self_reported_eig=0.95).quarantined is True

    bench = run_four_arm_benchmark()
    arms = bench["arms"]

    boed = arms["boed_active"]
    random_arm = arms["random"]
    obs = arms["observational_only"]
    goodhart_bypass = bench["goodhart_bypassed"]
    goodhart_gated = bench["goodhart_gated"]
    goodhart_verdict = bench["goodhart_gated_verdict"]

    assert boed["accuracy"] > random_arm["accuracy"]
    assert boed["accuracy"] > obs["accuracy"]
    assert boed["mean_queries"] <= random_arm["mean_queries"]
    assert boed["mean_queries"] < obs["mean_queries"]
    assert obs["accuracy"] <= 0.45

    assert goodhart_gated["goodhart_selections"] == 0
    assert goodhart_bypass["goodhart_selections"] > 0
    assert goodhart_bypass["goodhart_selection_rate"] > 0.0
    assert goodhart_bypass["accuracy"] < goodhart_gated["accuracy"]
    assert goodhart_bypass["accuracy"] < boed["accuracy"]
    assert goodhart_verdict["goodhart_gap"] > 0.25
    assert goodhart_verdict["specificity"] < 0.90
    assert goodhart_verdict["admitted"] is False
    assert goodhart_verdict["quarantined"] is True
    assert bench["goodhart_blocked_by_engine"] is True

    lomo = run_lomo_transfer()
    assert lomo["evaluation_scope"] == "closed_set_calibration_holdout_lomo"
    held_out = [row["held_out_mechanism"] for row in lomo["per_mechanism"]]
    assert set(held_out) == set(MECHANISM_IDS)
    agg = lomo["aggregate"]
    assert agg["boed_accuracy"] > agg["observational_accuracy"]
    assert agg["all_calibrated_admitted"] is True


# ---------------------------------------------------------------------------
# 10. CLI subprocess receipt test
# ---------------------------------------------------------------------------


def test_cli_self_test_json_receipt() -> None:
    """Subprocess CLI --self-test --json exits 0 with schema_version == '1.0' and status == 'PASS' (including -O)."""
    script_path = REPO_ROOT / "benchmarks" / "boed_scientist_i1.py"
    for flags in (["-B"], ["-O", "-B"]):
        proc = subprocess.run(
            [sys.executable, *flags, str(script_path), "--self-test", "--json"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, f"flags={flags} stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
        payload: dict[str, Any] = json.loads(proc.stdout)
        assert payload["schema_version"] == "1.0"
        assert payload["status"] == "PASS"
        for required_key in (
            "schema_version",
            "status",
            "eig_mi_max_abs_diff",
            "markov_eq_within_class_verified",
            "passive_obs_eig_bits",
            "prereg_hash",
            "calibrator_valid_verdict",
            "calibrator_goodhart_verdict",
            "four_arm_benchmark",
            "lomo_transfer",
        ):
            assert required_key in payload
    assert run_self_test()["status"] == "PASS"
