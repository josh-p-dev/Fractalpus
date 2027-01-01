"""Behavioral and anti-INVENTED_CAP tests for EL-3 specialist promotion crucible."""

from __future__ import annotations

import pathlib

import pytest

from fractalpus.auditor_cells.cap_eradication_gate import scan_cap_eradication
from fractalpus.evolution_cells.specialist_promotion_crucible import (
    ACTION_HOLD,
    ACTION_PROMOTE,
    ACTION_QUARANTINE,
    ACTION_RETAIN,
    SCHEMA_VERSION,
    STATE_ACTIVE,
    STATE_QUARANTINED,
    STATE_SHADOW,
    OutcomeReceipt,
    compute_beta_posterior,
    evaluate_promotion_candidate,
    evaluate_specialist_batch,
    load_promotion_receipt,
    thompson_win_probability,
)
from fractalpus.roles.evolver import run_specialist_promotion_crucible


def _build_outcomes(total: int, wins: int, *, scar_on_loss: float = 0.0) -> list[OutcomeReceipt]:
    return [
        OutcomeReceipt(
            ci_first_pass=(idx < wins),
            verifier_pass=(idx < wins),
            scar_delta=0.0 if idx < wins else scar_on_loss,
            receipt_id=f"r-{idx}",
        )
        for idx in range(total)
    ]


def test_promotes_ninety_percent_challenger_over_fifty_five_incumbent(tmp_path: pathlib.Path) -> None:
    challenger = _build_outcomes(20, 18)
    incumbent = _build_outcomes(20, 11)
    receipt_file = tmp_path / "promotion_receipt.v1.json"

    decision = evaluate_promotion_candidate(
        role_id="rust-simd-specialist",
        challenger_outcomes=challenger,
        incumbent_outcomes=incumbent,
        current_state=STATE_SHADOW,
        num_draws=2000,
        seed=17,
        receipt_path=receipt_file,
    )

    assert decision.schema_version == SCHEMA_VERSION
    assert decision.previous_state == STATE_SHADOW
    assert decision.state == STATE_ACTIVE
    assert decision.action == ACTION_PROMOTE
    assert decision.win_probability is not None
    assert decision.win_probability >= 0.85
    assert receipt_file.is_file()

    loaded = load_promotion_receipt(receipt_file)
    assert loaded["schema_version"] == SCHEMA_VERSION
    assert loaded["state"] == STATE_ACTIVE
    assert loaded["role_id"] == "rust-simd-specialist"
    assert loaded["seed"] == 17


def test_quarantines_regressed_twenty_percent_active_role(tmp_path: pathlib.Path) -> None:
    regressed = _build_outcomes(20, 4, scar_on_loss=1.0)
    receipt_file = tmp_path / "regressed.promotion_receipt.v1.json"

    decision = evaluate_promotion_candidate(
        role_id="stale-refactorer",
        challenger_outcomes=regressed,
        current_state=STATE_ACTIVE,
        seed=9,
        receipt_path=receipt_file,
    )

    assert decision.previous_state == STATE_ACTIVE
    assert decision.state == STATE_QUARANTINED
    assert decision.action == ACTION_QUARANTINE
    assert decision.reason == "posterior_mean_regressed"
    assert load_promotion_receipt(receipt_file)["state"] == STATE_QUARANTINED


def test_retains_healthy_active_role_and_holds_low_evidence_shadow() -> None:
    healthy = _build_outcomes(15, 13)
    retain = evaluate_promotion_candidate(
        role_id="healthy-active",
        challenger_outcomes=healthy,
        current_state=STATE_ACTIVE,
        seed=11,
    )
    assert retain.state == STATE_ACTIVE
    assert retain.action == ACTION_RETAIN

    few = _build_outcomes(2, 2)
    hold = evaluate_promotion_candidate(
        role_id="new-shadow",
        challenger_outcomes=few,
        current_state=STATE_SHADOW,
        min_observations=5,
        seed=11,
    )
    assert hold.state == STATE_SHADOW
    assert hold.action == ACTION_HOLD
    assert hold.reason == "insufficient_observations"


def test_seeded_thompson_sampling_is_deterministic() -> None:
    c_post = compute_beta_posterior(_build_outcomes(20, 17))
    i_post = compute_beta_posterior(_build_outcomes(20, 10))
    p1 = thompson_win_probability(c_post, i_post, num_draws=1000, seed=1234)
    p2 = thompson_win_probability(c_post, i_post, num_draws=1000, seed=1234)
    assert p1 == p2
    assert 0.85 <= p1 <= 1.0


def test_scar_delta_penalizes_posterior_reward() -> None:
    clean = compute_beta_posterior([OutcomeReceipt(ci_first_pass=True, verifier_pass=True, scar_delta=0.0)])
    scarred = compute_beta_posterior([OutcomeReceipt(ci_first_pass=True, verifier_pass=True, scar_delta=2.0)])
    assert scarred.mean < clean.mean


def test_batch_evaluates_all_candidates_without_static_cap(tmp_path: pathlib.Path) -> None:
    candidates = [
        {
            "role_id": f"specialist-{idx}",
            "challenger_outcomes": _build_outcomes(10, 9),
            "incumbent_outcomes": _build_outcomes(10, 5),
            "current_state": STATE_SHADOW,
        }
        for idx in range(25)
    ]
    decisions = evaluate_specialist_batch(candidates, receipts_dir=tmp_path, num_draws=600, seed=5)
    assert len(decisions) == len(candidates)
    assert all(d.state == STATE_ACTIVE for d in decisions)
    assert len(list(tmp_path.glob("*.promotion_receipt.v1.json"))) == len(candidates)


def test_evolver_wiring_delegates_to_crucible(tmp_path: pathlib.Path) -> None:
    receipt_file = tmp_path / "wired.promotion_receipt.v1.json"
    result = run_specialist_promotion_crucible(
        role_id="wired-specialist",
        challenger_outcomes=[{"ci_first_pass": True, "verifier_pass": True, "scar_delta": 0.0}] * 18
        + [{"ci_first_pass": False, "verifier_pass": False, "scar_delta": 0.5}] * 2,
        incumbent_outcomes=[{"ci_first_pass": True, "verifier_pass": True, "scar_delta": 0.0}] * 11
        + [{"ci_first_pass": False, "verifier_pass": False, "scar_delta": 0.0}] * 9,
        current_state=STATE_SHADOW,
        seed=42,
        receipt_path=receipt_file,
    )
    assert result["state"] == STATE_ACTIVE
    assert result["schema_version"] == SCHEMA_VERSION
    assert receipt_file.is_file()


def test_zero_invented_cap_findings_on_crucible_module() -> None:
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    target = repo_root / "fractalpus" / "evolution_cells" / "specialist_promotion_crucible.py"
    report = scan_cap_eradication(repo_root, target_paths=[target])
    assert report.findings == []


def test_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="prior_alpha"):
        compute_beta_posterior([], prior_alpha=0.0)
    with pytest.raises(ValueError, match="num_draws"):
        thompson_win_probability(
            compute_beta_posterior([]),
            compute_beta_posterior([]),
            num_draws=0,
        )
    with pytest.raises(ValueError, match="current_state"):
        evaluate_promotion_candidate("bad", [], current_state="UNKNOWN")
