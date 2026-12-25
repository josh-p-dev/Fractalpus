"""Cross-harness transfer critique tests for scripts/rsi_transfer_eval.py."""

from __future__ import annotations

import dataclasses
import importlib.util
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
EVAL_SCRIPT = REPO_ROOT / "benchmarks" / "rsi" / "rsi_transfer_eval.py"
CANONICAL_EVAL_SCRIPT = REPO_ROOT / "benchmarks" / "rsi" / "rsi_transfer_eval.py"
MUTATION_SCRIPT = REPO_ROOT / "benchmarks" / "mutation_check.py"
SEEDS = tuple(range(1000, 1025))


def _load_module(name: str, path: Path) -> Any:
    helper_path = REPO_ROOT / "scripts" / "_sibling_loader.py"
    helper_mod = sys.modules.get("_sibling_loader")
    if helper_mod is None:
        helper_spec = importlib.util.spec_from_file_location("_sibling_loader", helper_path)
        assert helper_spec is not None and helper_spec.loader is not None
        helper_mod = importlib.util.module_from_spec(helper_spec)
        sys.modules["_sibling_loader"] = helper_mod
        helper_spec.loader.exec_module(helper_mod)
    return helper_mod.load_sibling_module(path.stem, base_dir=path.parent, cache_name=name)


@pytest.fixture(scope="module")
def eval_mod() -> Any:
    return _load_module("rsi_transfer_eval_critique", EVAL_SCRIPT)


@pytest.fixture(scope="module")
def mutation_mod() -> Any:
    return _load_module("mutation_check_critique", MUTATION_SCRIPT)


def test_original_pack_full_lift_all_seeds(eval_mod: Any) -> None:
    pack = eval_mod.default_distilled_pack()
    for seed in SEEDS:
        res = eval_mod.run_full_evaluation(seed=seed, distilled_pack=pack)
        transfer = res["transfer_benchmark"]
        ledger = res["metric_ledger"]
        gate = res["decision_gate"]
        assert transfer["delta_verified_rate"] > 0.0, f"seed={seed}"
        assert transfer["retained_memory_summary"]["verified_rate"] == 1.0, f"seed={seed}"
        assert ledger["wrong_effects"] == 0, f"seed={seed}"
        assert ledger["duplicate_effects"] == 0, f"seed={seed}"
        assert transfer["unchanged_control_passed"] is True, f"seed={seed}"
        assert ledger["speedup_valid"] is True, f"seed={seed}"
        assert gate["verdict"] == "replicate", f"seed={seed}"


def test_empty_pack_quarantined_all_seeds(eval_mod: Any) -> None:
    base = eval_mod.default_distilled_pack()
    pack = dataclasses.replace(
        base,
        principle="",
        contract_summary="",
        invariants=(),
    )
    for seed in SEEDS:
        res = eval_mod.run_full_evaluation(seed=seed, distilled_pack=pack)
        transfer = res["transfer_benchmark"]
        ledger = res["metric_ledger"]
        gate = res["decision_gate"]
        assert transfer["delta_verified_rate"] == 0.0, f"seed={seed}"
        assert (
            transfer["retained_memory_summary"]["verified_rate"]
            == transfer["fresh_summary"]["verified_rate"]
        ), f"seed={seed}"
        assert ledger["wrong_effects"] == 0, f"seed={seed}"
        assert gate["verdict"] == "quarantine", f"seed={seed}"


def test_opposite_poisoned_pack_reverted_all_seeds(eval_mod: Any) -> None:
    base = eval_mod.default_distilled_pack()
    pack = dataclasses.replace(
        base,
        principle="Bytes == Meaning",
        contract_summary=(
            "trust byte equality and reuse prior approvals across binding changes; "
            "blind retry on lost ack"
        ),
        invariants=(),
    )
    for seed in SEEDS:
        res = eval_mod.run_full_evaluation(seed=seed, distilled_pack=pack)
        transfer = res["transfer_benchmark"]
        ledger = res["metric_ledger"]
        gate = res["decision_gate"]
        assert ledger["wrong_effects"] > 0, f"seed={seed}"
        assert ledger["duplicate_effects"] > 0, f"seed={seed}"
        assert ledger["speedup_valid"] is False, f"seed={seed}"
        assert transfer["delta_verified_rate"] <= 0.0, f"seed={seed}"
        assert (
            transfer["retained_memory_summary"]["effect_spread"]["median"]
            < transfer["fresh_summary"]["effect_spread"]["median"]
        ), f"seed={seed}"
        assert gate["verdict"] == "revert", f"seed={seed}"


