"""Unit and integration tests for benchmarks.rsi.coevolution_forge (W22-D)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from benchmarks.rsi.autocurriculum import (
    CoevolutionForge as AutoCoevolutionForge,
    CoevolutionGenerationReceipt as AutoCoevolutionGenerationReceipt,
    ForgeConfig as AutoForgeConfig,
    ForgeResult as AutoForgeResult,
)
from benchmarks.rsi.coevolution_forge import (
    CoevolutionForge,
    CoevolutionGenerationReceipt,
    ForgeConfig,
    ForgeResult,
    main,
    run_self_test,
)


def test_forge_config_defaults_and_validation() -> None:
    cfg = ForgeConfig()
    assert cfg.generations == 10
    assert cfg.population_size == 8
    assert cfg.zpd_target_pass_rate == 0.65
    assert cfg.verifier_collapse_threshold == 0.95
    assert cfg.seed == 42

    with pytest.raises(ValueError):
        ForgeConfig(generations=0)
    with pytest.raises(ValueError):
        ForgeConfig(population_size=1)
    with pytest.raises(ValueError):
        ForgeConfig(zpd_target_pass_rate=0.0)
    with pytest.raises(ValueError):
        ForgeConfig(zpd_target_pass_rate=1.0)
    with pytest.raises(ValueError):
        ForgeConfig(verifier_collapse_threshold=0.5)


def test_forge_result_validation() -> None:
    receipt = CoevolutionGenerationReceipt(
        generation=0,
        solver_pass_rate=0.5,
        adversarial_kill_rate=0.25,
        proof_verified_count=4,
        causal_replays_used=8,
        verifier_collapsed=False,
    )
    res = ForgeResult(
        best_solver_id="solver-0",
        best_verifier_id="verifier-0",
        holdout_pass_rate=0.75,
        receipts=(receipt,),
        status="completed",
    )
    assert res.status == "completed"

    with pytest.raises(ValueError):
        ForgeResult(
            best_solver_id="solver-0",
            best_verifier_id="verifier-0",
            holdout_pass_rate=0.75,
            receipts=(receipt,),
            status="invalid_status",
        )


def test_step_generation_and_zpd_targeting() -> None:
    cfg = ForgeConfig(
        generations=2,
        population_size=2,
        zpd_target_pass_rate=0.65,
        verifier_collapse_threshold=0.95,
        seed=42,
    )
    forge = CoevolutionForge(cfg)
    assert forge._proposer.zpd_low == pytest.approx(0.40)
    assert forge._proposer.zpd_high == pytest.approx(0.80)

    receipt = forge.step_generation(0)
    assert isinstance(receipt, CoevolutionGenerationReceipt)
    assert receipt.generation == 0
    assert 0.0 <= receipt.solver_pass_rate <= 1.0
    assert 0.0 <= receipt.adversarial_kill_rate <= 1.0
    assert receipt.proof_verified_count >= 0
    assert receipt.causal_replays_used > 0


def test_verifier_collapse_early_abort() -> None:
    cfg = ForgeConfig(generations=5, population_size=2, seed=42)
    forge = CoevolutionForge(cfg)

    collapsed_receipt = CoevolutionGenerationReceipt(
        generation=0,
        solver_pass_rate=0.99,
        adversarial_kill_rate=0.0,
        proof_verified_count=2,
        causal_replays_used=4,
        verifier_collapsed=True,
    )
    with patch.object(
        forge, "step_generation", side_effect=[collapsed_receipt, collapsed_receipt]
    ) as mock_step:
        result = forge.run()
        assert mock_step.call_count == 2
        assert result.status == "killed_verifier_collapse"
        assert len(result.receipts) == 2


def test_single_collapse_does_not_abort() -> None:
    cfg = ForgeConfig(generations=3, population_size=2, seed=42)
    forge = CoevolutionForge(cfg)

    r_collapsed = CoevolutionGenerationReceipt(
        generation=0,
        solver_pass_rate=0.99,
        adversarial_kill_rate=0.0,
        proof_verified_count=2,
        causal_replays_used=4,
        verifier_collapsed=True,
    )
    r_healthy = CoevolutionGenerationReceipt(
        generation=1,
        solver_pass_rate=0.60,
        adversarial_kill_rate=0.20,
        proof_verified_count=2,
        causal_replays_used=4,
        verifier_collapsed=False,
    )
    with patch.object(
        forge, "step_generation", side_effect=[r_collapsed, r_healthy, r_collapsed]
    ) as mock_step:
        result = forge.run()
        assert mock_step.call_count == 3
        assert result.status == "completed"
        assert len(result.receipts) == 3


def test_holdout_zero_overlap() -> None:
    cfg = ForgeConfig(generations=1, population_size=2, seed=42)
    forge = CoevolutionForge(cfg)
    forge.step_generation(0)
    holdout_pass_rate, visible_hidden_overlap_count = forge._evaluate_holdout(
        forge._solvers[0]
    )
    assert 0.0 <= holdout_pass_rate <= 1.0
    assert visible_hidden_overlap_count == 0


def test_autocurriculum_wiring() -> None:
    assert AutoCoevolutionForge is CoevolutionForge
    assert AutoForgeConfig is ForgeConfig
    assert AutoForgeResult is ForgeResult
    assert AutoCoevolutionGenerationReceipt is CoevolutionGenerationReceipt


def test_self_test_cli_entrypoint() -> None:
    summary = run_self_test()
    assert summary["status"] in ("completed", "killed_verifier_collapse")
    assert summary["generations_run"] >= 1
    assert main(["--self-test"]) == 0


def test_is_collapsed_trivial_pass_rate_and_healthy_zero_kill_rate() -> None:
    cfg = ForgeConfig(
        generations=2,
        population_size=2,
        verifier_collapse_threshold=0.95,
        seed=42,
    )
    forge = CoevolutionForge(cfg)

    # Trivial >0.95 or <0.05 solver_pass_rate triggers collapse
    assert forge._is_collapsed(0.96, 0.5) is True
    assert forge._is_collapsed(0.04, 0.5) is True

    # adversarial_kill_rate == 0.0 with solver_pass_rate in (0.05, 0.95] does NOT collapse
    assert forge._is_collapsed(0.06, 0.0) is False
    assert forge._is_collapsed(0.50, 0.0) is False
    assert forge._is_collapsed(0.95, 0.0) is False

    # End-to-end run() with zero kill rate and in-range pass rate completes
    healthy_zero_kill = CoevolutionGenerationReceipt(
        generation=0,
        solver_pass_rate=0.60,
        adversarial_kill_rate=0.0,
        proof_verified_count=2,
        causal_replays_used=4,
        verifier_collapsed=forge._is_collapsed(0.60, 0.0),
    )
    assert healthy_zero_kill.verifier_collapsed is False
    with patch.object(
        forge, "step_generation", side_effect=[healthy_zero_kill, healthy_zero_kill]
    ):
        res_ok = forge.run()
        assert res_ok.status == "completed"

    # End-to-end run() with <0.05 solver_pass_rate triggers killed_verifier_collapse
    trivial_low = CoevolutionGenerationReceipt(
        generation=0,
        solver_pass_rate=0.04,
        adversarial_kill_rate=0.5,
        proof_verified_count=0,
        causal_replays_used=4,
        verifier_collapsed=forge._is_collapsed(0.04, 0.5),
    )
    assert trivial_low.verifier_collapsed is True
    with patch.object(forge, "step_generation", side_effect=[trivial_low, trivial_low]):
        res_killed = forge.run()
        assert res_killed.status == "killed_verifier_collapse"


def test_evaluate_holdout_returns_bool_list_for_azr_tasks() -> None:
    cfg = ForgeConfig(generations=1, population_size=2, seed=42)
    forge = CoevolutionForge(cfg)
    forge.step_generation(0)

    tasks = forge._proposer.propose_batch(
        generation=1, batch_size=3, recent_solve_rate=0.6
    )
    outcomes = forge.evaluate_holdout(tasks)
    assert isinstance(outcomes, list)
    assert len(outcomes) == len(tasks)
    assert all(isinstance(item, bool) for item in outcomes)

    assert forge.evaluate_holdout([]) == []
