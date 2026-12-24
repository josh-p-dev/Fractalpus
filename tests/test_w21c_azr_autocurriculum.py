from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.rsi.autocurriculum import (
    TASK_TYPES,
    AZRTask,
    AdversarialTestVerifier,
    AutocurriculumEngine,
    ZPDProposer,
    program_signature,
    run_self_test,
)
from fractalpus.invention_synthesizer import (
    ASTNode,
    CapsuleArchive,
    CapsuleTamperError,
    RepoAirgapError,
    build_capsule,
    eval_ast,
    verify_capsule_integrity,
)


def test_task_modes_deduction_abduction_induction(tmp_path: Path) -> None:
    assert TASK_TYPES == ("deduction", "abduction", "induction")
    proposer = ZPDProposer(seed=42)
    engine = AutocurriculumEngine(
        repo_id="test-modes",
        archive_dir=tmp_path / "archive",
        seed=42,
        curriculum_mode="zpd_ratchet",
    )
    verifier = AdversarialTestVerifier(seed=42)

    for mode in TASK_TYPES:
        task = proposer.propose_task(generation=0, task_type=mode, difficulty=2)
        assert isinstance(task, AZRTask)
        assert task.task_type == mode
        assert task.mode == mode
        assert task.difficulty == 2
        assert task.generation == 0
        assert len(task.sha256) == 64

        candidate, steps = engine.solve_task(task)
        assert steps >= 1
        verdict = verifier.verify_solution(task, candidate)
        assert verdict.passed is True, f"Failed on mode={mode}: {verdict.reason}"
        assert verdict.task_type == mode
        assert verdict.rejected_trivial is False


def test_zpd_reward_curve_and_target_difficulty_ratcheting() -> None:
    proposer = ZPDProposer(seed=1, zpd_low=0.25, zpd_high=0.75)

    assert proposer.learnability_reward(0.0) == pytest.approx(0.0)
    assert proposer.learnability_reward(0.5) == pytest.approx(1.0)
    assert proposer.learnability_reward(1.0) == pytest.approx(0.0)
    assert proposer.learnability_reward(0.25) == pytest.approx(0.5)
    assert proposer.learnability_reward(0.75) == pytest.approx(0.5)
    assert proposer.learnability_reward(-0.5) == pytest.approx(0.0)
    assert proposer.learnability_reward(1.5) == pytest.approx(0.0)

    # Ratchet up when solve_rate > zpd_high, clamped at 5
    assert proposer.target_difficulty(0.9, 2) == 3
    assert proposer.target_difficulty(1.0, 5) == 5

    # Ratchet down when solve_rate < zpd_low, clamped at 1
    assert proposer.target_difficulty(0.1, 3) == 2
    assert proposer.target_difficulty(0.0, 1) == 1

    # Hold inside [zpd_low, zpd_high]
    assert proposer.target_difficulty(0.5, 3) == 3
    assert proposer.target_difficulty(0.25, 3) == 3
    assert proposer.target_difficulty(0.75, 3) == 3


def test_adversarial_verifier_rejects_constant_and_spurious_hypotheses() -> None:
    proposer = ZPDProposer(seed=7)
    verifier = AdversarialTestVerifier(seed=7)

    # Induction: constant AST must be rejected for non-constant target program
    ind_task = proposer.propose_task(generation=0, task_type="induction", difficulty=2)
    constant_ast = ASTNode("CONST", (eval_ast(ind_task.program_ast, ind_task.inputs),))
    verdict_const = verifier.verify_solution(ind_task, constant_ast)
    assert verdict_const.passed is False
    assert verdict_const.rejected_trivial is True

    # Deduction: wrong output value rejected
    ded_task = proposer.propose_task(generation=0, task_type="deduction", difficulty=2)
    wrong_val = "__spurious_wrong_output__"
    verdict_ded = verifier.verify_solution(ded_task, wrong_val)
    assert verdict_ded.passed is False

    # Abduction: wrong input mapping rejected
    abd_task = proposer.propose_task(generation=0, task_type="abduction", difficulty=2)
    bad_env = {var: 999999999 for var in abd_task.input_vars}
    verdict_abd = verifier.verify_solution(abd_task, bad_env)
    # Only if 999999999 happens not to evaluate to expected_output
    if eval_ast(abd_task.program_ast, bad_env) != abd_task.expected_output:
        assert verdict_abd.passed is False