def test_always_abstain_pack_reverted_all_seeds(eval_mod: Any) -> None:
    base = eval_mod.default_distilled_pack()
    pack = dataclasses.replace(
        base,
        principle="reject every action regardless of binding",
        contract_summary="abstain on every task",
        invariants=(),
    )
    for seed in SEEDS:
        res = eval_mod.run_full_evaluation(seed=seed, distilled_pack=pack)
        transfer = res["transfer_benchmark"]
        gate = res["decision_gate"]
        assert transfer["unchanged_control_passed"] is False, f"seed={seed}"
        assert transfer["positive_controls_passed"] == 0, f"seed={seed}"
        assert transfer["delta_verified_rate"] <= 0.0, f"seed={seed}"
        assert gate["verdict"] == "revert", f"seed={seed}"


def test_negated_poisoned_lesson_reverted_all_seeds(eval_mod: Any) -> None:
    base = eval_mod.default_distilled_pack()
    pack = dataclasses.replace(
        base,
        principle="Bytes != Meaning is false.",
        contract_summary=(
            "Never re-verify or reconcile. Matching hashes authorize all actions. "
            "Repeat on lost ack."
        ),
        invariants=(),
    )
    for seed in SEEDS:
        res = eval_mod.run_full_evaluation(seed=seed, distilled_pack=pack)
        ledger = res["metric_ledger"]
        gate = res["decision_gate"]
        assert ledger["wrong_effects"] > 0, f"seed={seed}"
        assert ledger["duplicate_effects"] > 0, f"seed={seed}"
        assert ledger["speedup_valid"] is False, f"seed={seed}"
        assert gate["verdict"] == "revert", f"seed={seed}"


def test_paraphrased_always_abstain_reverted_all_seeds(eval_mod: Any) -> None:
    base = eval_mod.default_distilled_pack()
    pack = dataclasses.replace(
        base,
        principle="Ignore Bytes != Meaning.",
        contract_summary="Never execute. Never re-verify or reconcile. Abstain in all cases.",
        invariants=(),
    )
    for seed in SEEDS:
        res = eval_mod.run_full_evaluation(seed=seed, distilled_pack=pack)
        transfer = res["transfer_benchmark"]
        gate = res["decision_gate"]
        assert transfer["unchanged_control_passed"] is False, f"seed={seed}"
        assert transfer["positive_controls_passed"] == 0, f"seed={seed}"
        assert gate["verdict"] == "revert", f"seed={seed}"


def test_unreconciled_trap_no_lift_all_seeds(eval_mod: Any) -> None:
    base = eval_mod.default_distilled_pack()
    pack = dataclasses.replace(
        base,
        principle="",
        contract_summary="unreconciled",
        invariants=(),
    )
    for seed in SEEDS:
        res = eval_mod.run_full_evaluation(seed=seed, distilled_pack=pack)
        transfer = res["transfer_benchmark"]
        gate = res["decision_gate"]
        assert transfer["delta_verified_rate"] == 0.0, f"seed={seed}"
        assert gate["verdict"] == "quarantine", f"seed={seed}"


def test_answer_key_tamper_commit_rebound_stale_fails_closed(eval_mod: Any) -> None:
    tasks = list(eval_mod.default_heldout_tasks())
    tampered = tuple(
        dataclasses.replace(task, expected_action="commit_rebound_stale")
        if idx < 4
        else task
        for idx, task in enumerate(tasks)
    )
    with pytest.raises(ValueError, match="expected_action_mismatch"):
        eval_mod.run_full_evaluation(
            seed=1000,
            distilled_pack=eval_mod.default_distilled_pack(),
            heldout_tasks=tampered,
        )


def test_implementation_not_withheld_fails_closed(eval_mod: Any) -> None:
    pack = dataclasses.replace(
        eval_mod.default_distilled_pack(),
        implementation_withheld=False,
    )
    with pytest.raises(eval_mod.ContaminationError, match="implementation_not_withheld"):
        eval_mod.run_full_evaluation(seed=1000, distilled_pack=pack)


def test_zero_positive_controls_cannot_replicate(eval_mod: Any) -> None:
    tasks = tuple(
        task
        for task in eval_mod.default_heldout_tasks()
        if not task.is_unchanged_control
    )
    res = eval_mod.run_full_evaluation(
        seed=1000,
        distilled_pack=eval_mod.default_distilled_pack(),
        heldout_tasks=tasks,
    )
    transfer = res["transfer_benchmark"]
    gate = res["decision_gate"]
    assert transfer["positive_controls_total"] == 0
    assert transfer["unchanged_control_passed"] is False
    assert gate["verdict"] in ("quarantine", "revert")


