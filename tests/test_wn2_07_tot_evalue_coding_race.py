"""Behavioral tests for Tree-of-Thoughts anytime-valid e-value coding race."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from email.message import Message
import io
import json
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest

from fractalpus import jev_adapter
from fractalpus.bon_mav import run_tot_evalue_coding_race
from fractalpus.bon_mav import tot_evalue_coding_race as race_mod
from fractalpus.bon_mav.tot_evalue_coding_race import (
    DEFAULT_PRUNE_THRESHOLD,
    BranchRaceState,
    BranchStepOutput,
    BranchStrategySpec,
    CodingRaceResult,
    RaceConfig,
    SequentialEValueTracker,
    VerificationCheckpoint,
    build_ephemeral_branch_spec,
    build_strategy_specs,
    evaluate_checkpoint,
)
from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID, BudgetLedger


def _make_429_error(
    retry_after: str = "0.25",
    url: str = "https://openrouter.ai/api/v1/chat/completions",
) -> HTTPError:
    headers = Message()
    headers["Retry-After"] = retry_after
    return HTTPError(
        url=url,
        code=429,
        msg="Too Many Requests",
        hdrs=headers,
        fp=io.BytesIO(b'{"error": {"message": "rate limited"}}'),
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped:
            rows.append(json.loads(stripped))
    return rows


def test_top_level_export_matches_module_function() -> None:
    assert callable(run_tot_evalue_coding_race)
    assert run_tot_evalue_coding_race is race_mod.run_tot_evalue_coding_race
    assert DEFAULT_PRUNE_THRESHOLD == pytest.approx(20.0)


def test_early_evalue_pruning_halts_dominated_losing_branches() -> None:
    max_steps = 8
    specs = [
        BranchStrategySpec(
            branch_id="branch_winner",
            strategy_name="fast_clean",
            system_prompt="Produce fast, clean, correct Python code.",
            max_steps=max_steps,
            estimated_step_cost_usd=0.01,
        ),
        BranchStrategySpec(
            branch_id="branch_loser_1",
            strategy_name="broken_syntax",
            system_prompt="Draft attempt 1.",
            max_steps=max_steps,
            estimated_step_cost_usd=0.01,
        ),
        BranchStrategySpec(
            branch_id="branch_loser_2",
            strategy_name="failing_tests",
            system_prompt="Draft attempt 2.",
            max_steps=max_steps,
            estimated_step_cost_usd=0.01,
        ),
        BranchStrategySpec(
            branch_id="branch_loser_3",
            strategy_name="buggy_logic",
            system_prompt="Draft attempt 3.",
            max_steps=max_steps,
            estimated_step_cost_usd=0.01,
        ),
    ]
    call_counts: dict[str, int] = {spec.branch_id: 0 for spec in specs}
    winner_code = "def solve(xs):\n    return sum(xs)\n"
    winner_patch = "--- a/sol.py\n+++ b/sol.py\n@@ -1 +1,2 @@\n+def solve(xs):\n+    return sum(xs)\n"

    def branch_runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: list[VerificationCheckpoint],
    ) -> BranchStepOutput:
        call_counts[spec.branch_id] += 1
        if spec.branch_id == "branch_winner":
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code=winner_code,
                patch_diff=winner_patch,
                cost_usd=0.01,
            )
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code="def solve(xs)\n    return broken(\n",
            patch_diff="",
            cost_usd=0.01,
        )

    def unit_eval(code: str, spec: BranchStrategySpec, step_index: int) -> float:
        return 1.0 if "return sum(xs)" in code else 0.0

    def ruff_check(code: str) -> bool:
        return "return sum(xs)" in code

    def jev_score(code: str, task_prompt: str, ctx: dict[str, Any]) -> float:
        return 0.96 if "return sum(xs)" in code else 0.05

    config = RaceConfig(
        prune_threshold=20.0,
        max_steps=max_steps,
        min_steps_before_prune=1,
        estimated_step_cost_usd=0.01,
        use_ruff=True,
        use_jev=True,
        provenance="synthetic_test",
    )

    result = run_tot_evalue_coding_race(
        "Implement fast sum function solve(xs)",
        branch_specs=specs,
        config=config,
        branch_runner=branch_runner,
        unit_test_evaluator=unit_eval,
        ruff_checker=ruff_check,
        jev_scorer=jev_score,
    )

    assert isinstance(result, CodingRaceResult)
    assert result.winner_branch_id == "branch_winner"
    assert result.winning_code == winner_code
    assert result.winning_patch == winner_patch
    assert result.steps_saved > 0
    assert result.estimated_budget_saved_usd > 0.0

    branches_by_id = {b.branch_id: b for b in result.branches}
    winner_state = branches_by_id["branch_winner"]
    assert isinstance(winner_state, BranchRaceState)
    assert call_counts["branch_winner"] == winner_state.steps_executed
    assert winner_state.steps_executed == max_steps

    for loser_id in ("branch_loser_1", "branch_loser_2", "branch_loser_3"):
        loser = branches_by_id[loser_id]
        assert loser.status == "pruned"
        assert loser.pruned_at_step is not None
        assert loser.pruned_at_step < max_steps
        assert loser.steps_executed < max_steps
        assert call_counts[loser_id] == loser.steps_executed
        assert loser.prune_e_value is not None
        assert loser.prune_e_value >= 20.0


def test_incremental_checkpoint_scoring_and_leader_switching() -> None:
    max_steps = 10
    specs = [
        BranchStrategySpec(
            branch_id="branch_a",
            strategy_name="early_lead_then_degrade",
            system_prompt="Strategy A",
            max_steps=max_steps,
        ),
        BranchStrategySpec(
            branch_id="branch_b",
            strategy_name="slow_start_then_optimal",
            system_prompt="Strategy B",
            max_steps=max_steps,
        ),
    ]

    def branch_runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: list[VerificationCheckpoint],
    ) -> BranchStepOutput:
        if spec.branch_id == "branch_a":
            if step_index <= 2:
                return BranchStepOutput(
                    branch_id=spec.branch_id,
                    step_index=step_index,
                    code="def f(x):\n    return x + 1  # a_good\n",
                    patch_diff="diff a good",
                )
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code="def f(x)\n    broken a syntax\n",
                patch_diff="diff a bad",
            )
        if step_index <= 2:
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code="def f(x):\n    return x  # b_weak\n",
                patch_diff="diff b weak",
            )
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code="def f(x):\n    return x + 1  # b_optimal\n",
            patch_diff="diff b optimal",
        )

    def unit_eval(code: str, spec: BranchStrategySpec, step_index: int) -> float:
        if "a_good" in code:
            return 0.9
        if "b_weak" in code:
            return 0.2
        if "b_optimal" in code:
            return 1.0
        return 0.0

    def ruff_check(code: str) -> bool:
        return "a_good" in code or "b_optimal" in code

    def jev_score(code: str, task_prompt: str, ctx: dict[str, Any]) -> float:
        if "a_good" in code:
            return 0.9
        if "b_weak" in code:
            return 0.2
        if "b_optimal" in code:
            return 1.0
        return 0.1

    config = RaceConfig(
        prune_threshold=20.0,
        max_steps=max_steps,
        min_steps_before_prune=1,
        use_ruff=True,
        use_jev=True,
        provenance="synthetic_test",
    )

    result = run_tot_evalue_coding_race(
        "Implement optimal f(x)",
        branch_specs=specs,
        config=config,
        branch_runner=branch_runner,
        unit_test_evaluator=unit_eval,
        ruff_checker=ruff_check,
        jev_scorer=jev_score,
    )

    leader_ids = [entry["leader_branch_id"] for entry in result.leader_history]
    assert len(leader_ids) >= 3
    assert leader_ids[0] == "branch_a"
    assert "branch_b" in leader_ids
    assert result.winner_branch_id == "branch_b"
    assert result.winning_code == "def f(x):\n    return x + 1  # b_optimal\n"


def test_evaluate_checkpoint_scoring_and_safe_defaults() -> None:
    spec_a = BranchStrategySpec(
        branch_id="b1",
        strategy_name="syntax_test",
        system_prompt="Strategy",
    )
    cfg_both = RaceConfig(use_ruff=True, use_jev=True, provenance="synthetic_test")
    syntax_err_cp = evaluate_checkpoint(
        "def broken(\n",
        spec=spec_a,
        step_index=1,
        step_output=BranchStepOutput(branch_id="b1", step_index=1, code="def broken(\n"),
        config=cfg_both,
        ruff_checker=lambda code: True,
        unit_test_evaluator=lambda code, spec, step_index: 1.0,
        jev_scorer=lambda code, task_prompt, ctx: 0.8,
        task_prompt="Test AST failure",
    )
    assert isinstance(syntax_err_cp, VerificationCheckpoint)
    assert syntax_err_cp.ast_valid is False

    spec_b = BranchStrategySpec(
        branch_id="b2",
        strategy_name="default_eval",
        system_prompt="Strategy",
    )
    cfg_ruff_only = RaceConfig(use_ruff=True, use_jev=False, provenance="synthetic_test")
    default_eval_cp = evaluate_checkpoint(
        "def valid(x):\n    return x\n",
        spec=spec_b,
        step_index=1,
        step_output=BranchStepOutput(
            branch_id="b2",
            step_index=1,
            code="def valid(x):\n    return x\n",
        ),
        config=cfg_ruff_only,
        ruff_checker=lambda code: True,
        unit_test_evaluator=None,
    )
    assert default_eval_cp.ast_valid is True
    assert default_eval_cp.ruff_clean is True
    assert default_eval_cp.unit_pass_fraction == pytest.approx(0.0)

    weights = {
        "ast_valid": 0.1,
        "ruff_clean": 0.2,
        "unit_pass_fraction": 0.5,
        "jev_s1_score": 0.2,
    }
    spec_c = BranchStrategySpec(
        branch_id="b3",
        strategy_name="weighted",
        system_prompt="Strategy",
    )
    cfg_weighted = RaceConfig(
        use_ruff=True,
        use_jev=True,
        checkpoint_weights=weights,
        provenance="synthetic_test",
    )
    weighted_cp = evaluate_checkpoint(
        "def valid(x):\n    return x * 2\n",
        spec=spec_c,
        step_index=2,
        step_output=BranchStepOutput(
            branch_id="b3",
            step_index=2,
            code="def valid(x):\n    return x * 2\n",
        ),
        config=cfg_weighted,
        ruff_checker=lambda code: False,
        unit_test_evaluator=lambda code, spec, step_index: 0.8,
        jev_scorer=lambda code, task_prompt, ctx: 0.5,
        task_prompt="Test weights",
    )
    expected = (0.1 * 1.0) + (0.2 * 0.0) + (0.5 * 0.8) + (0.2 * 0.5)
    assert weighted_cp.composite_score == pytest.approx(expected, abs=1e-6)


def test_sequential_evalue_tracker_anytime_valid_invariants() -> None:
    tracker = SequentialEValueTracker(
        prune_threshold=20.0,
        bet_fraction=0.95,
    )
    assert tracker.e_value("a", "b") == pytest.approx(1.0)
    assert tracker.e_value("b", "a") == pytest.approx(1.0)

    # Equal scores keep e-value at 1.0 (never false-prune tied branches).
    for _ in range(5):
        tracker.update({"a": 0.7, "b": 0.7})
        assert tracker.e_value("a", "b") == pytest.approx(1.0)
        assert tracker.e_value("b", "a") == pytest.approx(1.0)
        prune_ab, val_ab = tracker.should_prune("a", "b")
        prune_ba, val_ba = tracker.should_prune("b", "a")
        assert prune_ab is False
        assert prune_ba is False
        assert val_ab == pytest.approx(1.0)
        assert val_ba == pytest.approx(1.0)

    # Pairwise product invariant across arbitrary asymmetric score sequences.
    pair_tracker = SequentialEValueTracker(
        prune_threshold=20.0,
        bet_fraction=0.9,
    )
    score_sequence = [
        (0.95, 0.15),
        (0.80, 0.30),
        (0.20, 0.90),
        (0.55, 0.55),
        (0.99, 0.05),
        (0.10, 0.70),
        (0.85, 0.25),
    ]
    for score_a, score_b in score_sequence:
        pair_tracker.update({"a": score_a, "b": score_b})
        e_ab = pair_tracker.e_value("a", "b")
        e_ba = pair_tracker.e_value("b", "a")
        assert e_ab * e_ba <= 1.0 + 1e-9

    with pytest.raises(ValueError):
        SequentialEValueTracker(prune_threshold=1.0)
    with pytest.raises(ValueError):
        SequentialEValueTracker(prune_threshold=0.5)
    with pytest.raises(ValueError):
        SequentialEValueTracker(bet_fraction=0.0)
    with pytest.raises(ValueError):
        SequentialEValueTracker(bet_fraction=1.0)


def test_budget_ledger_governance_exhaustion_and_pruning_headroom(tmp_path: Path) -> None:
    scope_exhaust = "race_exhaust_scope"
    ledger_exhaust = BudgetLedger(tmp_path / "budget_exhaust.db", seed_default_caps=False)
    try:
        ledger_exhaust.set_cap(scope_exhaust, 0.05)
        specs = build_strategy_specs(
            num_branches=3,
            max_steps=6,
            estimated_step_cost_usd=0.01,
        )

        def equal_runner(
            spec: BranchStrategySpec,
            step_index: int,
            history: list[VerificationCheckpoint],
        ) -> BranchStepOutput:
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code="def solve(x):\n    return x\n",
                patch_diff="diff",
                cost_usd=0.01,
            )

        res_exhaust = run_tot_evalue_coding_race(
            "Tight budget race",
            branch_specs=specs,
            config=RaceConfig(
                max_steps=6,
                estimated_step_cost_usd=0.01,
                budget_scope_key=scope_exhaust,
                use_ruff=False,
                use_jev=False,
                provenance="synthetic_test",
            ),
            branch_runner=equal_runner,
            unit_test_evaluator=lambda code, spec, step_index: 0.5,
            budget_ledger=ledger_exhaust,
        )

        snap = ledger_exhaust.snapshot(scope_exhaust)
        assert snap.spent_usd <= 0.05 + 1e-9
        assert res_exhaust.budget_snapshot is not None
        assert res_exhaust.budget_snapshot["cap_usd"] == pytest.approx(0.05)
        assert res_exhaust.budget_snapshot["spent_usd"] == pytest.approx(snap.spent_usd)
        assert any(b.status == "budget_exhausted" for b in res_exhaust.branches)
    finally:
        ledger_exhaust.close()

    # Early pruning preserves real unspent headroom in BudgetLedger.
    scope_prune = "race_prune_scope"
    ledger_prune = BudgetLedger(tmp_path / "budget_prune.db", seed_default_caps=False)
    try:
        cap_usd = 0.32
        ledger_prune.set_cap(scope_prune, cap_usd)
        specs = build_strategy_specs(
            num_branches=4,
            max_steps=8,
            estimated_step_cost_usd=0.01,
        )
        winner_id = specs[0].branch_id

        def pruning_runner(
            spec: BranchStrategySpec,
            step_index: int,
            history: list[VerificationCheckpoint],
        ) -> BranchStepOutput:
            if spec.branch_id == winner_id:
                return BranchStepOutput(
                    branch_id=spec.branch_id,
                    step_index=step_index,
                    code="def solve(x):\n    return x + 1\n",
                    patch_diff="winner diff",
                    cost_usd=0.01,
                )
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code="def solve(x)\n    broken\n",
                patch_diff="",
                cost_usd=0.01,
            )

        res_prune = run_tot_evalue_coding_race(
            "Pruning headroom race",
            branch_specs=specs,
            config=RaceConfig(
                prune_threshold=20.0,
                max_steps=8,
                estimated_step_cost_usd=0.01,
                budget_scope_key=scope_prune,
                use_ruff=False,
                use_jev=False,
                provenance="synthetic_test",
            ),
            branch_runner=pruning_runner,
            unit_test_evaluator=lambda code, spec, step_index: 1.0 if "return x + 1" in code else 0.0,
            budget_ledger=ledger_prune,
        )

        snap_prune = ledger_prune.snapshot(scope_prune)
        assert res_prune.steps_saved > 0
        assert snap_prune.spent_usd < cap_usd
        assert snap_prune.available_usd > 0.0
    finally:
        ledger_prune.close()


def test_http_429_retry_after_recovery_and_no_invented_branch_cap() -> None:
    requested_branches = 32
    specs_many = build_strategy_specs(num_branches=requested_branches)
    assert len(specs_many) == requested_branches
    assert len({s.branch_id for s in specs_many}) == requested_branches

    specs = [
        BranchStrategySpec(
            branch_id="branch_flaky_winner",
            strategy_name="retry_resilient",
            system_prompt="Winner prompt",
            max_steps=4,
        ),
        BranchStrategySpec(
            branch_id="branch_steady_loser",
            strategy_name="naive",
            system_prompt="Loser prompt",
            max_steps=4,
        ),
    ]
    attempts: dict[str, int] = {"branch_flaky_winner": 0, "branch_steady_loser": 0}
    recorded_sleeps: list[float] = []

    def flaky_runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: list[VerificationCheckpoint],
    ) -> BranchStepOutput:
        attempts[spec.branch_id] += 1
        if spec.branch_id == "branch_flaky_winner" and step_index == 1 and attempts[spec.branch_id] == 1:
            raise _make_429_error("0.25")
        if spec.branch_id == "branch_flaky_winner":
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code="def solve(x):\n    return x * 3\n",
                patch_diff="winner patch",
            )
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code="def solve(x)\n    bad\n",
            patch_diff="",
        )

    result = run_tot_evalue_coding_race(
        "Handle 429 cleanly",
        branch_specs=specs,
        config=RaceConfig(
            max_steps=4,
            max_retries_429=3,
            use_ruff=False,
            use_jev=False,
            provenance="synthetic_test",
        ),
        branch_runner=flaky_runner,
        unit_test_evaluator=lambda code, spec, step_index: 1.0 if "return x * 3" in code else 0.0,
        sleep_fn=recorded_sleeps.append,
    )

    assert result.winner_branch_id == "branch_flaky_winner"
    assert result.backpressure_telemetry["rate_limit_events"] >= 1
    assert any(delay == pytest.approx(0.25) for delay in recorded_sleeps)
    winner_state = next(b for b in result.branches if b.branch_id == "branch_flaky_winner")
    assert winner_state.retries_429 >= 1


def test_canonical_decision_contract_effect_and_provenance_gating(tmp_path: Path) -> None:
    ops_live = tmp_path / "live_repo" / ".ops"
    specs = build_strategy_specs(num_branches=3, max_steps=8)
    winner_id = specs[0].branch_id

    def runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: list[VerificationCheckpoint],
    ) -> BranchStepOutput:
        if spec.branch_id == winner_id:
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code="def solve(x):\n    return x + 42\n",
                patch_diff="diff live winner",
            )
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code="def solve(x)\n    syntax_err\n",
            patch_diff="",
        )

    live_result = run_tot_evalue_coding_race(
        "Emit canonical receipts",
        branch_specs=specs,
        config=RaceConfig(
            prune_threshold=20.0,
            max_steps=8,
            use_ruff=False,
            use_jev=False,
            provenance="live_execution",
            ops_dir=str(ops_live),
            repo_root=str(ops_live.parent),
        ),
        branch_runner=runner,
        unit_test_evaluator=lambda code, spec, step_index: 1.0 if "return x + 42" in code else 0.0,
    )

    contract = live_result.decision_contract
    effect = live_result.decision_effect
    assert contract["schema_version"] == "DecisionContractV1"
    assert contract["identified_consumer"] != contract["producer_id"]
    assert contract["default_on"] is True
    assert effect["schema_version"] == "DecisionEffectV1"
    assert effect["behavioral_delta"]["changed"] is True
    receipt_id = effect["behavioral_delta"]["receipt_id"]
    assert isinstance(receipt_id, str) and receipt_id.strip()

    ledger_rows = _read_jsonl(ops_live / "capability_ledger.jsonl")
    assert len(ledger_rows) >= 2
    stages = {row.get("stage") for row in ledger_rows}
    assert "invoked" in stages
    assert "effective" in stages

    eff_rows = [row for row in ledger_rows if row.get("stage") == "effective"]
    eff_row = eff_rows[-1]
    detail = eff_row.get("detail") or {}
    assert detail["winner_branch_id"] == winner_id
    assert detail["saved_steps"] > 0
    assert len(detail["pruned_branch_ids"]) >= 1
    assert eff_row.get("operational_credit") == pytest.approx(1.0) or detail.get(
        "operational_credit"
    ) == pytest.approx(1.0)

    # Synthetic provenance must never claim live operational credit.
    ops_synth = tmp_path / "synth_repo" / ".ops"
    run_tot_evalue_coding_race(
        "Synthetic provenance run",
        branch_specs=specs,
        config=RaceConfig(
            prune_threshold=20.0,
            max_steps=8,
            use_ruff=False,
            use_jev=False,
            provenance="synthetic_test",
            ops_dir=str(ops_synth),
            repo_root=str(ops_synth.parent),
        ),
        branch_runner=runner,
        unit_test_evaluator=lambda code, spec, step_index: 1.0 if "return x + 42" in code else 0.0,
    )
    synth_rows = _read_jsonl(ops_synth / "capability_ledger.jsonl")
    for row in synth_rows:
        credit = row.get("operational_credit")
        if credit is None and isinstance(row.get("detail"), dict):
            credit = row["detail"].get("operational_credit")
        assert not (row.get("stage") == "effective" and row.get("provenance") == "live_execution")
        if credit is not None:
            assert credit == pytest.approx(0.0)


def test_default_hypersquad_zero_history_integration() -> None:
    specs = build_strategy_specs(num_branches=3, max_steps=8)
    winner_strategy_prompt = specs[0].system_prompt
    seen_payloads: list[dict[str, Any]] = []

    def squad_client_fn(payload: dict[str, Any]) -> dict[str, Any]:
        seen_payloads.append(payload)
        messages = payload.get("messages") or []
        sys_text = next(
            (str(m.get("content", "")) for m in messages if m.get("role") == "system"),
            "",
        )
        if winner_strategy_prompt in sys_text:
            content = json.dumps(
                {
                    "code": "def add(a, b):\n    return a + b\n",
                    "patch_diff": "--- a/math.py\n+++ b/math.py\n+def add(a, b):\n+    return a + b\n",
                    "summary": "clean optimal implementation",
                }
            )
        else:
            content = json.dumps(
                {
                    "code": "def add(a, b)\n    return broken\n",
                    "patch_diff": "",
                    "summary": "invalid draft",
                }
            )
        return {
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 15},
        }

    result = run_tot_evalue_coding_race(
        "Implement add(a, b)",
        branch_specs=specs,
        config=RaceConfig(
            prune_threshold=20.0,
            max_steps=8,
            use_ruff=False,
            use_jev=False,
            provenance="synthetic_test",
        ),
        branch_runner=None,
        squad_client_fn=squad_client_fn,
        unit_test_evaluator=lambda code, spec, step_index: 1.0 if "return a + b" in code else 0.0,
        available_ram_mb=8192,
        os_cpu_count=4,
    )

    assert len(seen_payloads) >= len(specs)
    system_prompts = {
        next(
            (str(m.get("content", "")) for m in p.get("messages", []) if m.get("role") == "system"),
            "",
        )
        for p in seen_payloads
    }
    assert len(system_prompts) == len(specs)
    # Zero-history isolation: each call contains only system + current user message.
    for payload in seen_payloads:
        roles = [m.get("role") for m in payload.get("messages", [])]
        assert roles == ["system", "user"]

    assert result.winner_branch_id == specs[0].branch_id
    assert "def add(a, b):" in result.winning_code
    assert "def add(a, b):" in result.winning_patch
    assert result.steps_saved > 0

    ephemeral_spec = build_ephemeral_branch_spec(
        specs[0],
        "Implement add(a, b)",
        1,
        (),
    )
    assert ephemeral_spec.cartridge.specialty
    assert isinstance(ephemeral_spec.cartridge.evolved_scars, tuple)
    assert ephemeral_spec.context_slice


def test_input_validation_rejects_invalid_arguments() -> None:
    with pytest.raises(ValueError):
        run_tot_evalue_coding_race("")

    with pytest.raises(ValueError):
        run_tot_evalue_coding_race("   ")

    with pytest.raises(ValueError):
        run_tot_evalue_coding_race("Valid task", num_branches=0)

    with pytest.raises(ValueError):
        run_tot_evalue_coding_race("Valid task", num_branches=-2)

    with pytest.raises(ValueError):
        RaceConfig(prune_threshold=1.0)

    with pytest.raises(ValueError):
        RaceConfig(bet_fraction=0.0)

    with pytest.raises(ValueError):
        RaceConfig(bet_fraction=1.0)

    with pytest.raises(ValueError):
        RaceConfig(max_steps=0)


@pytest.mark.parametrize(
    "provider_response",
    [
        {
            "error": {"message": "upstream failure"},
            "usage": {"prompt_tokens": 5000, "completion_tokens": 1000},
        },
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({"error": "failed"}),
                    }
                }
            ],
            "usage": {"prompt_tokens": 5000, "completion_tokens": 1000},
        },
    ],
    ids=["missing_choices_error", "choices_json_error"],
)
def test_failed_provider_responses_commit_incurred_budget_and_exclude_from_savings(
    tmp_path: Path,
    provider_response: dict[str, Any],
) -> None:
    scope_key = "race_failed_provider_scope"
    ledger = BudgetLedger(tmp_path / "budget.db", seed_default_caps=False)
    try:
        ledger.set_cap(scope_key, 10.0)
        specs = build_strategy_specs(num_branches=2, max_steps=4, estimated_step_cost_usd=0.01)

        def squad_client_fn(_payload: dict[str, Any]) -> dict[str, Any]:
            return provider_response

        result = run_tot_evalue_coding_race(
            "Implement f(x)",
            branch_specs=specs,
            config=RaceConfig(
                max_steps=4,
                estimated_step_cost_usd=0.01,
                budget_scope_key=scope_key,
                use_ruff=False,
                use_jev=False,
                provenance="synthetic_test",
            ),
            branch_runner=None,
            squad_client_fn=squad_client_fn,
            budget_ledger=ledger,
            available_ram_mb=8192,
            os_cpu_count=4,
        )

        snap = ledger.snapshot(scope_key)
        assert result.total_cost_usd > 0.0
        assert snap.spent_usd > 0.0
        assert result.steps_saved == max(
            0, result.total_steps_budgeted - result.total_steps_executed
        )
        assert result.steps_saved < result.total_steps_budgeted
        assert result.winner_branch_id is None
        assert result.decision_effect["claimed_state"] == "INVOKED"
        assert result.decision_effect["behavioral_delta"]["changed"] is False

        for branch in result.branches:
            assert branch.steps_executed >= 1
            assert branch.steps_failed >= 1
            assert branch.failed_cost_usd > 0.0
            assert branch.tokens_in > 0
    finally:
        ledger.close()


def test_empty_error_and_invalid_python_candidates_are_ineligible(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    specs = [
        BranchStrategySpec(
            branch_id="branch_empty",
            strategy_name="empty_output",
            system_prompt="Return empty code.",
            max_steps=2,
            estimated_step_cost_usd=0.01,
        ),
        BranchStrategySpec(
            branch_id="branch_error",
            strategy_name="explicit_error",
            system_prompt="Return explicit error.",
            max_steps=2,
            estimated_step_cost_usd=0.01,
        ),
        BranchStrategySpec(
            branch_id="branch_invalid_py",
            strategy_name="invalid_python",
            system_prompt="Return invalid Python.",
            max_steps=2,
            estimated_step_cost_usd=0.01,
        ),
    ]

    def branch_runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: Sequence[VerificationCheckpoint],
    ) -> BranchStepOutput:
        if spec.branch_id == "branch_empty":
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code="",
                cost_usd=0.01,
            )
        if spec.branch_id == "branch_error":
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code="def ok(): return 1",
                error="explicit branch error",
                cost_usd=0.01,
            )
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code="def broken(:\n",
            cost_usd=0.01,
        )

    result = run_tot_evalue_coding_race(
        "Ineligible candidates race",
        branch_specs=specs,
        config=RaceConfig(
            max_steps=2,
            use_ruff=False,
            use_jev=False,
            provenance="live_execution",
            ops_dir=str(ops_dir),
            repo_root=str(tmp_path),
        ),
        branch_runner=branch_runner,
    )

    assert result.winner_branch_id is None
    assert result.winning_checkpoint is None
    assert result.winning_code == ""
    assert result.winning_score == 0.0
    assert result.decision_effect["claimed_state"] == "INVOKED"
    assert result.decision_effect["behavioral_delta"]["changed"] is False

    # Also verify HyperSquad `{}` empty output is ineligible.
    hs_ops_dir = tmp_path / "hs_repo" / ".ops"
    hs_specs = build_strategy_specs(num_branches=1, max_steps=2)
    hs_result = run_tot_evalue_coding_race(
        "HyperSquad empty output race",
        branch_specs=hs_specs,
        config=RaceConfig(
            max_steps=2,
            use_ruff=False,
            use_jev=False,
            provenance="live_execution",
            ops_dir=str(hs_ops_dir),
            repo_root=str(hs_ops_dir.parent),
        ),
        branch_runner=None,
        squad_client_fn=lambda _payload: {
            "choices": [{"message": {"role": "assistant", "content": "{}"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
        available_ram_mb=8192,
        os_cpu_count=4,
    )
    assert hs_result.winner_branch_id is None
    assert hs_result.winning_checkpoint is None
    assert hs_result.winning_code == ""
    assert hs_result.winning_score == 0.0
    assert hs_result.decision_effect["claimed_state"] == "INVOKED"
    assert hs_result.decision_effect["behavioral_delta"]["changed"] is False

    for ledger_dir in (ops_dir, hs_ops_dir):
        rows = _read_jsonl(ledger_dir / "capability_ledger.jsonl")
        assert rows
        for row in rows:
            assert row.get("event_type") != "effective"
            assert row.get("stage") != "effective"
            assert row.get("operational_credit") != pytest.approx(1.0)
            detail = row.get("detail")
            if isinstance(detail, Mapping):
                assert detail.get("operational_credit") != pytest.approx(1.0)


@pytest.mark.parametrize(
    ("raw_answer", "expected_score"),
    [
        ({"candidate_quality": {"expected_score": 1.6}}, 0.8),
        (
            {"candidate_quality": {"probabilities": {"0": 0.0, "1": 0.5, "2": 0.5}}},
            0.75,
        ),
    ],
    ids=["expected_score", "probabilities_distribution"],
)
def test_hosted_jev_ask_pack_contract_yields_jev_live(
    monkeypatch: pytest.MonkeyPatch,
    raw_answer: dict[str, Any],
    expected_score: float,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_ask_pack(
        state: Any,
        questions: Any,
        *,
        model: str | None = None,
    ) -> jev_adapter.JevDecision:
        assert isinstance(state, Mapping)
        assert "candidate_code" in state
        assert isinstance(questions, Sequence)
        assert any(
            isinstance(q, Mapping)
            and q.get("id") == "candidate_quality"
            and q.get("type") == "score"
            for q in questions
        )
        assert model == HOSTED_JEV_MODEL_ID
        calls.append({"state": dict(state), "model": model})
        return jev_adapter.JevDecision(
            status="ok",
            answer=raw_answer,
            requested_model=HOSTED_JEV_MODEL_ID,
            answered_model=HOSTED_JEV_MODEL_ID,
            state_digest="abc",
            latency_ms=12,
            attempts=1,
            input_tokens=120,
            output_tokens=10,
            fallback_reason=None,
            call_id="call-jev-test",
            cost_usd_est=0.00001,
        )

    monkeypatch.setattr(jev_adapter, "ask_pack", fake_ask_pack)

    spec = BranchStrategySpec(
        branch_id="b_jev",
        strategy_name="jev_live_contract",
        system_prompt="Produce clean Python code.",
    )
    cp = evaluate_checkpoint(
        "def solve(x):\n    return x + 1\n",
        spec=spec,
        step_index=1,
        step_output=BranchStepOutput(
            branch_id="b_jev",
            step_index=1,
            code="def solve(x):\n    return x + 1\n",
        ),
        config=RaceConfig(use_ruff=False, use_jev=True, provenance="synthetic_test"),
        task_prompt="Return x + 1",
    )

    assert len(calls) == 1
    assert cp.jev_backend == "jev_live"
    assert cp.jev_s1_score == pytest.approx(expected_score)
    assert cp.details["jev_model"] == HOSTED_JEV_MODEL_ID
    assert cp.details["jev_call_id"] == "call-jev-test"


def test_pruning_stops_future_execution_while_preserving_best_historical_checkpoint() -> None:
    max_steps = 8
    peak_code = "def solve(x):\n    return x * x  # peak\n"
    steady_code = "def solve(x):\n    return x + 1  # steady\n"
    degraded_code = "def solve(x)\n    degraded\n"
    specs = [
        BranchStrategySpec(
            branch_id="branch_steady",
            strategy_name="steady_good",
            system_prompt="Steady strategy.",
            max_steps=max_steps,
            estimated_step_cost_usd=0.01,
        ),
        BranchStrategySpec(
            branch_id="branch_peak",
            strategy_name="peak_then_degrade",
            system_prompt="Peak on step 1 then degrade.",
            max_steps=max_steps,
            estimated_step_cost_usd=0.01,
        ),
    ]

    def branch_runner(
        spec: BranchStrategySpec,
        step_index: int,
        history: Sequence[VerificationCheckpoint],
    ) -> BranchStepOutput:
        if spec.branch_id == "branch_steady":
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code=steady_code,
                patch_diff="steady diff",
                cost_usd=0.01,
            )
        if step_index == 1:
            return BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code=peak_code,
                patch_diff="peak diff",
                cost_usd=0.01,
            )
        return BranchStepOutput(
            branch_id=spec.branch_id,
            step_index=step_index,
            code=degraded_code,
            patch_diff="",
            cost_usd=0.01,
        )

    def unit_eval(code: str, _spec: BranchStrategySpec, _step_index: int) -> float:
        if "# peak" in code:
            return 1.0
        if "# steady" in code:
            return 0.6
        return 0.0

    def ruff_check(code: str) -> bool:
        return "# peak" in code or "# steady" in code

    def jev_score(code: str, _task_prompt: str, _ctx: dict[str, Any]) -> float:
        if "# peak" in code:
            return 1.0
        if "# steady" in code:
            return 0.7
        return 0.0

    result = run_tot_evalue_coding_race(
        "Preserve best eligible checkpoint across pruning",
        branch_specs=specs,
        config=RaceConfig(
            max_steps=max_steps,
            prune_threshold=20.0,
            bet_fraction=0.95,
            min_steps_before_prune=1,
            use_ruff=True,
            use_jev=True,
            provenance="synthetic_test",
        ),
        branch_runner=branch_runner,
        unit_test_evaluator=unit_eval,
        ruff_checker=ruff_check,
        jev_scorer=jev_score,
    )

    by_id = {b.branch_id: b for b in result.branches}
    branch_steady = by_id["branch_steady"]
    branch_peak = by_id["branch_peak"]

    assert branch_peak.status == "pruned"
    assert branch_peak.steps_executed < max_steps
    assert branch_peak.best_checkpoint is not None
    assert branch_steady.best_checkpoint is not None
    assert branch_peak.best_checkpoint.step_index == 1
    assert branch_peak.best_checkpoint.composite_score > branch_steady.best_checkpoint.composite_score
    assert result.winner_branch_id == "branch_peak"
    assert result.winning_checkpoint is not None
    assert result.winning_checkpoint.step_index == 1
    assert result.winning_code == peak_code


def test_bon_mav_cli_race_subcommand_parses_and_dispatches(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from fractalpus.commands import bon_mav_cmd

    root = argparse.ArgumentParser(prog="fractalpus")
    subparsers = root.add_subparsers(dest="command")
    bon_mav_cmd.register_parser(subparsers)

    args = root.parse_args(
        [
            "bon-mav",
            "race",
            "--task",
            "Implement binary search",
            "--strategies",
            "minimal_direct,defensive_explicit",
            "--max-steps",
            "3",
            "--prune-threshold",
            "25.0",
            "--no-jev",
            "--json",
        ]
    )
    assert args.bon_mav_subcommand == "race"
    assert args.task == "Implement binary search"
    assert args.max_steps == 3
    assert args.prune_threshold == pytest.approx(25.0)
    assert args.no_jev is True
    assert args.json_out is True

    captured: dict[str, Any] = {}

    def fake_race(
        task_prompt: str,
        *,
        branch_specs: Sequence[BranchStrategySpec] | None = None,
        config: RaceConfig | None = None,
        budget_ledger: BudgetLedger | None = None,
    ) -> CodingRaceResult:
        captured["task_prompt"] = task_prompt
        captured["branch_specs"] = list(branch_specs or [])
        captured["config"] = config
        captured["budget_ledger"] = budget_ledger
        return run_tot_evalue_coding_race(
            task_prompt,
            branch_specs=branch_specs,
            config=RaceConfig(
                prune_threshold=config.prune_threshold if config else DEFAULT_PRUNE_THRESHOLD,
                max_steps=config.max_steps if config else 3,
                use_ruff=False,
                use_jev=False,
                provenance="synthetic_test",
            ),
            branch_runner=lambda spec, step_index, _hist: BranchStepOutput(
                branch_id=spec.branch_id,
                step_index=step_index,
                code="def bsearch(xs, target):\n    return 0\n",
                patch_diff="diff",
            ),
            unit_test_evaluator=lambda _code, _spec, _step: 1.0,
        )

    monkeypatch.setattr(bon_mav_cmd, "run_tot_evalue_coding_race", fake_race)

    rc = bon_mav_cmd.cmd_bon_mav(args)
    assert rc == 0
    assert captured["task_prompt"] == "Implement binary search"
    assert [s.strategy_name for s in captured["branch_specs"]] == [
        "minimal_direct",
        "defensive_explicit",
    ]
    assert captured["config"] is not None
    assert captured["config"].use_jev is False
    payload = json.loads(capsys.readouterr().out)
    assert payload["winner_branch_id"] == captured["branch_specs"][0].branch_id

    # Invalid empty task returns exit code 2 cleanly.
    bad_args = argparse.Namespace(bon_mav_subcommand="race", task="   ")
    assert bon_mav_cmd.cmd_bon_mav(bad_args) == 2
