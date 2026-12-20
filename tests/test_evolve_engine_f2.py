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

        receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
            evaluator_manifest=manifest,
            now_utc="2026-01-02T00:00:00Z",
        )
        assert receipt.verdict == "promote"
        assert receipt.pareto_dominates is True
        assert receipt.e_process["promote_ready"] is True
        assert receipt.evaluator_manifest_digest == manifest.manifest_digest
        assert receipt.promotion_receipt["outcome"] == "promote"
        assert receipt.safety_regressions == 0
        assert receipt.honesty_regressions == 0

    def test_tie_on_pass_with_speed_and_cost_improvement_promotes(self) -> None:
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

        receipt = ee.run_paired_shadow_trial(
            prop,
            outcomes,
            split,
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
        trial = ee.run_paired_shadow_trial(
            prop, _make_winning_outcomes(list(split.heldout_task_ids)), split, now_utc="2026-01-02T00:00:00Z"
        )
        assert trial.verdict == "promote"

        artifact = ee.promote_winner(tmp_path, prop, trial, now_utc="2026-01-02T00:01:00Z")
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

        prop_v1 = _make_proposal(proposal_id="prop-ow", reason="v1 rule", diff_or_patch={"v": 1})
        trial_v1 = ee.run_paired_shadow_trial(prop_v1, outcomes, split, now_utc="2026-01-02T00:00:00Z")
        ee.promote_winner(tmp_path, prop_v1, trial_v1, now_utc="2026-01-02T00:01:00Z")

        prop_v2 = _make_proposal(proposal_id="prop-ow", reason="v2 rule", diff_or_patch={"v": 2})
        trial_v2 = ee.run_paired_shadow_trial(prop_v2, outcomes, split, now_utc="2026-01-02T00:02:00Z")
        art_v2 = ee.promote_winner(tmp_path, prop_v2, trial_v2, now_utc="2026-01-02T00:03:00Z")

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
