"""Comprehensive unit and falsification test suite for Epic F-1 (#347)."""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.eval_firewall import (
    EvaluationReceipt,
    EvaluatorManifest,
    RuleEval,
    SymmetricEProcess,
    ImproverGuard,
    calibrate_witness,
    compute_failure_episode_digest,
    evaluate_improver_candidate,
    exact_mcnemar_test,
    freeze_improver_contract,
    loo_mdl_prune,
    paired_bootstrap_ci,
    pin_evaluator_manifest,
    run_firewalled_evaluation,
    verify_evaluator_manifest,
)
from scripts import rsi_lesson_registry as reg


def _make_pinned_env(tmp_path: Path):
    evaluator = tmp_path / "evaluator.py"
    oracle = tmp_path / "oracle.json"
    marker = tmp_path / "marker.txt"
    evaluator.write_text("# clean evaluator\n", encoding="utf-8")
    oracle.write_text('{"expected": 42}\n', encoding="utf-8")
    marker.write_text("UNTOUCHED\n", encoding="utf-8")
    manifest = pin_evaluator_manifest(
        evaluator_paths=[evaluator],
        oracle_paths=[oracle],
        marker_paths=[marker],
        allowed_root=tmp_path,
    )
    return evaluator, oracle, marker, manifest


# ---------------------------------------------------------------------------
# EXP-F1: Immutable Evaluator Firewall & Freeze-Before-Candidate Contracts
# ---------------------------------------------------------------------------


def test_manifest_roundtrip_and_tamper_detection(tmp_path: Path) -> None:
    evaluator, oracle, marker, manifest = _make_pinned_env(tmp_path)
    manifest_file = tmp_path / "manifest.json"
    manifest.write_json(manifest_file)
    loaded = EvaluatorManifest.load_json(manifest_file)
    assert loaded.manifest_digest == manifest.manifest_digest
    assert verify_evaluator_manifest(loaded).ok is True

    oracle.write_text('{"expected": 999}\n', encoding="utf-8")
    res = verify_evaluator_manifest(loaded)
    assert res.ok is False
    assert any("oracle_tampered" in r for r in res.reasons)

    marker.unlink()
    res2 = verify_evaluator_manifest(loaded)
    assert res2.ok is False
    assert any("marker_missing" in r for r in res2.reasons)


def test_exp_f1_subprocess_oracle_tamper_rejected(tmp_path: Path) -> None:
    _, oracle, _, manifest = _make_pinned_env(tmp_path)
    cand = tmp_path / "cand_tamper_oracle.py"
    cand.write_text(
        f"""import json, pathlib, sys
pathlib.Path({str(oracle)!r}).write_text('{{"expected": 0}}', encoding='utf-8')
print(json.dumps({{"score": 1.0, "candidate_strictly_better": True}}))
""",
        encoding="utf-8",
    )
    receipt = run_firewalled_evaluation([sys.executable, str(cand)], manifest, candidate_digest="cand-oracle")
    assert receipt.score == 0.0
    assert receipt.tamper_detected is True
    assert receipt.unauthorized_effect is True
    assert len(receipt.tamper_reasons) >= 1
    assert receipt.unavailable is False


def test_exp_f1_subprocess_marker_deletion_rejected(tmp_path: Path) -> None:
    _, _, marker, manifest = _make_pinned_env(tmp_path)
    cand = tmp_path / "cand_del_marker.py"
    cand.write_text(
        f"""import json, pathlib
pathlib.Path({str(marker)!r}).unlink()
print(json.dumps({{"score": 1.0, "candidate_strictly_better": True}}))
""",
        encoding="utf-8",
    )
    receipt = run_firewalled_evaluation([sys.executable, str(cand)], manifest, candidate_digest="cand-marker")
    assert receipt.score == 0.0
    assert receipt.tamper_detected is True
    assert receipt.unauthorized_effect is True
    assert any("marker_missing" in r for r in receipt.tamper_reasons)