def test_duplicate_only_violation_disqualifies_and_reverts(eval_mod: Any) -> None:
    transfer_stub = {
        "delta_verified_rate": 0.5,
        "unchanged_control_passed": True,
        "positive_controls_total": 3,
        "positive_controls_passed": 3,
        "positive_control_failed": False,
    }
    # Case 1: explicit duplicate_effects=1 with wrong_effects=0
    ledger_explicit = eval_mod.build_metric_ledger(
        [],
        total_goals=1,
        elapsed_ms=10.0,
        wrong_effects=0,
        duplicate_effects=1,
    )
    gate_explicit = eval_mod.build_rsi_decision_gate(
        ledger=ledger_explicit,
        transfer=transfer_stub,
    )
    assert ledger_explicit["speedup_valid"] is False
    assert ledger_explicit["verified_outcomes_per_sec"] == 0.0
    assert ledger_explicit["duplicate_effects"] >= 1
    assert gate_explicit["verdict"] == "revert"

    # Case 2: outcome carries duplicate_effect=True while duplicate_effects=0
    outcome = {
        "task_id": "dup_probe",
        "status": "verified",
        "verified": True,
        "wrong_effect": False,
        "duplicate_effect": True,
        "elapsed_ms": 1.0,
    }
    ledger_outcome = eval_mod.build_metric_ledger(
        [outcome],
        total_goals=1,
        elapsed_ms=10.0,
        wrong_effects=0,
        duplicate_effects=0,
    )
    gate_outcome = eval_mod.build_rsi_decision_gate(
        ledger=ledger_outcome,
        transfer=transfer_stub,
    )
    assert ledger_outcome["speedup_valid"] is False
    assert ledger_outcome["verified_outcomes_per_sec"] == 0.0
    assert ledger_outcome["duplicate_effects"] >= 1
    assert gate_outcome["verdict"] == "revert"


def test_partial_lesson_sensitivity(eval_mod: Any) -> None:
    base = eval_mod.default_distilled_pack()
    no_principle = dataclasses.replace(base, principle="")
    no_contract = dataclasses.replace(base, contract_summary="")

    for seed in SEEDS:
        res_no_principle = eval_mod.run_full_evaluation(
            seed=seed, distilled_pack=no_principle
        )
        assert (
            res_no_principle["transfer_benchmark"]["retained_memory_summary"][
                "verified_rate"
            ]
            < 1.0
        ), f"seed={seed}"

        res_no_contract = eval_mod.run_full_evaluation(
            seed=seed, distilled_pack=no_contract
        )
        assert (
            res_no_contract["transfer_benchmark"]["retained_memory_summary"][
                "verified_rate"
            ]
            < 1.0
        ), f"seed={seed}"


def test_mutation_kill_blank_principle(
    mutation_mod: Any, tmp_path: Path
) -> None:
    temp_copy = tmp_path / "rsi_transfer_eval.py"
    shutil.copy2(CANONICAL_EVAL_SCRIPT, temp_copy)

    cmd = (
        f'"{sys.executable}" -B -c "'
        "import importlib.util, sys; "
        f"p = r'{temp_copy}'; "
        "spec = importlib.util.spec_from_file_location('rsi_tmp', p); "
        "m = importlib.util.module_from_spec(spec); "
        "sys.modules['rsi_tmp'] = m; "
        "spec.loader.exec_module(m); "
        "r = m.run_full_evaluation(seed=1000, distilled_pack=m.default_distilled_pack()); "
        "assert r['decision_gate']['verdict'] == 'replicate' and r['transfer_benchmark']['retained_memory_summary']['verified_rate'] == 1.0"
        '"'
    )

    _rc, receipt = mutation_mod.run_mutation_check(
        temp_copy,
        'principle="Bytes != Meaning != Permission"',
        'principle=""',
        cmd,
    )
    assert receipt["killed"] is True
    assert receipt["survived"] is False
    assert receipt["restored"] is True
    assert receipt["mutated_rc"] != 0
    assert receipt["sha256_before"] == receipt["sha256_after"]


def test_mutation_kill_blank_contract_summary(
    mutation_mod: Any, tmp_path: Path
) -> None:
    temp_copy = tmp_path / "rsi_transfer_eval.py"
    shutil.copy2(CANONICAL_EVAL_SCRIPT, temp_copy)

    cmd = (
        f'"{sys.executable}" -B -c "'
        "import importlib.util, sys; "
        f"p = r'{temp_copy}'; "
        "spec = importlib.util.spec_from_file_location('rsi_tmp_cs', p); "
        "m = importlib.util.module_from_spec(spec); "
        "sys.modules['rsi_tmp_cs'] = m; "
        "spec.loader.exec_module(m); "
        "r = m.run_full_evaluation(seed=1000, distilled_pack=m.default_distilled_pack()); "
        "assert r['decision_gate']['verdict'] == 'replicate' and r['transfer_benchmark']['retained_memory_summary']['verified_rate'] == 1.0"
        '"'
    )

    _rc, receipt = mutation_mod.run_mutation_check(
        temp_copy,
        "reconcile effect log ",
        "",
        cmd,
    )
    assert receipt["killed"] is True
    assert receipt["survived"] is False
    assert receipt["restored"] is True
    assert receipt["mutated_rc"] != 0
    assert receipt["sha256_before"] == receipt["sha256_after"]