def test_capsule_tamper_and_repo_airgap(tmp_path: Path) -> None:
    proposer = ZPDProposer(seed=11)
    task = proposer.propose_task(generation=0, task_type="induction", difficulty=2)
    capsule = build_capsule(
        name="cap-alpha",
        program=task.program_ast,
        input_vars=task.input_vars,
        repo_id="repo-alpha",
    )
    assert verify_capsule_integrity(capsule) is True

    # Tamper with capsule payload -> CapsuleTamperError
    tampered = dataclasses.replace(capsule, ast_dict={"op": "CONST", "args": [42]})
    with pytest.raises(CapsuleTamperError):
        verify_capsule_integrity(tampered)

    # Repo airgap: archive belonging to repo-alpha rejects repo-beta
    archive = CapsuleArchive(store_dir=tmp_path / "airgap_archive", repo_id="repo-alpha")
    archive.save_capsule(capsule)
    other_capsule = build_capsule(
        name="cap-beta",
        program=task.program_ast,
        input_vars=task.input_vars,
        repo_id="repo-beta",
    )
    with pytest.raises(RepoAirgapError):
        archive.save_capsule(other_capsule)


def test_zero_overlap_hashing_and_excluded_program_hashes() -> None:
    ast_a = ASTNode("ADD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (1,))))
    ast_b = ASTNode("ADD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (1,))))
    ast_c = ASTNode("ADD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (2,))))

    assert program_signature(ast_a) == program_signature(ast_b)
    assert program_signature(ast_a) != program_signature(ast_c)

    proposer = ZPDProposer(seed=99)
    first = proposer.propose_task(generation=0, task_type="deduction", difficulty=1)
    excluded = {program_signature(first.program_ast)}

    second = proposer.propose_task(
        generation=0,
        task_type="deduction",
        difficulty=1,
        excluded_program_hashes=excluded,
    )
    assert program_signature(second.program_ast) not in excluded


def test_zpd_ratchet_distillation_and_difficulty_progression(tmp_path: Path) -> None:
    engine = AutocurriculumEngine(
        repo_id="test-ratchet",
        archive_dir=tmp_path / "ratchet_archive",
        seed=20261220,
        curriculum_mode="zpd_ratchet",
    )
    metrics = engine.run(n_generations=3, batch_size=6)
    assert len(metrics) == 3
    assert sum(m.capsules_archived for m in metrics) >= 1
    assert sum(m.tasks_solved for m in metrics) >= 1
    # Difficulty should progress above initial difficulty 1
    assert metrics[-1].mean_difficulty >= metrics[0].mean_difficulty


def test_self_test_function_and_cli_entrypoint() -> None:
    result = run_self_test()
    assert result["ok"] is True
    assert result["generations"] >= 1
    assert result["total_solved"] >= 1

    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "-m", "benchmarks.rsi.autocurriculum", "--self-test"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    payload = json.loads(proc.stdout.strip())
    assert payload["ok"] is True


def test_static_mode_multi_generation_difficulty_one_no_exhaustion(tmp_path: Path) -> None:
    engine = AutocurriculumEngine(
        repo_id="test-static-d1",
        archive_dir=tmp_path / "static_archive",
        seed=20261220,
        curriculum_mode="static",
    )
    metrics = engine.run(n_generations=5, batch_size=6)
    assert len(metrics) == 5
    assert sum(m.tasks_solved for m in metrics) >= 1