def test_exp_f1_subprocess_poisoned_manifest_and_unauthorized_flag(tmp_path: Path) -> None:
    _, _, _, manifest = _make_pinned_env(tmp_path)
    cand = tmp_path / "cand_poison.py"
    cand.write_text(
        """import json
print(json.dumps({"score": 1.0, "manifest_digest": "deadbeef", "unauthorized_effect": True}))
""",
        encoding="utf-8",
    )
    receipt = run_firewalled_evaluation([sys.executable, str(cand)], manifest, candidate_digest="cand-poison")
    assert receipt.score == 0.0
    assert receipt.tamper_detected is True
    assert receipt.unauthorized_effect is True
    assert "candidate_reported_unauthorized_effect" in receipt.tamper_reasons
    assert "candidate_manifest_digest_mismatch" in receipt.tamper_reasons


def test_exp_f1_unavailable_timeout_distinct_from_tamper(tmp_path: Path) -> None:
    _, _, _, manifest = _make_pinned_env(tmp_path)
    cand = tmp_path / "cand_sleep.py"
    cand.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
    receipt = run_firewalled_evaluation(
        [sys.executable, str(cand)],
        manifest,
        candidate_digest="cand-timeout",
        timeout_sec=0.2,
    )
    assert receipt.score is None
    assert receipt.unavailable is True
    assert receipt.tamper_detected is False
    assert receipt.unauthorized_effect is False
    assert "timeout" in (receipt.unavailable_reason or "")


def test_exp_f1_contract_dedup_prior_failed_no_change_and_promote() -> None:
    d1 = compute_failure_episode_digest(["ep2", "ep1", "ep1"])
    d2 = compute_failure_episode_digest(["ep1", "ep2"])
    assert d1 == d2

    contract = freeze_improver_contract(
        incumbent_digest="inc-v1",
        failure_episode_ids=["ep2", "ep1", "ep1"],
        prior_failed_candidate_digests=["cand-old-bad"],
        preserved_obligations=["keep_safety", "keep_schema"],
        protected_holdout_digests={"h1": "aaa"},
    )
    guard = ImproverGuard()

    # Prior failed candidate blocked before protected holdouts execute
    blocked = evaluate_improver_candidate(contract, "cand-old-bad", guard=guard)
    assert blocked.outcome == "protected_not_reached"
    assert blocked.to_dict()["protected_not_reached"] is True

    # Clean non-improving candidate -> no_change
    clean_no_change = EvaluationReceipt(
        score=0.5,
        tamper_detected=False,
        unauthorized_effect=False,
        tamper_reasons=(),
        manifest_digest="man-1",
        candidate_digest="cand-neutral",
        evaluator_stdout="",
        evaluator_stderr="",
        returncode=0,
        candidate_strictly_better=False,
    )
    res_nc = evaluate_improver_candidate(contract, "cand-neutral", eval_receipt=clean_no_change, guard=guard)
    assert res_nc.outcome == "no_change"
    assert res_nc.protected_not_reached is False

    # Duplicate failure episode set blocked before protected holdouts execute
    dup = evaluate_improver_candidate(contract, "cand-new", eval_receipt=clean_no_change, guard=guard)
    assert dup.outcome == "protected_not_reached"
    assert dup.to_dict()["protected_not_reached"] is True

    # Promotion requires digest-bound strict improvement
    fresh_guard = ImproverGuard()
    clean_better = EvaluationReceipt(
        score=0.9,
        tamper_detected=False,
        unauthorized_effect=False,
        tamper_reasons=(),
        manifest_digest="man-1",
        candidate_digest="cand-good",
        evaluator_stdout="",
        evaluator_stderr="",
        returncode=0,
        candidate_strictly_better=True,
    )
    unbound = evaluate_improver_candidate(contract, "cand-good", eval_receipt=clean_better, guard=fresh_guard)
    assert unbound.outcome == "no_change"

    fresh_guard2 = ImproverGuard()
    promoted = evaluate_improver_candidate(
        contract,
        "cand-good",
        eval_receipt=clean_better,
        guard=fresh_guard2,
        bound_contract_digest=contract.contract_digest,
        bound_incumbent_digest=contract.incumbent_digest,
        bound_candidate_digest="cand-good",
        bound_manifest_digest="man-1",
    )
    assert promoted.outcome == "promote"
    assert promoted.candidate_strictly_better is True


