"""Red-team falsification tests for Correlated Conformal Quorum Fusion (F10-1)."""

from __future__ import annotations

import json
import math
import random

import pytest

from fractalpus.epistemic_calibration.conformal_quorum_fusion import (
    CalibrationSample,
    CorrelatedConformalQuorumFusion,
    QuorumFusionReceiptV1,
    VerifierObservation,
    run_canonical_clone_invariance_check,
)


def _clip(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _make_clone_calibration(
    *,
    num_clones: int = 10,
    num_samples: int = 150,
    jitter_std: float = 0.015,
    seed: int = 101,
) -> tuple[list[str], str, list[CalibrationSample]]:
    rng = random.Random(seed)
    clone_ids = [f"sybil_clone_{i:02d}" for i in range(num_clones)]
    ind_id = "independent_verifier"
    samples: list[CalibrationSample] = []
    for _ in range(num_samples):
        outcome = 1 if rng.random() < 0.5 else 0
        clone_fail = rng.random() < 0.12
        clone_center = 0.96 if (1 - outcome if clone_fail else outcome) else 0.04
        ind_fail = rng.random() < 0.12
        ind_center = 0.96 if (1 - outcome if ind_fail else outcome) else 0.04
        probs: dict[str, float] = {}
        base_clone = _clip(clone_center + (rng.gauss(0.0, 0.015) if jitter_std == 0.0 else 0.0), 0.005, 0.995)
        for cid in clone_ids:
            if jitter_std > 0.0:
                probs[cid] = _clip(clone_center + rng.gauss(0.0, jitter_std), 0.005, 0.995)
            else:
                probs[cid] = base_clone
        probs[ind_id] = _clip(ind_center + rng.gauss(0.0, 0.015), 0.005, 0.995)
        samples.append(CalibrationSample(verifier_probs=probs, outcome=outcome))
    return clone_ids, ind_id, samples


def test_clone_invariance_and_sybil_collapse() -> None:
    clone_ids, ind_id, samples = _make_clone_calibration(
        num_clones=10, num_samples=400, jitter_std=0.015, seed=42
    )
    fusion = CorrelatedConformalQuorumFusion(alpha=0.1, clone_corr_threshold=0.85)
    fusion.fit_calibration(samples)

    # All 10 clones strongly rubber-stamp 0.95 while the independent verifier says 0.05.
    observations = [VerifierObservation(verifier_id=cid, probability=0.95) for cid in clone_ids]
    observations.append(VerifierObservation(verifier_id=ind_id, probability=0.05))
    receipt = fusion.fuse(observations)

    combined_clone_weight = sum(receipt.raw_weights[cid] for cid in clone_ids)
    ind_weight = receipt.raw_weights[ind_id]
    assert math.isclose(combined_clone_weight + ind_weight, 1.0, abs_tol=1e-9)
    assert combined_clone_weight <= 1.15 * ind_weight
    assert 1.8 <= receipt.effective_sample_size <= 2.3

    # Independent verifier prevents sybil takeover: fused probability stays near 0.5, not >0.8.
    assert 0.35 <= receipt.fused_probability <= 0.65
    assert tuple(sorted(clone_ids)) in receipt.clone_clusters
    assert receipt.max_off_diagonal_corr >= 0.95


def test_canonical_clone_invariance_check() -> None:
    result = run_canonical_clone_invariance_check()
    assert result["passed"] is True, result["violations"]
    assert result["violations"] == []
    assert result["clone_to_independent_ratio"] <= 1.15
    assert result["effective_sample_size"] < 2.5
    assert result["receipt"]["schema_version"] == "QuorumFusionReceiptV1"
    json.dumps(result)


def test_exact_duplicate_clones_no_singularity() -> None:
    clone_ids, ind_id, samples = _make_clone_calibration(
        num_clones=10, num_samples=120, jitter_std=0.0, seed=7
    )
    fusion = CorrelatedConformalQuorumFusion(alpha=0.1, ridge=1e-4)
    fusion.fit_calibration(samples)

    observations = [VerifierObservation(verifier_id=cid, probability=0.9) for cid in clone_ids]
    observations.append(VerifierObservation(verifier_id=ind_id, probability=0.1))
    receipt = fusion.fuse(observations)

    combined_clone_weight = sum(receipt.raw_weights[cid] for cid in clone_ids)
    ind_weight = receipt.raw_weights[ind_id]
    assert math.isclose(sum(receipt.raw_weights.values()), 1.0, abs_tol=1e-9)
    assert combined_clone_weight <= 1.05 * ind_weight
    assert math.isclose(receipt.effective_sample_size, 2.0, abs_tol=0.25)
    assert math.isclose(receipt.max_off_diagonal_corr, 1.0, abs_tol=1e-6)


def test_independent_verifiers_uniform_weights_and_neff() -> None:
    rng = random.Random(999)
    k = 5
    vids = [f"ind_{i}" for i in range(k)]
    samples = []
    for _ in range(400):
        outcome = 1 if rng.random() < 0.5 else 0
        probs: dict[str, float] = {}
        for vid in vids:
            fail = rng.random() < 0.10
            center = 0.97 if (1 - outcome if fail else outcome) else 0.03
            probs[vid] = _clip(center + rng.gauss(0.0, 0.015), 0.005, 0.995)
        samples.append(CalibrationSample(verifier_probs=probs, outcome=outcome))
    fusion = CorrelatedConformalQuorumFusion(alpha=0.1)
    fusion.fit_calibration(samples)

    # Exact identity correlation matrix check as well as empirical check.
    identity = {v1: {v2: (1.0 if v1 == v2 else 0.0) for v2 in vids} for v1 in vids}
    id_weights, id_neff = fusion.compute_decorrelated_weights(vids, identity)
    for vid in vids:
        assert math.isclose(id_weights[vid], 1.0 / k, abs_tol=1e-9)
    assert math.isclose(id_neff, float(k), abs_tol=1e-9)

    emp_weights, emp_neff = fusion.compute_decorrelated_weights(vids)
    assert math.isclose(sum(emp_weights.values()), 1.0, abs_tol=1e-9)
    for vid in vids:
        assert 0.1 <= emp_weights[vid] <= 0.3
    assert 3.8 <= emp_neff <= 5.0


def test_negative_correlation_non_negative_weights_and_valid_neff() -> None:
    vids = ["v_a", "v_b", "v_c"]
    corr = {
        "v_a": {"v_a": 1.0, "v_b": -0.8, "v_c": 0.1},
        "v_b": {"v_a": -0.8, "v_b": 1.0, "v_c": 0.1},
        "v_c": {"v_a": 0.1, "v_b": 0.1, "v_c": 1.0},
    }
    fusion = CorrelatedConformalQuorumFusion(ridge=1e-4)
    weights, n_eff = fusion.compute_decorrelated_weights(vids, corr)
    assert math.isclose(sum(weights.values()), 1.0, abs_tol=1e-9)
    assert all(w >= 0.0 for w in weights.values())
    assert 1.0 <= n_eff <= float(len(vids))


def test_mondrian_conformal_coverage_gating_and_receipt_determinism() -> None:
    rng = random.Random(2026)
    alpha = 0.15
    fusion = CorrelatedConformalQuorumFusion(alpha=alpha, min_stratum_samples=10)

    def gen_stratum_sample(stratum: str, noise_std: float) -> CalibrationSample:
        outcome = 1 if rng.random() < 0.5 else 0
        p = _clip(outcome + rng.gauss(0.0, noise_std))
        return CalibrationSample(
            verifier_probs={"v1": p, "v2": _clip(outcome + rng.gauss(0.0, noise_std))},
            outcome=outcome,
            stratum=stratum,
        )

    cal_samples = [gen_stratum_sample("clean", 0.08) for _ in range(80)]
    cal_samples += [gen_stratum_sample("noisy", 0.35) for _ in range(80)]
    fusion.fit_calibration(cal_samples)

    # Empirical coverage check across both strata.
    for stratum, noise_std in (("clean", 0.08), ("noisy", 0.35)):
        covered = 0
        trials = 100
        for _ in range(trials):
            sample = gen_stratum_sample(stratum, noise_std)
            obs = [
                VerifierObservation(verifier_id=vid, probability=prob, stratum=stratum)
                for vid, prob in sample.verifier_probs.items()
            ]
            receipt = fusion.fuse(obs, stratum=stratum)
            if sample.outcome in receipt.conformal_set:
                covered += 1
        assert covered / trials >= (1.0 - alpha) - 0.08

    # 3-outcome gating transitions on clean stratum.
    r_act = fusion.fuse(
        [
            VerifierObservation(verifier_id="v1", probability=0.98, stratum="clean"),
            VerifierObservation(verifier_id="v2", probability=0.97, stratum="clean"),
        ],
        stratum="clean",
    )
    assert r_act.conformal_set == (1,)
    assert r_act.decision == "act"

    r_hold = fusion.fuse(
        [
            VerifierObservation(verifier_id="v1", probability=0.02, stratum="clean"),
            VerifierObservation(verifier_id="v2", probability=0.03, stratum="clean"),
        ],
        stratum="clean",
    )
    assert r_hold.conformal_set == (0,)
    assert r_hold.decision == "hold"

    # Tighter alpha (higher coverage requirement) widens quantile -> escalate on uncertain input.
    r_esc = fusion.fuse(
        [
            VerifierObservation(verifier_id="v1", probability=0.50, stratum="noisy"),
            VerifierObservation(verifier_id="v2", probability=0.50, stratum="noisy"),
        ],
        stratum="noisy",
        alpha=0.05,
    )
    assert r_esc.decision == "escalate"
    assert r_esc.conformal_set in ((0, 1), ())

    # Under-sampled stratum falls back to global calibration pool.
    fusion.add_calibration_sample(
        CalibrationSample(verifier_probs={"v1": 0.9, "v2": 0.9}, outcome=1, stratum="rare")
    )
    r_fallback = fusion.fuse(
        [
            VerifierObservation(verifier_id="v1", probability=0.6, stratum="rare"),
            VerifierObservation(verifier_id="v2", probability=0.6, stratum="rare"),
        ],
        stratum="rare",
    )
    assert r_fallback.stratum_calibration_n == 1
    assert r_fallback.calibration_n == len(cal_samples) + 1

    # Deterministic receipt ID and JSON-serializable to_dict().
    r_fallback_repeat = fusion.fuse(
        [
            VerifierObservation(verifier_id="v1", probability=0.6, stratum="rare"),
            VerifierObservation(verifier_id="v2", probability=0.6, stratum="rare"),
        ],
        stratum="rare",
    )
    assert isinstance(r_act, QuorumFusionReceiptV1)
    assert r_fallback.receipt_id == r_fallback_repeat.receipt_id
    serialized = r_act.to_dict()
    assert json.loads(json.dumps(serialized)) == serialized


def test_zero_calibration_conservative_escalate() -> None:
    fusion = CorrelatedConformalQuorumFusion(alpha=0.1)
    receipt = fusion.fuse(
        [
            VerifierObservation(verifier_id="v_alpha", probability=0.99),
            VerifierObservation(verifier_id="v_beta", probability=0.99),
        ]
    )
    assert receipt.calibration_n == 0
    assert receipt.stratum_calibration_n == 0
    assert receipt.conformal_quantile == 1.0
    assert receipt.conformal_set == (0, 1)
    assert receipt.decision == "escalate"


def test_dynamic_verifier_names_and_input_validation() -> None:
    dynamic_ids = ["astra-peer-99", "blood-s0-lint", "custom_reviewer_xyz"]
    fusion = CorrelatedConformalQuorumFusion(alpha=0.1)
    fusion.fit_calibration(
        [
            CalibrationSample(
                verifier_probs={
                    "astra-peer-99": 0.9,
                    "blood-s0-lint": 0.85,
                    "custom_reviewer_xyz": 0.8,
                },
                outcome=1,
            ),
            CalibrationSample(
                verifier_probs={
                    "astra-peer-99": 0.1,
                    "blood-s0-lint": 0.2,
                    "custom_reviewer_xyz": 0.15,
                },
                outcome=0,
            ),
        ]
    )
    receipt = fusion.fuse(
        [VerifierObservation(verifier_id=vid, probability=0.75) for vid in dynamic_ids]
    )
    assert receipt.verifier_ids == tuple(dynamic_ids)

    # Invalid probabilities: NaN, inf, out-of-range, bool.
    for bad_prob in (math.nan, math.inf, -math.inf, -0.01, 1.01, True, False):
        with pytest.raises(ValueError):
            VerifierObservation(verifier_id="v1", probability=bad_prob)  # type: ignore[arg-type]

    # Invalid verifier_id.
    for bad_id in ("", "   ", 123):
        with pytest.raises(ValueError):
            VerifierObservation(verifier_id=bad_id, probability=0.5)  # type: ignore[arg-type]

    # Invalid calibration outcomes.
    for bad_outcome in (True, False, -1, 2, 0.5, "1"):
        with pytest.raises(ValueError):
            CalibrationSample(verifier_probs={"v1": 0.5}, outcome=bad_outcome)  # type: ignore[arg-type]

    # Empty observations and duplicate verifier IDs.
    with pytest.raises(ValueError):
        fusion.fuse([])
    with pytest.raises(ValueError):
        fusion.fuse(
            [
                VerifierObservation(verifier_id="dup", probability=0.5),
                VerifierObservation(verifier_id="dup", probability=0.6),
            ]
        )

    # Invalid alpha on init and fuse.
    for bad_alpha in (0.0, 1.0, -0.1, 1.5, math.nan, True):
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(alpha=bad_alpha)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            fusion.fuse(
                [VerifierObservation(verifier_id="v1", probability=0.5)],
                alpha=bad_alpha,  # type: ignore[arg-type]
            )
