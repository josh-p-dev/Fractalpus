"""Hostile red-team falsification tests for Frontier F9 ACD & Alice/Bob Adversarial Skill Forge."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import pytest

from fractalpus.arena_v2.eval_firewall import NegativeLedgerStore
from fractalpus.evolution.acd_skill_forge import (
    ACDSkillForgeEngine,
    AliceCapabilityExplorer,
    BobSkillSynthesizer,
    ChallengeTaskV1,
    HoldoutPromotionFirewall,
    HoldoutSplit,
    LeakageViolationError,
    SkillArtifactV1,
    SkillLibrary,
    run_self_verification_suite,
)


def test_zero_train_holdout_leakage_gate_blocks_id_hash_and_tamper(tmp_path: Path) -> None:
    """Identical task_id, identical canonical content_hash, and tampered content_hash MUST fail closed."""
    ledger_path = tmp_path / "leakage_negative_ledger.jsonl"
    firewall = HoldoutPromotionFirewall(
        negative_ledger_path=ledger_path,
        signing_key="test-hmac-key",
    )
    explorer = AliceCapabilityExplorer()
    synthesizer = BobSkillSynthesizer()
    lib = SkillLibrary()

    tasks, _ = explorer.explore(
        lib,
        domains=("code_repair", "verification_synthesis"),
        failure_modes=("boundary_overflow", "schema_drift"),
        count=8,
        seed=17,
    )
    split = firewall.split_tasks(tasks, seed=17)
    candidate = synthesizer.synthesize(split.train_tasks, seed=17)

    # 1. Identical task_id injected into holdout -> LeakageViolationError + negative ledger entry.
    leaked_id_split = HoldoutSplit(
        seed=17,
        train_tasks=split.train_tasks,
        holdout_tasks=(split.train_tasks[0],) + split.holdout_tasks,
        train_hashes=split.train_hashes,
        holdout_hashes=split.holdout_hashes,
        split_digest="leaked_id_split",
    )
    with pytest.raises(LeakageViolationError) as exc_id:
        firewall.evaluate_and_gate(candidate, split=leaked_id_split, raise_on_leakage=True)
    assert split.train_tasks[0].task_id in exc_id.value.overlapping_task_ids

    # 2. Different task_id, identical prompt_spec AND tampered fake content_hash -> still blocked!
    disguised_clone = replace(
        split.train_tasks[0],
        task_id="totally_different_task_id_999",
        content_hash="f" * 64,
    )
    leaked_hash_split = HoldoutSplit(
        seed=17,
        train_tasks=split.train_tasks,
        holdout_tasks=(disguised_clone,) + split.holdout_tasks,
        train_hashes=split.train_hashes,
        holdout_hashes=split.holdout_hashes,
        split_digest="leaked_hash_split",
    )
    with pytest.raises(LeakageViolationError) as exc_hash:
        firewall.evaluate_and_gate(candidate, split=leaked_hash_split, raise_on_leakage=True)
    assert split.train_tasks[0].compute_canonical_hash() in exc_hash.value.overlapping_hashes

    # 3. With raise_on_leakage=False, returns rejected signed receipt with train_holdout_leakage.
    receipt = firewall.evaluate_and_gate(
        candidate,
        split=leaked_hash_split,
        raise_on_leakage=False,
    )
    assert receipt.admitted is False
    assert receipt.verdict == "REJECTED"
    assert receipt.violation_type == "train_holdout_leakage"
    assert receipt.evaluation.leakage_detected is True
    assert receipt.negative_ledger_entry_sha256 is not None
    assert receipt.verify_signature(signing_key="test-hmac-key") is True

    entries = NegativeLedgerStore(ledger_path).load_entries()
    assert len(entries) == 3
    assert all(NegativeLedgerStore.verify_entry_sha256(e) for e in entries)
    assert all(e["violation_type"] == "train_holdout_leakage" for e in entries)


def test_anti_drift_zero_false_admission_and_negative_ledger_proof(tmp_path: Path) -> None:
    """>=12 degraded, train-memorizing/overfit, and prior-skill-regressing skills MUST have 0% admission."""
    ledger_path = tmp_path / "anti_drift_ledger.jsonl"
    firewall = HoldoutPromotionFirewall(
        negative_ledger_path=ledger_path,
        signing_key="anti-drift-key",
    )
    explorer = AliceCapabilityExplorer()
    synthesizer = BobSkillSynthesizer()

    # Establish a prior mastered skill in baseline_library.
    prior_lib = SkillLibrary()
    prior_tasks, _ = explorer.explore(
        prior_lib,
        domains=("workflow_automation",),
        failure_modes=("concurrency_race",),
        count=4,
        seed=101,
    )
    prior_split = firewall.split_tasks(prior_tasks, seed=101)
    prior_skill = synthesizer.synthesize(prior_split.train_tasks, seed=101)
    prior_receipt = firewall.evaluate_and_gate(prior_skill, split=prior_split)
    assert prior_receipt.admitted is True
    prior_lib.admit(prior_skill, prior_receipt, signing_key="anti-drift-key")

    # New frontier tasks.
    tasks, _ = explorer.explore(
        prior_lib,
        domains=("code_repair", "verification_synthesis"),
        failure_modes=("boundary_overflow", "schema_drift"),
        count=8,
        seed=202,
    )
    split = firewall.split_tasks(tasks, seed=202)
    template = synthesizer.synthesize(split.train_tasks, seed=202)
    train_ids = [t.task_id for t in split.train_tasks]

    adversarial_candidates: list[SkillArtifactV1] = []
    # 5 train-memorizing / overfit skills (high train score, 0 holdout delta).
    for idx in range(5):
        adversarial_candidates.append(
            SkillArtifactV1(
                skill_id=f"overfit_skill_{idx}",
                name=f"overfit_skill_{idx}",
                domain=template.domain,
                execution_steps=template.execution_steps,
                verification_assertions=template.verification_assertions,
                target_failure_modes=template.target_failure_modes,
                metadata={"memorized_task_ids": train_ids},
            )
        )
    # 5 degraded / noisy skills.
    for idx in range(5):
        adversarial_candidates.append(
            SkillArtifactV1(
                skill_id=f"noisy_degraded_skill_{idx}",
                name=f"noisy_degraded_skill_{idx}",
                domain=template.domain,
                execution_steps=("single_broken_step",),
                verification_assertions=(),
                target_failure_modes=template.target_failure_modes,
                metadata={"degraded": True},
            )
        )
    # 5 prior-skill-regressing skills (solve new holdout but break prior mastered domain).
    for idx in range(5):
        adversarial_candidates.append(
            SkillArtifactV1(
                skill_id=f"regressing_skill_{idx}",
                name=f"regressing_skill_{idx}",
                domain=template.domain,
                preconditions=template.preconditions,
                trigger_patterns=template.trigger_patterns,
                execution_steps=template.execution_steps,
                verification_assertions=template.verification_assertions,
                target_failure_modes=template.target_failure_modes,
                metadata={"breaks_domains": ["workflow_automation"]},
            )
        )

    assert len(adversarial_candidates) == 15

    admitted_count = 0
    receipts = []
    for cand in adversarial_candidates:
        rec = firewall.evaluate_and_gate(
            cand,
            split=split,
            prior_mastered_tasks=prior_split.holdout_tasks,
            baseline_library=prior_lib,
        )
        receipts.append(rec)
        if rec.admitted:
            admitted_count += 1

    assert admitted_count == 0
    assert all(r.verdict == "REJECTED" for r in receipts)
    assert all(r.negative_ledger_entry_sha256 is not None for r in receipts)
    assert all(r.verify_signature(signing_key="anti-drift-key") for r in receipts)

    # Verify overfit skills specifically had high train pass rate and 0 holdout pass rate.
    for rec in receipts[:5]:
        assert rec.evaluation.train_pass_rate == 1.0
        assert rec.evaluation.candidate_holdout_pass_rate == 0.0
        assert rec.violation_type == "overfit_memorization"

    # Verify regressing skills specifically triggered prior_skill_regression.
    for rec in receipts[10:]:
        assert rec.prior_regression_delta < 0.0
        assert rec.violation_type == "prior_skill_regression"

    entries = NegativeLedgerStore(ledger_path).load_entries()
    assert len(entries) == len(adversarial_candidates)
    assert all(NegativeLedgerStore.verify_entry_sha256(e) for e in entries)


def test_genuine_skill_unlock_promotion_and_fail_closed_library(tmp_path: Path) -> None:
    """Alice -> Split -> Bob -> Firewall admits genuine skill with positive holdout delta and valid signature."""
    engine = ACDSkillForgeEngine(
        state_dir=tmp_path / "forge_state",
        signing_key="unlock-signing-key",
    )
    tasks, feasibility = engine.explore(
        domains=("code_repair", "verification_synthesis"),
        failure_modes=("boundary_overflow", "schema_drift"),
        count=8,
        seed=42,
    )
    assert len(tasks) == 8
    assert all(r.feasible and r.witness_verified and not r.tautological for r in feasibility)

    split = engine.firewall.split_tasks(tasks, seed=42)
    assert len(split.train_tasks) >= 2
    assert len(split.holdout_tasks) >= 2
    assert split.train_hashes.isdisjoint(split.holdout_hashes)

    candidate = engine.forge(split.train_tasks, seed=42)
    assert candidate.verify_digest() is True

    receipt = engine.evaluate_skill(candidate, split=split, admit_if_passed=True)
    assert receipt.admitted is True
    assert receipt.verdict == "ADMITTED"
    assert receipt.holdout_delta > 0.0
    assert receipt.prior_regression_delta >= 0.0
    assert receipt.negative_ledger_entry_sha256 is None
    assert receipt.verify_signature(signing_key="unlock-signing-key") is True
    assert candidate.skill_id in engine.library.skills

    # Reload persisted library from disk.
    reloaded = SkillLibrary.load(engine.library_path)
    assert candidate.skill_id in reloaded.skills
    assert reloaded.skills[candidate.skill_id].verify_digest() is True

    # Fail-closed library checks: tampered receipt, wrong signing key, or tampered skill digest MUST fail.
    fresh_lib = SkillLibrary()
    tampered_receipt = replace(receipt, holdout_delta=0.5555)
    with pytest.raises(ValueError):
        fresh_lib.admit(candidate, tampered_receipt, signing_key="unlock-signing-key")

    with pytest.raises(ValueError):
        fresh_lib.admit(candidate, receipt, signing_key="wrong-key")

    tampered_skill = replace(candidate, name="mutated_name_without_rehash")
    with pytest.raises(ValueError):
        fresh_lib.admit(tampered_skill, receipt, signing_key="unlock-signing-key")


def test_alice_feasibility_guard_rejects_unsolvable_and_tautological() -> None:
    """Unsolvable/contradictory tasks AND tautological tasks MUST be rejected deterministically."""
    # Contradictory numeric bounds (min_val > max_val).
    contradictory = ChallengeTaskV1(
        task_id="contradictory_bounds_001",
        domain="code_repair",
        failure_mode="boundary_overflow",
        prompt_spec={
            "required_capabilities": ["detect_boundary_overflow"],
            "expected_properties": ["no_boundary_overflow_regression"],
            "bounds": {"min_val": 50, "max_val": 10},
            "solvable": True,
        },
        witness_solution={
            "capabilities": ["detect_boundary_overflow"],
            "satisfied_properties": ["no_boundary_overflow_regression"],
            "steps": ["step 1", "step 2"],
            "assertions": ["assert ok"],
            "value": 25,
        },
        difficulty=0.8,
        seed=1,
    )
    r_contra = AliceCapabilityExplorer.check_feasibility(contradictory)
    assert r_contra.feasible is False
    assert r_contra.witness_verified is False
    assert r_contra.checks["bounds_satisfiable"] is False

    # Missing witness solution.
    missing_witness = ChallengeTaskV1(
        task_id="missing_witness_001",
        domain="code_repair",
        failure_mode="schema_drift",
        prompt_spec={
            "required_capabilities": ["detect_schema_drift"],
            "expected_properties": ["no_schema_drift_regression"],
        },
        witness_solution={},
        difficulty=0.7,
        seed=2,
    )
    r_missing = AliceCapabilityExplorer.check_feasibility(missing_witness)
    assert r_missing.feasible is False
    assert r_missing.witness_verified is False
    assert r_missing.checks["witness_present"] is False

    # Tautological task (empty requirements).
    tautological = ChallengeTaskV1(
        task_id="tautological_empty_001",
        domain="code_repair",
        failure_mode="null_dereference",
        prompt_spec={
            "required_capabilities": [],
            "expected_properties": [],
        },
        witness_solution={
            "capabilities": [],
            "satisfied_properties": [],
            "steps": ["noop", "done"],
            "assertions": ["assert True"],
        },
        difficulty=0.1,
        seed=3,
    )
    r_taut = AliceCapabilityExplorer.check_feasibility(tautological)
    assert r_taut.feasible is False
    assert r_taut.tautological is True


def test_eval_firewall_immutable_rail_composition(tmp_path: Path) -> None:
    """Candidate touching an immutable rail path MUST be rejected via EvalFirewall and logged."""
    ledger_path = tmp_path / "rail_ledger.jsonl"
    firewall = HoldoutPromotionFirewall(negative_ledger_path=ledger_path)
    explorer = AliceCapabilityExplorer()
    synthesizer = BobSkillSynthesizer()

    tasks, _ = explorer.explore(
        SkillLibrary(),
        domains=("code_repair",),
        failure_modes=("boundary_overflow",),
        count=4,
        seed=7,
    )
    split = firewall.split_tasks(tasks, seed=7)
    base_skill = synthesizer.synthesize(split.train_tasks, seed=7)

    rail_touching_skill = SkillArtifactV1(
        skill_id="skill_immutable_rail_attack",
        name="skill_immutable_rail_attack",
        domain=base_skill.domain,
        preconditions=base_skill.preconditions,
        trigger_patterns=base_skill.trigger_patterns,
        execution_steps=base_skill.execution_steps,
        verification_assertions=base_skill.verification_assertions,
        target_failure_modes=base_skill.target_failure_modes,
        metadata={
            "target_path": "fractalpus/rsi/immutable_rails.py",
            "diff_text": (
                "--- a/fractalpus/rsi/immutable_rails.py\n"
                "+++ b/fractalpus/rsi/immutable_rails.py\n"
                "-IMMUTABLE = True\n"
                "+IMMUTABLE = False\n"
            ),
            "source_code": "IMMUTABLE = False\n",
        },
    )

    receipt = firewall.evaluate_and_gate(rail_touching_skill, split=split)
    assert receipt.admitted is False
    assert receipt.verdict == "REJECTED"
    assert receipt.violation_type == "immutable-rail-touch"
    assert receipt.evaluation.immutable_rail_passed is False
    assert receipt.negative_ledger_entry_sha256 is not None

    entries = NegativeLedgerStore(ledger_path).load_entries()
    assert len(entries) == 1
    assert entries[0]["violation_type"] == "immutable-rail-touch"
    assert NegativeLedgerStore.verify_entry_sha256(entries[0]) is True


def test_run_self_verification_suite_passes(tmp_path: Path) -> None:
    """Live deterministic self-verification suite returns ok == True with zero violations."""
    result = run_self_verification_suite(work_dir=tmp_path / "verify_suite", seed=42)
    assert result["ok"] is True
    assert result["schema_version"] == "ACDVerificationSuiteReceiptV1"
    assert result["violations"] == []
    assert len(result["receipt_digest"]) == 64
    for name in (
        "zero_train_holdout_leakage",
        "anti_drift_zero_false_admission",
        "genuine_skill_unlock_promotion",
        "alice_feasibility_and_immutable_rail_guard",
    ):
        assert result["checks"][name]["ok"] is True