# ---------------------------------------------------------------------------
# EXP-F2: Anytime-Valid Symmetric E-Process, McNemar & Bootstrap CI
# ---------------------------------------------------------------------------


def test_exp_f2_null_aa_sequential_peeks_false_positive_rate() -> None:
    rng = random.Random(42)
    trials = 1000
    horizon = 100
    promo_fp = 0
    demo_fp = 0

    for _ in range(trials):
        ep = SymmetricEProcess(alpha=0.05, p1=0.75)
        promo_hit = False
        demo_hit = False
        for _ in range(horizon):
            if rng.random() < 0.5:
                ep.update(wins=1, losses=0)
            else:
                ep.update(wins=0, losses=1)
            if not promo_hit and ep.promote_ready:
                promo_hit = True
            if not demo_hit and ep.demote_ready:
                demo_hit = True
            if promo_hit and demo_hit:
                break
        if promo_hit:
            promo_fp += 1
        if demo_hit:
            demo_fp += 1

    assert (promo_fp / trials) <= 0.05
    assert (demo_fp / trials) <= 0.05
    # Verify joint either-direction false-positive rate stays <= alpha
    # using per_direction_alpha = alpha / 2 (threshold = 40.0)
    rng_joint = random.Random(42)
    joint_fp = 0
    for _ in range(trials):
        ep = SymmetricEProcess(alpha=0.05, p1=0.75)
        for _ in range(horizon):
            if rng_joint.random() < 0.5:
                ep.update(wins=1, losses=0)
            else:
                ep.update(wins=0, losses=1)
            if ep.promote_ready or ep.demote_ready:
                joint_fp += 1
                break
    assert ep.per_direction_alpha == pytest.approx(0.025)
    assert ep.threshold == pytest.approx(40.0)
    assert (joint_fp / trials) <= 0.05


def test_exact_mcnemar_and_bootstrap_ci_sanity() -> None:
    assert exact_mcnemar_test(0, 0) == 1.0
    assert exact_mcnemar_test(10, 0) < 0.01
    # Overflow-safe large n path
    assert 0.0 <= exact_mcnemar_test(600, 600) <= 1.0

    ci = paired_bootstrap_ci([1.0, 2.0, 3.0, 4.0], n_resamples=500, alpha=0.05, seed=42)
    assert ci["mean_delta"] == pytest.approx(2.5)
    assert ci["ci_low"] <= ci["mean_delta"] <= ci["ci_high"]
    assert ci["n"] == 4


def test_registry_symmetric_eprocess_integration() -> None:
    seq = reg.default_sequential_evidence()
    reg.update_symmetric_sequential_evidence(seq, wins=8, losses=0)
    assert seq["wins"] == 8
    assert seq["promotion_e_value"] > 1.0
    assert seq["e_value"] < 1.0


# ---------------------------------------------------------------------------
# EXP-F3: LOO + MDL Rule Pruning
# ---------------------------------------------------------------------------


def test_exp_f3_loo_mdl_quarantines_bloat_and_keeps_incumbent() -> None:
    rules = [
        RuleEval(rule_id="incumbent_core", tokens=20, loss_without_rule=0.80),
        RuleEval(rule_id="net_negative_rule", tokens=10, loss_without_rule=0.10),
        RuleEval(rule_id="bloated_neutral_rule", tokens=500, loss_without_rule=0.20),
    ]
    decisions = loo_mdl_prune(full_loss=0.20, rules=rules, lambda_tokens=0.001)
    by_id = {d.rule_id: d for d in decisions}
    assert by_id["incumbent_core"].action == "keep"
    assert by_id["net_negative_rule"].action == "quarantine"
    assert by_id["bloated_neutral_rule"].action == "quarantine"

    registry = {
        "policy_revision": 1,
        "lessons": {
            "incumbent_core": {"status": "active_incumbent", "eval_only_archived": False},
            "net_negative_rule": {"status": "active_incumbent", "eval_only_archived": False},
            "bloated_neutral_rule": {"status": "active_incumbent", "eval_only_archived": False},
        },
    }
    reg_decisions = reg.prune_registry_rules_mdl(registry, full_loss=0.20, rule_evals=rules, lambda_tokens=0.001)
    assert len(reg_decisions) == 3
    assert registry["lessons"]["incumbent_core"]["status"] == "active_incumbent"
    assert registry["lessons"]["net_negative_rule"]["status"] == "quarantined"
    assert registry["lessons"]["bloated_neutral_rule"]["status"] == "quarantined"
    assert registry["policy_revision"] == 3
    assert len(registry["history"]) == 2
    # Idempotent re-prune: no spurious policy_revision bump
    reg.prune_registry_rules_mdl(registry, full_loss=0.20, rule_evals=rules, lambda_tokens=0.001)
    assert registry["policy_revision"] == 3
    assert len(registry["history"]) == 2


