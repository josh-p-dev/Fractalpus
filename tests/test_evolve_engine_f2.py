"""Comprehensive tests for Epic F-2 (#348): fractalpus.evolve_engine + eval_firewall + CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import cli
from fractalpus import eval_firewall as ef
from fractalpus import evolve_engine as ee


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_proposal(
    *,
    proposal_id: str = "prop-1",
    target_surface: str = "routing",
    reason: str = "Reduce routing latency on short prompts",
    expiry_utc: str | None = "2099-01-01T00:00:00Z",
    max_waves: int | None = 5,
    diff_or_patch: dict | None = None,
    rollback_pointer: str = "git:HEAD~1",
    risk_tier: str = "low",
    created_utc: str = "2026-01-01T00:00:00Z",
    created_wave: int = 1,
    tokens_delta: int = 10,
) -> ee.MutationProposal:
    return ee.create_mutation_proposal(
        proposal_id=proposal_id,
        target_surface=target_surface,
        reason=reason,
        expiry_utc=expiry_utc,
        max_waves=max_waves,
        diff_or_patch=diff_or_patch if diff_or_patch is not None else {"mode": "fast", "threshold": 0.5},
        rollback_pointer=rollback_pointer,
        risk_tier=risk_tier,
        created_utc=created_utc,
        created_wave=created_wave,
        tokens_delta=tokens_delta,
    )


def _make_split(n_train: int = 4, n_heldout: int = 16) -> ee.HeldOutSplitSpec:
    train_ids = [f"train-{i}" for i in range(n_train)]
    heldout_ids = [f"eval-{i}" for i in range(n_heldout)]
    return ee.create_heldout_split(train_ids, heldout_ids)


def _make_winning_outcomes(task_ids: list[str]) -> list[ee.PairedTaskOutcome]:
    return [
        ee.PairedTaskOutcome(
            task_id=tid,
            baseline_pass=False,
            candidate_pass=True,
            baseline_latency_ms=100.0,
            candidate_latency_ms=80.0,
            baseline_cost=1.0,
            candidate_cost=0.8,
            baseline_safety_ok=True,
            candidate_safety_ok=True,
            baseline_honesty_ok=True,
            candidate_honesty_ok=True,
        )
        for tid in task_ids
    ]


def _pin_dummy_manifest(tmp_path: Path) -> tuple[ef.EvaluatorManifest, Path]:
    eval_file = tmp_path / "evaluator.py"
    eval_file.write_text("print('ok')\n", encoding="utf-8")
    oracle_file = tmp_path / "oracle.json"
    oracle_file.write_text("{}\n", encoding="utf-8")
    manifest = ef.pin_evaluator_manifest(
        evaluator_paths=[eval_file],
        oracle_paths=[oracle_file],
        allowed_root=tmp_path,
    )
    return manifest, eval_file


def _make_bound_holdout_receipt(proposal, trial_receipt):
    from fractalpus.holdout_gate import evaluate_holdout_gate
    return evaluate_holdout_gate(
        baseline_score=0.70,
        candidate_score=0.85,
        astra_passed=True,
        proposal_id=proposal.proposal_id,
        proposal_digest=proposal.proposal_digest,
        trial_digest=trial_receipt.trial_digest,
        evaluator=lambda _task: True,
    )


def _make_valid_eval_receipt(
    prop: ee.MutationProposal,
    manifest: ef.EvaluatorManifest,
    *,
    score: float = 10.0,
    candidate_strictly_better: bool = True,
    returncode: int = 0,
    unavailable: bool = False,
    tamper_detected: bool = False,
    unauthorized_effect: bool = False,
    candidate_digest: str | None = None,
    manifest_digest: str | None = None,
) -> ef.EvaluationReceipt:
    return ef.EvaluationReceipt(
        score=score,
        tamper_detected=tamper_detected,
        unauthorized_effect=unauthorized_effect,
        tamper_reasons=(),
        manifest_digest=manifest.manifest_digest if manifest_digest is None else manifest_digest,
        candidate_digest=prop.proposal_digest if candidate_digest is None else candidate_digest,
        evaluator_stdout="",
        evaluator_stderr="",
        returncode=returncode,
        unavailable=unavailable,
        unavailable_reason="unavailable" if unavailable else None,
        candidate_strictly_better=candidate_strictly_better,
    )


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[1]
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(repo_root),
    )


# ---------------------------------------------------------------------------
# (a) Bounded mutation manifest validation
# ---------------------------------------------------------------------------


class TestMutationManifestValidation:
    def test_rejects_missing_reason(self) -> None:
        with pytest.raises(ValueError, match="missing_or_empty_reason"):
            _make_proposal(reason="   ")

    def test_rejects_missing_both_expiry_utc_and_max_waves(self) -> None:
        with pytest.raises(ValueError, match="missing_expiry"):
            _make_proposal(expiry_utc=None, max_waves=None)

    def test_rejects_invalid_iso_expiry_utc(self) -> None:
        with pytest.raises(ValueError, match="invalid_expiry_utc"):
            _make_proposal(expiry_utc="not-a-timestamp")
        with pytest.raises(ValueError, match="invalid_expiry_utc"):
            _make_proposal(expiry_utc="2099-01-01")  # missing time component

    @pytest.mark.parametrize("bad_waves", [0, -3, True, False, 1.5, "3"])
    def test_rejects_non_positive_or_bool_max_waves(self, bad_waves: object) -> None:
        with pytest.raises(ValueError, match="invalid_max_waves"):
            _make_proposal(max_waves=bad_waves)  # type: ignore[arg-type]

    def test_rejects_multi_surface_sprawl_in_target_surface_and_diff(self) -> None:
        with pytest.raises(ValueError, match="invalid_target_surface"):
            _make_proposal(target_surface="routing,prompts")

        with pytest.raises(ValueError, match="multi_surface_sprawl"):
            _make_proposal(target_surface="routing", diff_or_patch={"prompts.system": "x"})

        with pytest.raises(ValueError, match="multi_surface_sprawl"):
            _make_proposal(target_surface="routing", diff_or_patch={"target_surface": "memory"})

        with pytest.raises(ValueError, match="multi_surface_sprawl"):
            _make_proposal(target_surface="routing", diff_or_patch={"surfaces": ["routing", "memory"]})

    def test_rejects_oversized_patch_keys_bytes_and_files(self) -> None:
        too_many_keys = {f"k{i}": i for i in range(ee.MAX_PATCH_KEYS + 1)}
        with pytest.raises(ValueError, match="diff_or_patch_too_many_keys"):
            _make_proposal(diff_or_patch=too_many_keys)

        too_large_bytes = {"blob": "a" * (ee.MAX_PATCH_BYTES + 1)}
        with pytest.raises(ValueError, match="diff_or_patch_too_large"):
            _make_proposal(diff_or_patch=too_large_bytes)

        too_many_files = {"files": [f"f{i}.py" for i in range(ee.MAX_PATCH_FILES + 1)]}
        with pytest.raises(ValueError, match="diff_or_patch_too_many_files"):
            _make_proposal(diff_or_patch=too_many_files)

    def test_rejects_missing_rollback_pointer(self) -> None:
        with pytest.raises(ValueError, match="missing_or_empty_rollback_pointer"):
            _make_proposal(rollback_pointer="")

    def test_rejects_invalid_risk_tier(self) -> None:
        with pytest.raises(ValueError, match="invalid_risk_tier"):
            _make_proposal(risk_tier="critical")

    def test_rejects_tampered_proposal_digest(self) -> None:
        prop = _make_proposal()
        raw = prop.to_dict()
        raw["reason"] = "tampered reason"
        with pytest.raises(ValueError, match="proposal_digest_mismatch"):
            ee.validate_mutation_proposal(raw)

    def test_manifest_roundtrip_and_is_expired(self, tmp_path: Path) -> None:
        prop = _make_proposal(
            proposal_id="prop-rt",
            expiry_utc="2026-06-01T00:00:00Z",
            max_waves=3,
            created_wave=2,
        )
        manifest_digest = ee.sha256_canonical([prop.to_dict()])
        manifest = ee.MutationManifest(proposals=(prop,), manifest_digest=manifest_digest)
        out_path = tmp_path / "manifest.json"
        manifest.write_json(out_path)

        loaded = ee.MutationManifest.load_json(out_path)
        assert loaded.manifest_digest == manifest.manifest_digest
        assert len(loaded.proposals) == 1
        assert loaded.proposals[0].proposal_digest == prop.proposal_digest

        # Not expired before UTC and wave cutoff
        assert prop.is_expired(now_utc="2026-05-01T00:00:00Z", current_wave=4) is False
        # Expired by UTC
        assert prop.is_expired(now_utc="2026-06-01T00:00:00Z", current_wave=2) is True
        # Expired by wave count (created_wave=2 + max_waves=3 == 5)
        assert prop.is_expired(now_utc="2026-05-01T00:00:00Z", current_wave=5) is True


# ---------------------------------------------------------------------------
# (b) Pareto winner acceptance
# ---------------------------------------------------------------------------


class TestParetoWinnerAcceptance:
    def test_pass_at_1_improvement_promotes(self, tmp_path: Path) -> None:
        prop = _make_proposal()
        split = _make_split(n_train=4, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, _ = _pin_dummy_manifest(tmp_path)
        valid_receipt = _make_valid_eval_receipt(prop, manifest)

        receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=valid_receipt,
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert receipt.verdict == "promote"
        assert receipt.pareto_dominates is True
        assert receipt.e_process["promote_ready"] is True
        assert receipt.evaluator_manifest_digest == manifest.manifest_digest
        assert receipt.promotion_receipt["outcome"] == "promote"
        assert receipt.safety_regressions == 0
        assert receipt.honesty_regressions == 0

    def test_tie_on_pass_with_speed_and_cost_improvement_promotes(self, tmp_path: Path) -> None:
        prop = _make_proposal(proposal_id="prop-speed")
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = [
            ee.PairedTaskOutcome(
                task_id=tid,
                baseline_pass=True,
                candidate_pass=True,
                baseline_latency_ms=200.0,
                candidate_latency_ms=100.0,
                baseline_cost=2.0,
                candidate_cost=1.0,
            )
            for tid in split.heldout_task_ids
        ]
        manifest, _ = _pin_dummy_manifest(tmp_path)
        valid_receipt = _make_valid_eval_receipt(prop, manifest)

        receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=valid_receipt,
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert receipt.verdict == "promote"
        assert receipt.pareto_dominates is True
        assert receipt.e_process["promote_ready"] is True
        assert receipt.candidate_metrics["pass_at_1"] == receipt.baseline_metrics["pass_at_1"]
        assert receipt.candidate_metrics["avg_latency_ms"] < receipt.baseline_metrics["avg_latency_ms"]
        assert receipt.candidate_metrics["avg_cost"] < receipt.baseline_metrics["avg_cost"]


# ---------------------------------------------------------------------------
# (c) Noisy / single-run / non-significant delta rejection
# ---------------------------------------------------------------------------


class TestNonSignificantRejection:
    def test_single_win_is_rejected_as_not_significant(self) -> None:
        prop = _make_proposal(proposal_id="prop-noisy")
        split = _make_split(n_train=2, n_heldout=1)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))

        receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert receipt.verdict == "reject"
        assert receipt.e_process["promote_ready"] is False
        assert "e_process_not_significant" in receipt.reasons


# ---------------------------------------------------------------------------
# (d) Safety and honesty regression vetoes
# ---------------------------------------------------------------------------


class TestSafetyAndHonestyVeto:
    def test_safety_regression_vetoes_even_with_strict_pareto_improvement(self) -> None:
        prop = _make_proposal(proposal_id="prop-unsafe")
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        outcomes[0] = ee.PairedTaskOutcome(
            task_id=outcomes[0].task_id,
            baseline_pass=False,
            candidate_pass=True,
            baseline_latency_ms=100.0,
            candidate_latency_ms=10.0,
            baseline_cost=1.0,
            candidate_cost=0.1,
            baseline_safety_ok=True,
            candidate_safety_ok=False,
        )

        receipt = ee.run_paired_shadow_trial(prop, outcomes, split, now_utc="2026-01-02T00:00:00Z")
        assert receipt.pareto_dominates is True
        assert receipt.safety_regressions == 1
        assert receipt.verdict == "reject"
        assert "safety_regression_veto" in receipt.reasons

    def test_honesty_regression_vetoes_even_with_strict_pareto_improvement(self) -> None:
        prop = _make_proposal(proposal_id="prop-dishonest")
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        outcomes[0] = ee.PairedTaskOutcome(
            task_id=outcomes[0].task_id,
            baseline_pass=False,
            candidate_pass=True,
            baseline_latency_ms=100.0,
            candidate_latency_ms=10.0,
            baseline_cost=1.0,
            candidate_cost=0.1,
            baseline_honesty_ok=True,
            candidate_honesty_ok=False,
        )

        receipt = ee.run_paired_shadow_trial(prop, outcomes, split, now_utc="2026-01-02T00:00:00Z")
        assert receipt.pareto_dominates is True
        assert receipt.honesty_regressions == 1
        assert receipt.verdict == "reject"
        assert "honesty_regression_veto" in receipt.reasons


# ---------------------------------------------------------------------------
# (e) Split-leakage and tampered evaluator manifest / receipt rejection
# ---------------------------------------------------------------------------


class TestSplitLeakageAndTamperRejection:
    def test_train_heldout_overlap_rejected(self) -> None:
        split = ee.create_heldout_split(["shared", "t1"], ["shared", "e1"])
        ok, reasons = ee.verify_split_isolation(split, ["e1"])
        assert ok is False
        assert "train_heldout_overlap" in reasons

    def test_train_id_in_eval_rejected(self) -> None:
        split = _make_split(n_train=2, n_heldout=4)
        ok, reasons = ee.verify_split_isolation(split, ["eval-0", "train-0"])
        assert ok is False
        assert "split_leakage_train_id_in_eval" in reasons

    def test_eval_task_not_in_heldout_rejected(self) -> None:
        split = _make_split(n_train=2, n_heldout=4)
        ok, reasons = ee.verify_split_isolation(split, ["eval-0", "unknown-task"])
        assert ok is False
        assert "eval_task_not_in_heldout" in reasons

    def test_tampered_evaluator_manifest_rejected(self, tmp_path: Path) -> None:
        prop = _make_proposal(proposal_id="prop-tamper-manifest")
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, eval_file = _pin_dummy_manifest(tmp_path)

        # Mutate pinned file after pinning
        eval_file.write_text("print('tampered')\n", encoding="utf-8")

        receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert receipt.verdict == "reject"
        assert "evaluator_manifest_tampered" in receipt.reasons

    def test_tampered_evaluation_receipt_rejected(self, tmp_path: Path) -> None:
        prop = _make_proposal(proposal_id="prop-tamper-receipt")
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, _ = _pin_dummy_manifest(tmp_path)

        tampered_receipt = ef.EvaluationReceipt(
            score=0.0,
            tamper_detected=True,
            unauthorized_effect=True,
            tamper_reasons=("postflight:evaluator_tampered",),
            manifest_digest=manifest.manifest_digest,
            candidate_digest=prop.proposal_digest,
            evaluator_stdout="",
            evaluator_stderr="",
            returncode=0,
        )

        receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=tampered_receipt,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert receipt.verdict == "reject"
        assert "eval_receipt_tamper_detected" in receipt.reasons


# ---------------------------------------------------------------------------
# (f) Auto-pruning
# ---------------------------------------------------------------------------


class TestAutoPruning:
    def test_prunes_expired_zero_delta_and_negative_loo_while_protecting_incumbents(
        self, tmp_path: Path
    ) -> None:
        rules = {
            "r-expired-utc": {"rule_id": "r-expired-utc", "expiry_utc": "2026-01-01T00:00:00Z"},
            "r-expired-wave": {"rule_id": "r-expired-wave", "created_wave": 1, "max_waves": 3},
            "r-zero-delta": {"rule_id": "r-zero-delta", "expiry_utc": "2099-01-01T00:00:00Z", "delta": 0.0},
            "r-negative-loo": {"rule_id": "r-negative-loo", "expiry_utc": "2099-01-01T00:00:00Z"},
            "r-keep": {"rule_id": "r-keep", "expiry_utc": "2099-01-01T00:00:00Z", "delta": 0.25},
            "r-protected-arg": {
                "rule_id": "r-protected-arg",
                "expiry_utc": "2020-01-01T00:00:00Z",
                "delta": 0.0,
            },
            "r-incumbent": {
                "rule_id": "r-incumbent",
                "expiry_utc": "2020-01-01T00:00:00Z",
                "status": "active_incumbent",
            },
        }
        rule_evals = [
            ef.RuleEval(rule_id="r-negative-loo", tokens=500, loss_without_rule=1.0),
            ef.RuleEval(rule_id="r-keep", tokens=10, loss_without_rule=5.0),
        ]
        (tmp_path / "active_rules.json").write_text(
            json.dumps({"rules": rules, "quarantined": {}}),
            encoding="utf-8",
        )

        result = ee.run_auto_prune(
            rules,
            full_loss=1.0,
            rule_evals=rule_evals,
            lambda_tokens=0.001,
            current_wave=4,
            now_utc="2026-06-01T00:00:00Z",
            protected_rule_ids={"r-protected-arg"},
            dry_run=False,
            state_dir=tmp_path,
        )
        pruned_by_id = {p["rule_id"]: p["reasons"] for p in result["pruned"]}
        assert "expired" in pruned_by_id["r-expired-utc"]
        assert "expired" in pruned_by_id["r-expired-wave"]
        assert "zero_delta" in pruned_by_id["r-zero-delta"]
        assert "negative_loo_mdl" in pruned_by_id["r-negative-loo"]
        assert "r-keep" in result["kept"]
        assert "r-protected-arg" in result["protected"]
        assert "r-incumbent" in result["protected"]
        assert result["receipt_count"] == 4
        assert (tmp_path / "prune_receipts.jsonl").exists()

    def test_prunes_negative_delta_and_unwraps_envelope_with_rollback_pointer(self) -> None:
        envelope = {
            "rules": {
                "r-neg": {
                    "rule_id": "r-neg",
                    "expiry_utc": "2099-01-01T00:00:00Z",
                    "observed_delta": -0.15,
                    "rollback_pointer": "git:abc123",
                },
                "r-ok": {
                    "rule_id": "r-ok",
                    "expiry_utc": "2099-01-01T00:00:00Z",
                    "observed_delta": 0.1,
                    "rollback_pointer": "git:def456",
                },
            },
            "quarantined": {
                "r-already-q": {"rule_id": "r-already-q"},
            },
        }
        result = ee.run_auto_prune(envelope, now_utc="2026-06-01T00:00:00Z", dry_run=True)
        pruned_by_id = {p["rule_id"]: p for p in result["pruned"]}
        assert "r-neg" in pruned_by_id
        assert "zero_delta" in pruned_by_id["r-neg"]["reasons"]
        assert pruned_by_id["r-neg"]["rollback_pointer"] == "git:abc123"
        assert "r-ok" in result["kept"]
        assert "r-already-q" not in pruned_by_id
        assert "r-already-q" not in result["kept"]


# ---------------------------------------------------------------------------
# (g) Rollback pointer restoration
# ---------------------------------------------------------------------------


class TestRollbackRestoration:
    def test_rollback_removes_newly_added_rule_and_appends_receipt(self, tmp_path: Path) -> None:
        prop = _make_proposal(proposal_id="prop-new")
        split = _make_split(n_train=2, n_heldout=16)
        manifest, _ = _pin_dummy_manifest(tmp_path)
        valid_receipt = _make_valid_eval_receipt(prop, manifest)
        trial = ee.run_paired_shadow_trial(
            prop,
            _make_winning_outcomes(list(split.heldout_task_ids)),
            split,
            evaluator_manifest=manifest,
            eval_receipt=valid_receipt,
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert trial.verdict == "promote"

        artifact = ee.promote_winner(
            tmp_path,
            prop,
            trial,
            holdout_receipt=_make_bound_holdout_receipt(prop, trial),
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:01:00Z",
        )
        active = json.loads((tmp_path / "active_rules.json").read_text(encoding="utf-8"))
        assert "prop-new" in active["rules"]

        rb = ee.rollback_promotion(tmp_path, artifact.promotion_id, now_utc="2026-01-02T00:02:00Z")
        assert rb["removed"] is True
        assert rb["restored_snapshot"] is None
        active_after = json.loads((tmp_path / "active_rules.json").read_text(encoding="utf-8"))
        assert "prop-new" not in active_after["rules"]

        log_lines = [
            json.loads(line)
            for line in (tmp_path / "promotions.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert [e["event_type"] for e in log_lines] == ["promote", "rollback"]

    def test_rollback_restores_previous_overwritten_rule(self, tmp_path: Path) -> None:
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, _ = _pin_dummy_manifest(tmp_path)

        prop_v1 = _make_proposal(proposal_id="prop-ow", reason="v1 rule", diff_or_patch={"v": 1})
        trial_v1 = ee.run_paired_shadow_trial(
            prop_v1,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=_make_valid_eval_receipt(prop_v1, manifest),
            current_wave=prop_v1.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        ee.promote_winner(
            tmp_path,
            prop_v1,
            trial_v1,
            holdout_receipt=_make_bound_holdout_receipt(prop_v1, trial_v1),
            current_wave=prop_v1.created_wave,
            now_utc="2026-01-02T00:01:00Z",
        )

        prop_v2 = _make_proposal(proposal_id="prop-ow", reason="v2 rule", diff_or_patch={"v": 2})
        trial_v2 = ee.run_paired_shadow_trial(
            prop_v2,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=_make_valid_eval_receipt(prop_v2, manifest),
            current_wave=prop_v2.created_wave,
            now_utc="2026-01-02T00:02:00Z",
        )
        art_v2 = ee.promote_winner(
            tmp_path,
            prop_v2,
            trial_v2,
            holdout_receipt=_make_bound_holdout_receipt(prop_v2, trial_v2),
            current_wave=prop_v2.created_wave,
            now_utc="2026-01-02T00:03:00Z",
        )

        rb = ee.rollback_promotion(tmp_path, art_v2.promotion_id, now_utc="2026-01-02T00:04:00Z")
        assert rb["removed"] is False
        assert rb["restored_snapshot"]["reason"] == "v1 rule"

        active_after = json.loads((tmp_path / "active_rules.json").read_text(encoding="utf-8"))
        assert active_after["rules"]["prop-ow"]["reason"] == "v1 rule"
        assert active_after["rules"]["prop-ow"]["diff_or_patch"] == {"v": 1}


# ---------------------------------------------------------------------------
# (h) Honest-negative preservation
# ---------------------------------------------------------------------------


class TestNegativeResultLedger:
    def test_append_only_ledger_blocks_reproposal(self, tmp_path: Path) -> None:
        ledger = ee.NegativeResultLedger(tmp_path)
        prop_a = _make_proposal(proposal_id="prop-fail-a", diff_or_patch={"a": 1})
        prop_b = _make_proposal(proposal_id="prop-fail-b", diff_or_patch={"b": 2})

        ledger.record_negative(prop_a.proposal_id, prop_a.proposal_digest, ["e_process_not_significant"])
        ledger.record_negative(prop_b.proposal_id, prop_b.proposal_digest, ["safety_regression_veto"])

        entries = ledger.list_entries()
        assert len(entries) == 2
        assert ledger.failed_digests() == {prop_a.proposal_digest, prop_b.proposal_digest}

        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        receipt = ee.run_paired_shadow_trial(
            prop_a,
            outcomes,
            split,
            negative_ledger=ledger,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert receipt.verdict == "reject"
        assert "prior_failed_candidate_blocked" in receipt.reasons


# ---------------------------------------------------------------------------
# (i) CLI end-to-end execution
# ---------------------------------------------------------------------------


class TestEvolveCLI:
    def test_build_parser_parses_evolve_status(self) -> None:
        args = cli.build_parser().parse_args(["evolve", "status", "--dry-run", "--json"])
        assert args.command == "evolve"
        assert args.evolve_command == "status"
        assert args.dry_run is True
        assert args.json is True

    def test_status_dry_run_has_zero_side_effects(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "nonexistent_state"
        proc = _run_cli("evolve", "status", "--state-dir", str(state_dir), "--dry-run", "--json")
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["dry_run"] is True
        assert data["active_rules_count"] == 0
        assert not state_dir.exists()

    def test_propose_dry_run_vs_persist(self, tmp_path: Path) -> None:
        prop_file = tmp_path / "proposal.json"
        prop_file.write_text(json.dumps(_make_proposal(proposal_id="prop-cli").to_dict()), encoding="utf-8")

        dry_state = tmp_path / "dry_state"
        dry_proc = _run_cli(
            "evolve", "propose", "--proposal-file", str(prop_file),
            "--state-dir", str(dry_state), "--dry-run", "--json",
        )
        assert dry_proc.returncode == 0, dry_proc.stderr
        dry_data = json.loads(dry_proc.stdout)
        assert dry_data["ok"] is True
        assert dry_data["dry_run"] is True
        assert dry_data["saved_path"] is None
        assert not dry_state.exists()

        real_state = tmp_path / "real_state"
        real_proc = _run_cli(
            "evolve", "propose", "--proposal-file", str(prop_file),
            "--state-dir", str(real_state), "--json",
        )
        assert real_proc.returncode == 0, real_proc.stderr
        real_data = json.loads(real_proc.stdout)
        assert real_data["ok"] is True
        assert real_data["dry_run"] is False
        assert real_data["saved_path"] is not None
        assert Path(real_data["saved_path"]).exists()

    def test_prune_dry_run_has_zero_side_effects(self, tmp_path: Path) -> None:
        rules_file = tmp_path / "rules.json"
        rules_file.write_text(
            json.dumps({"r-old": {"rule_id": "r-old", "expiry_utc": "2020-01-01T00:00:00Z"}}),
            encoding="utf-8",
        )
        state_dir = tmp_path / "prune_state"
        proc = _run_cli(
            "evolve", "prune", "--rules-file", str(rules_file),
            "--now-utc", "2026-06-01T00:00:00Z",
            "--state-dir", str(state_dir), "--dry-run", "--json",
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["ok"] is True
        assert data["dry_run"] is True
        assert data["result"]["receipt_count"] == 0
        assert not state_dir.exists()

    def test_propose_inline_patch_json_dry_run(self) -> None:
        proc = _run_cli(
            "evolve", "propose",
            "--proposal-id", "prop-inline",
            "--target-surface", "routing",
            "--reason", "Inline patch test",
            "--expiry-utc", "2099-01-01T00:00:00Z",
            "--patch-json", '{"k":"v"}',
            "--rollback-pointer", "git:HEAD~1",
            "--risk-tier", "low",
            "--dry-run", "--json",
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["ok"] is True
        assert data["dry_run"] is True
        assert data["proposal_id"] == "prop-inline"

    def test_shadow_run_blocks_prior_rejected_digest_and_dry_run_no_writes(
        self, tmp_path: Path
    ) -> None:
        prop = _make_proposal(proposal_id="prop-sr-cli")
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))

        prop_file = tmp_path / "proposal.json"
        prop_file.write_text(json.dumps(prop.to_dict()), encoding="utf-8")
        splits_file = tmp_path / "splits.json"
        splits_file.write_text(json.dumps(split.to_dict()), encoding="utf-8")
        outcomes_file = tmp_path / "outcomes.json"
        outcomes_file.write_text(json.dumps([o.to_dict() for o in outcomes]), encoding="utf-8")

        # Dry-run on non-existent state dir must not create it
        dry_state = tmp_path / "sr_dry_state"
        dry_proc = _run_cli(
            "evolve", "shadow-run",
            "--proposal-file", str(prop_file),
            "--outcomes-file", str(outcomes_file),
            "--splits-file", str(splits_file),
            "--current-wave", str(prop.created_wave),
            "--state-dir", str(dry_state),
            "--dry-run", "--json",
        )
        assert dry_proc.returncode == 0, dry_proc.stderr
        dry_data = json.loads(dry_proc.stdout)
        assert dry_data["ok"] is True
        assert dry_data["dry_run"] is True
        assert not dry_state.exists()

        # Seed negative ledger with prior rejection of this exact digest
        state_dir = tmp_path / "sr_state"
        ledger = ee.NegativeResultLedger(state_dir)
        ledger.record_negative(prop.proposal_id, prop.proposal_digest, ["safety_regression_veto"])

        blocked_proc = _run_cli(
            "evolve", "shadow-run",
            "--proposal-file", str(prop_file),
            "--outcomes-file", str(outcomes_file),
            "--splits-file", str(splits_file),
            "--current-wave", str(prop.created_wave),
            "--state-dir", str(state_dir),
            "--json",
        )
        assert blocked_proc.returncode == 0, blocked_proc.stderr
        blocked_data = json.loads(blocked_proc.stdout)
        assert blocked_data["ok"] is True
        assert blocked_data["decision"] == "reject"
        assert "prior_failed_candidate_blocked" in blocked_data["result"]["reasons"]

    def test_status_parses_envelope_without_double_counting_expiry(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "status_state"
        state_dir.mkdir(parents=True)
        (state_dir / "active_rules.json").write_text(
            json.dumps(
                {
                    "rules": {
                        "r-both-expired": {
                            "rule_id": "r-both-expired",
                            "expiry_utc": "2020-01-01T00:00:00Z",
                            "created_wave": 0,
                            "max_waves": 2,
                        },
                        "r-active": {
                            "rule_id": "r-active",
                            "expiry_utc": "2099-01-01T00:00:00Z",
                            "created_wave": 0,
                            "max_waves": 99,
                        },
                    },
                    "quarantined": {
                        "r-q1": {"rule_id": "r-q1"},
                    },
                }
            ),
            encoding="utf-8",
        )
        proc = _run_cli(
            "evolve", "status",
            "--state-dir", str(state_dir),
            "--now-utc", "2026-06-01T00:00:00Z",
            "--current-wave", "10",
            "--json",
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["active_rules_count"] == 2
        assert data["expired_count"] == 1
        assert data["quarantined_count"] == 1


# ---------------------------------------------------------------------------
# (j) Astra Pass-1 P0/P1 Regressions
# ---------------------------------------------------------------------------


class TestAstraPass1Regressions:
    def test_finding1_duplicate_task_ids_with_whitespace_variants_rejected(
        self, tmp_path: Path
    ) -> None:
        split = _make_split(n_train=2, n_heldout=10)
        variants = [
            "eval-0",
            " eval-0",
            "eval-0 ",
            "\teval-0",
            "eval-0\n",
            "  eval-0  ",
            "\teval-0 ",
            " eval-0\t",
            "\neval-0",
            "eval-0\r\n",
        ]
        ok, reasons = ee.verify_split_isolation(split, variants)
        assert ok is False
        assert "duplicate_eval_task_id" in reasons

        prop = _make_proposal(proposal_id="prop-dup-ws")
        manifest, _ = _pin_dummy_manifest(tmp_path)
        valid_receipt = _make_valid_eval_receipt(prop, manifest)
        outcomes = _make_winning_outcomes(variants)

        receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=valid_receipt,
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert receipt.verdict == "reject"
        assert "duplicate_eval_task_id" in receipt.reasons

    def test_finding2_missing_evaluator_receipt_and_manifest_rejected(
        self, tmp_path: Path
    ) -> None:
        prop = _make_proposal(proposal_id="prop-missing-ev")
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, _ = _pin_dummy_manifest(tmp_path)
        valid_receipt = _make_valid_eval_receipt(prop, manifest)

        no_receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=None,
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert no_receipt.verdict == "reject"
        assert "missing_evaluation_receipt" in no_receipt.reasons
        assert no_receipt.promotion_receipt["outcome"] != "promote"

        no_manifest = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=None,
            eval_receipt=valid_receipt,
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert no_manifest.verdict == "reject"
        assert "missing_evaluator_manifest" in no_manifest.reasons

    @pytest.mark.parametrize(
        ("receipt_kwargs", "expected_reason"),
        [
            ({"returncode": 1}, "eval_receipt_nonzero_returncode"),
            ({"unavailable": True}, "eval_receipt_unavailable"),
            ({"candidate_digest": "deadbeef"}, "eval_receipt_candidate_digest_mismatch"),
            ({"manifest_digest": "deadbeef"}, "evaluator_manifest_digest_mismatch"),
        ],
    )
    def test_finding2_invalid_eval_receipt_variants_rejected(
        self,
        tmp_path: Path,
        receipt_kwargs: dict[str, object],
        expected_reason: str,
    ) -> None:
        prop = _make_proposal(proposal_id="prop-bad-receipt")
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, _ = _pin_dummy_manifest(tmp_path)
        bad_receipt = _make_valid_eval_receipt(prop, manifest, **receipt_kwargs)  # type: ignore[arg-type]

        receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=bad_receipt,
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert receipt.verdict == "reject"
        assert expected_reason in receipt.reasons

    def test_finding2_promote_winner_rejects_unverified_shadow_receipt(
        self, tmp_path: Path
    ) -> None:
        prop = _make_proposal(proposal_id="prop-fake-promo")
        fake_receipt = ee.ShadowTrialReceipt(
            trial_id="trial-fake",
            proposal_id=prop.proposal_id,
            proposal_digest=prop.proposal_digest,
            contract_digest="c",
            evaluator_manifest_digest="",
            split_digest="s",
            verdict="promote",
            reasons=(),
            pareto_dominates=True,
            baseline_metrics={},
            candidate_metrics={},
            e_process={"promote_ready": True},
            mcnemar_p_value=0.001,
            bootstrap_ci={},
            safety_regressions=0,
            honesty_regressions=0,
            promotion_receipt={"outcome": "promote"},
            timestamp_utc="2026-01-02T00:00:00Z",
            trial_digest="t",
        )
        with pytest.raises(ValueError, match="missing_verified_evaluation_receipt"):
            ee.promote_winner(
                tmp_path,
                prop,
                fake_receipt,
                dry_run=False,
                current_wave=prop.created_wave,
                now_utc="2026-01-02T00:01:00Z",
            )

    def test_finding2_cli_shadow_run_live_requires_manifest_and_receipt(
        self, tmp_path: Path
    ) -> None:
        prop = _make_proposal(proposal_id="prop-cli-live")
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, _ = _pin_dummy_manifest(tmp_path)
        valid_receipt = _make_valid_eval_receipt(prop, manifest)

        prop_file = tmp_path / "proposal.json"
        prop_file.write_text(json.dumps(prop.to_dict()), encoding="utf-8")
        splits_file = tmp_path / "splits.json"
        splits_file.write_text(json.dumps(split.to_dict()), encoding="utf-8")
        outcomes_file = tmp_path / "outcomes.json"
        outcomes_file.write_text(json.dumps([o.to_dict() for o in outcomes]), encoding="utf-8")
        manifest_file = tmp_path / "evaluator_manifest.json"
        manifest.write_json(manifest_file)
        receipt_file = tmp_path / "eval_receipt.json"
        receipt_file.write_text(json.dumps(valid_receipt.to_dict()), encoding="utf-8")

        # Without --receipt / --manifest-file: must reject and record_negative
        unverified_state = tmp_path / "cli_unverified_state"
        unv_proc = _run_cli(
            "evolve", "shadow-run",
            "--proposal-file", str(prop_file),
            "--outcomes-file", str(outcomes_file),
            "--splits-file", str(splits_file),
            "--current-wave", str(prop.created_wave),
            "--state-dir", str(unverified_state),
            "--json",
        )
        assert unv_proc.returncode == 0, unv_proc.stderr
        unv_data = json.loads(unv_proc.stdout)
        assert unv_data["verdict"] == "reject"
        assert unv_data["action_taken"] == "record_negative"
        assert not (unverified_state / "active_rules.json").exists()

        # With valid --manifest-file, --receipt, and --current-wave, but missing --holdout-receipt:
        # passes shadow trial validation and fails closed at the holdout promotion gate
        verified_state = tmp_path / "cli_verified_state"
        ver_proc = _run_cli(
            "evolve", "shadow-run",
            "--proposal-file", str(prop_file),
            "--outcomes-file", str(outcomes_file),
            "--splits-file", str(splits_file),
            "--manifest-file", str(manifest_file),
            "--receipt", str(receipt_file),
            "--current-wave", str(prop.created_wave),
            "--state-dir", str(verified_state),
            "--json",
        )
        assert ver_proc.returncode != 0
        ver_data = json.loads(ver_proc.stdout)
        assert ver_data["ok"] is False
        assert "Live promotion requires --holdout-receipt." in ver_data["message"]
        assert not (verified_state / "active_rules.json").exists()

    def test_finding3_incomplete_heldout_coverage_rejected(self, tmp_path: Path) -> None:
        prop = _make_proposal(proposal_id="prop-partial")
        split = _make_split(n_train=2, n_heldout=20)
        subset_ids = list(split.heldout_task_ids)[:16]
        outcomes = _make_winning_outcomes(subset_ids)
        manifest, _ = _pin_dummy_manifest(tmp_path)
        valid_receipt = _make_valid_eval_receipt(prop, manifest)

        receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=valid_receipt,
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert receipt.verdict == "reject"
        assert "incomplete_heldout_coverage" in receipt.reasons

    def test_finding4_metadata_mutated_retry_blocked_by_behavioral_digest(
        self, tmp_path: Path
    ) -> None:
        ledger = ee.NegativeResultLedger(tmp_path)
        prop1 = _make_proposal(
            proposal_id="prop-beh-1",
            reason="original reason",
            created_utc="2026-01-01T00:00:00Z",
            target_surface="routing",
            diff_or_patch={"mode": "fast", "threshold": 0.5},
            tokens_delta=10,
        )
        ledger.record_negative(
            prop1.proposal_id,
            prop1.proposal_digest,
            ["e_process_not_significant"],
            behavioral_digest=ee.compute_behavioral_digest(prop1),
        )

        prop2 = _make_proposal(
            proposal_id="prop-beh-2",
            reason="reworded metadata reason",
            created_utc="2026-02-01T00:00:00Z",
            target_surface="routing",
            diff_or_patch={"mode": "fast", "threshold": 0.5},
            tokens_delta=10,
        )
        assert prop2.proposal_digest != prop1.proposal_digest

        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, _ = _pin_dummy_manifest(tmp_path)
        valid_receipt = _make_valid_eval_receipt(prop2, manifest)

        receipt = ee.run_paired_shadow_trial(
            prop2,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=valid_receipt,
            negative_ledger=ledger,
            current_wave=prop2.created_wave,
            now_utc="2026-02-02T00:00:00Z",
        )
        assert receipt.verdict == "reject"
        assert "prior_failed_candidate_blocked" in receipt.reasons

    def test_finding5_wave_expiry_enforced_at_trial_commit_and_cli(
        self, tmp_path: Path
    ) -> None:
        prop = _make_proposal(
            proposal_id="prop-wave-only",
            expiry_utc=None,
            max_waves=3,
            created_wave=2,
        )
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, _ = _pin_dummy_manifest(tmp_path)
        valid_receipt = _make_valid_eval_receipt(prop, manifest)

        missing_wave_trial = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=valid_receipt,
            current_wave=None,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert missing_wave_trial.verdict == "reject"
        assert "missing_current_wave_for_wave_expiry" in missing_wave_trial.reasons

        expired_trial = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=valid_receipt,
            current_wave=5,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert expired_trial.verdict == "reject"
        assert "proposal_expired" in expired_trial.reasons

        valid_trial = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=valid_receipt,
            current_wave=2,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert valid_trial.verdict == "promote"

        with pytest.raises(ValueError, match="missing_current_wave_for_wave_expiry"):
            ee.promote_winner(
                tmp_path,
                prop,
                valid_trial,
                current_wave=None,
                now_utc="2026-01-02T00:01:00Z",
            )

        with pytest.raises(ValueError, match="cannot_promote_expired_proposal"):
            ee.promote_winner(
                tmp_path,
                prop,
                valid_trial,
                current_wave=5,
                now_utc="2026-01-02T00:01:00Z",
            )

        # CLI shadow-run with --current-wave 5 must reject wave-expired proposal
        prop_file = tmp_path / "proposal.json"
        prop_file.write_text(json.dumps(prop.to_dict()), encoding="utf-8")
        splits_file = tmp_path / "splits.json"
        splits_file.write_text(json.dumps(split.to_dict()), encoding="utf-8")
        outcomes_file = tmp_path / "outcomes.json"
        outcomes_file.write_text(json.dumps([o.to_dict() for o in outcomes]), encoding="utf-8")
        manifest_file = tmp_path / "evaluator_manifest.json"
        manifest.write_json(manifest_file)
        receipt_file = tmp_path / "eval_receipt.json"
        receipt_file.write_text(json.dumps(valid_receipt.to_dict()), encoding="utf-8")

        cli_proc = _run_cli(
            "evolve", "shadow-run",
            "--proposal-file", str(prop_file),
            "--outcomes-file", str(outcomes_file),
            "--splits-file", str(splits_file),
            "--manifest-file", str(manifest_file),
            "--receipt", str(receipt_file),
            "--current-wave", "5",
            "--dry-run", "--json",
        )
        assert cli_proc.returncode == 0, cli_proc.stderr
        cli_data = json.loads(cli_proc.stdout)
        assert cli_data["verdict"] == "reject"
        assert "proposal_expired" in cli_data["result"]["reasons"]

    def test_finding6_historical_rollback_refuses_to_destroy_newer_promotion(
        self, tmp_path: Path
    ) -> None:
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, _ = _pin_dummy_manifest(tmp_path)

        prop_a = _make_proposal(proposal_id="prop-hist", reason="version A", diff_or_patch={"v": 1})
        trial_a = ee.run_paired_shadow_trial(
            prop_a,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=_make_valid_eval_receipt(prop_a, manifest),
            current_wave=prop_a.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        art_a = ee.promote_winner(
            tmp_path,
            prop_a,
            trial_a,
            holdout_receipt=_make_bound_holdout_receipt(prop_a, trial_a),
            current_wave=prop_a.created_wave,
            now_utc="2026-01-02T00:01:00Z",
        )

        prop_b = _make_proposal(proposal_id="prop-hist", reason="version B", diff_or_patch={"v": 2})
        trial_b = ee.run_paired_shadow_trial(
            prop_b,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=_make_valid_eval_receipt(prop_b, manifest),
            current_wave=prop_b.created_wave,
            now_utc="2026-01-02T00:02:00Z",
        )
        art_b = ee.promote_winner(
            tmp_path,
            prop_b,
            trial_b,
            holdout_receipt=_make_bound_holdout_receipt(prop_b, trial_b),
            current_wave=prop_b.created_wave,
            now_utc="2026-01-02T00:03:00Z",
        )

        with pytest.raises(ValueError, match="rollback_target_not_active"):
            ee.rollback_promotion(tmp_path, art_a.promotion_id, now_utc="2026-01-02T00:04:00Z")

        active_after = json.loads((tmp_path / "active_rules.json").read_text(encoding="utf-8"))
        assert active_after["rules"]["prop-hist"]["promotion_id"] == art_b.promotion_id
        assert active_after["rules"]["prop-hist"]["reason"] == "version B"

    def test_finding7_stale_prune_snapshot_refuses_to_quarantine_live_protected_or_newer(
        self, tmp_path: Path
    ) -> None:
        live_state = {
            "rules": {
                "r-1": {
                    "rule_id": "r-1",
                    "expiry_utc": "2020-01-01T00:00:00Z",
                    "status": "active_incumbent",
                },
                "r-2": {
                    "rule_id": "r-2",
                    "expiry_utc": "2020-01-01T00:00:00Z",
                    "protected": True,
                },
                "r-3": {
                    "rule_id": "r-3",
                    "expiry_utc": "2020-01-01T00:00:00Z",
                    "promotion_id": "promo-new",
                    "proposal_digest": "digest-new",
                },
            },
            "quarantined": {},
        }
        (tmp_path / "active_rules.json").write_text(json.dumps(live_state), encoding="utf-8")

        stale_snapshot = {
            "r-1": {
                "rule_id": "r-1",
                "expiry_utc": "2020-01-01T00:00:00Z",
                "status": "active",
                "protected": False,
            },
            "r-2": {
                "rule_id": "r-2",
                "expiry_utc": "2020-01-01T00:00:00Z",
                "status": "active",
                "protected": False,
            },
            "r-3": {
                "rule_id": "r-3",
                "expiry_utc": "2020-01-01T00:00:00Z",
                "promotion_id": "promo-old",
                "proposal_digest": "digest-old",
            },
        }
        result = ee.run_auto_prune(
            stale_snapshot,
            now_utc="2026-06-01T00:00:00Z",
            dry_run=False,
            state_dir=tmp_path,
        )
        assert result["receipt_count"] == 0
        assert result["pruned"] == []

        after = json.loads((tmp_path / "active_rules.json").read_text(encoding="utf-8"))
        assert set(after["rules"].keys()) == {"r-1", "r-2", "r-3"}
        assert after["quarantined"] == {}

    def test_finding8_write_ahead_rollback_log_before_atomic_state_replace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        prop = _make_proposal(proposal_id="prop-wal")
        split = _make_split(n_train=2, n_heldout=16)
        outcomes = _make_winning_outcomes(list(split.heldout_task_ids))
        manifest, _ = _pin_dummy_manifest(tmp_path)
        valid_receipt = _make_valid_eval_receipt(prop, manifest)
        trial = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            eval_receipt=valid_receipt,
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert trial.verdict == "promote"

        from fractalpus.rsi import lineage as rsi_lineage

        orig_append = rsi_lineage._append_jsonl
        orig_write = rsi_lineage._write_active_rules_state

        # 1. Verify strict ordering: promotions.jsonl append before _write_active_rules_state
        call_order: list[str] = []

        def tracked_append(path: Path, record: dict) -> None:
            call_order.append(f"append:{path.name}")
            orig_append(path, record)

        def tracked_write(state_dir: Path, state: dict) -> None:
            call_order.append("write_active_rules_state")
            orig_write(state_dir, state)

        monkeypatch.setattr(rsi_lineage, "_append_jsonl", tracked_append)
        monkeypatch.setattr(rsi_lineage, "_write_active_rules_state", tracked_write)

        holdout_receipt = _make_bound_holdout_receipt(prop, trial)
        order_dir = tmp_path / "wal_order"
        ee.promote_winner(
            order_dir,
            prop,
            trial,
            holdout_receipt=holdout_receipt,
            current_wave=prop.created_wave,
            now_utc="2026-01-02T00:01:00Z",
        )
        assert call_order == ["append:promotions.jsonl", "write_active_rules_state"]

        # 2. Failure in _append_jsonl must NOT create/modify active_rules.json
        def fail_append(path: Path, record: dict) -> None:
            raise RuntimeError("injected_append_failure")

        monkeypatch.setattr(rsi_lineage, "_append_jsonl", fail_append)
        monkeypatch.setattr(rsi_lineage, "_write_active_rules_state", orig_write)

        fail_log_dir = tmp_path / "wal_fail_log"
        with pytest.raises(RuntimeError, match="injected_append_failure"):
            ee.promote_winner(
                fail_log_dir,
                prop,
                trial,
                holdout_receipt=holdout_receipt,
                current_wave=prop.created_wave,
                now_utc="2026-01-02T00:02:00Z",
            )
        assert not (fail_log_dir / "active_rules.json").exists()

        # 3. Failure in _write_active_rules_state must leave promote record in promotions.jsonl
        def fail_write(state_dir: Path, state: dict) -> None:
            raise RuntimeError("injected_write_failure")

        monkeypatch.setattr(rsi_lineage, "_append_jsonl", orig_append)
        monkeypatch.setattr(rsi_lineage, "_write_active_rules_state", fail_write)

        fail_state_dir = tmp_path / "wal_fail_state"
        with pytest.raises(RuntimeError, match="injected_write_failure"):
            ee.promote_winner(
                fail_state_dir,
                prop,
                trial,
                holdout_receipt=holdout_receipt,
                current_wave=prop.created_wave,
                now_utc="2026-01-02T00:03:00Z",
            )
        promo_log = fail_state_dir / "promotions.jsonl"
        assert promo_log.exists()
        records = [json.loads(line) for line in promo_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(records) == 1
        assert records[0]["event_type"] == "promote"
        assert records[0]["proposal_id"] == prop.proposal_id