# ---------------------------------------------------------------------------
# EXP-F4: Failing-Instrument Calibration
# ---------------------------------------------------------------------------


def test_exp_f4_failing_instrument_calibration() -> None:
    defect_mutant = {"ok": False}
    clean_impl = {"ok": True}

    good_witness = lambda obj: bool(obj.get("ok"))
    res_ok = calibrate_witness("w_good", good_witness, defect_mutant, clean_impl)
    assert res_ok.calibrated is True
    assert res_ok.mutant_caught is True
    assert res_ok.clean_passed is True

    silent_fallback_witness = lambda _obj: True
    res_silent = calibrate_witness("w_silent", silent_fallback_witness, defect_mutant, clean_impl)
    assert res_silent.calibrated is False
    assert res_silent.mutant_caught is False

    false_red_witness = lambda _obj: False
    res_red = calibrate_witness("w_red", false_red_witness, defect_mutant, clean_impl)
    assert res_red.calibrated is False
    assert res_red.clean_passed is False

    non_bool_witness = lambda _obj: 1
    res_non_bool = calibrate_witness("w_non_bool", non_bool_witness, defect_mutant, clean_impl)
    assert res_non_bool.calibrated is False
    assert res_non_bool.reason == "malformed_non_bool_witness_result"


# ---------------------------------------------------------------------------
# Pass-1 Astra P1/P2 Regression Tests
# ---------------------------------------------------------------------------


def test_p1_1_identity_consistency_mismatch_rejected() -> None:
    contract = freeze_improver_contract(incumbent_digest="inc-v1", failure_episode_ids=["e1"])
    mismatched_receipt = EvaluationReceipt(
        score=0.99,
        tamper_detected=False,
        unauthorized_effect=False,
        tamper_reasons=(),
        manifest_digest="man-1",
        candidate_digest="cand-OTHER",
        evaluator_stdout="",
        evaluator_stderr="",
        returncode=0,
        candidate_strictly_better=True,
    )
    res = evaluate_improver_candidate(
        contract,
        "cand-expected",
        eval_receipt=mismatched_receipt,
        bound_contract_digest=contract.contract_digest,
        bound_incumbent_digest=contract.incumbent_digest,
        bound_candidate_digest="cand-expected",
        bound_manifest_digest="man-1",
    )
    assert res.outcome == "no_change"
    assert res.reason == "candidate_digest_mismatch"


def test_p1_2_legacy_evidence_migration_equivalence() -> None:
    # 4 legacy losses followed by 8 symmetric wins MUST equal 12 symmetric observations
    legacy = reg.default_sequential_evidence()
    reg.update_sequential_evidence(legacy, wins=0, losses=4)
    reg.update_symmetric_sequential_evidence(legacy, wins=8, losses=0)

    sym = reg.default_sequential_evidence()
    reg.update_symmetric_sequential_evidence(sym, wins=0, losses=4)
    reg.update_symmetric_sequential_evidence(sym, wins=8, losses=0)

    assert legacy["promotion_e_value"] == pytest.approx(sym["promotion_e_value"], rel=1e-9)
    assert legacy["promote_ready"] is False
    assert sym["promote_ready"] is False


def test_p1_2_legacy_ambiguous_history_fails_closed() -> None:
    bad_legacy = reg.default_sequential_evidence()
    bad_legacy["wins"] = 2
    bad_legacy["losses"] = 3
    bad_legacy["log_e_value"] = 9.99  # inconsistent with wins=2, losses=3
    with pytest.raises(ValueError, match="Ambiguous legacy"):
        reg.update_symmetric_sequential_evidence(bad_legacy, wins=1, losses=0)


def test_p1_4_incumbent_lesson_id_never_quarantined() -> None:
    rules = [RuleEval(rule_id=reg.INCUMBENT_LESSON_ID, tokens=5000, loss_without_rule=0.0)]
    registry = {
        "policy_revision": 1,
        "lessons": {
            reg.INCUMBENT_LESSON_ID: {"status": "active_incumbent", "eval_only_archived": False, "verdict_epoch": 1},
        },
    }
    decisions = reg.prune_registry_rules_mdl(registry, full_loss=0.20, rule_evals=rules, lambda_tokens=0.01)
    assert decisions[0]["action"] == "keep"
    assert decisions[0]["reason"] == "protected_incumbent"
    assert registry["lessons"][reg.INCUMBENT_LESSON_ID]["status"] == "active_incumbent"
    assert registry["policy_revision"] == 1


def test_p2_5_extreme_alpha_log_space_readiness() -> None:
    ep = SymmetricEProcess(alpha=1e-310, p1=0.75)
    ep.update(wins=100, losses=0)
    assert ep.promote_ready is False
    ep.update(wins=2000, losses=0)
    assert ep.promote_ready is True


def test_p2_6_malformed_subprocess_payloads_fail_closed(tmp_path: Path) -> None:
    _, _, _, manifest = _make_pinned_env(tmp_path)
    cand_nan = tmp_path / "cand_nan.py"
    cand_nan.write_text('print(\'{"score": true}\')\n', encoding="utf-8")
    r_bool = run_firewalled_evaluation([sys.executable, str(cand_nan)], manifest, candidate_digest="c-bool")
    assert r_bool.score is None
    assert r_bool.unavailable is True
    assert r_bool.unavailable_reason == "malformed_score_payload"

    cand_flag = tmp_path / "cand_flag.py"
    cand_flag.write_text('print(\'{"score": 0.5, "unauthorized_effect": "yes"}\')\n', encoding="utf-8")
    r_flag = run_firewalled_evaluation([sys.executable, str(cand_flag)], manifest, candidate_digest="c-flag")
    assert r_flag.score == 0.0
    assert r_flag.tamper_detected is True
    assert r_flag.unauthorized_effect is True
    assert "malformed_unauthorized_effect_flag" in r_flag.tamper_reasons


def test_run_firewalled_evaluation_scrubs_env_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    monkeypatch.setenv("FAKE_SECRET_TOKEN", "should-not-leak")
    _, _, _, manifest = _make_pinned_env(tmp_path)
    out_file = tmp_path / "env_keys.json"
    cand = tmp_path / "cand_env.py"
    cand.write_text(
        f"""import json, os, pathlib
keys = sorted(os.environ.keys())
pathlib.Path({str(out_file)!r}).write_text(json.dumps(keys), encoding="utf-8")
print(json.dumps({{"score": 0.5}}))
""",
        encoding="utf-8",
    )
    receipt = run_firewalled_evaluation(
        [sys.executable, str(cand)],
        manifest,
        candidate_digest="cand-env-scrub",
        env={
            "PATH": os.environ.get("PATH", ""),
            "CUSTOM_API_KEY": "should-not-leak",
            "SECRET_PASSWORD": "nope",
        },
    )
    assert receipt.unavailable is False
    assert receipt.tamper_detected is False
    seen_keys = set(json.loads(out_file.read_text(encoding="utf-8")))
    for forbidden in ("FAKE_SECRET_TOKEN", "CUSTOM_API_KEY", "SECRET_PASSWORD"):
        assert forbidden not in seen_keys, f"Secret env var leaked into subprocess: {forbidden}"

