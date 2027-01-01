"""Behavioral tests for the Context Economy Regression Crucible (GA-1 #9068)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.memory_cells.context_economy_regression_crucible import (
    ContextEconomyReceipt,
    ContextEconomyScenario,
    build_default_scenarios,
    run_context_economy_crucible,
)
from fractalpus.memory_cells.context_relevance_scorer import (
    ContextCandidate,
    evaluate_context_economy,
)

FIXED_NOW_TS = 1_760_000_000.0


def test_default_scenarios_pass_with_positive_metrics() -> None:
    receipt = run_context_economy_crucible(now_ts=FIXED_NOW_TS)
    assert isinstance(receipt, ContextEconomyReceipt)
    assert receipt.passed is True
    assert receipt.scenario_count == len(build_default_scenarios())
    assert receipt.passed_count == receipt.scenario_count
    assert receipt.failed_count == 0
    assert receipt.aggregate_savings_ratio >= 0.2
    assert receipt.aggregate_precision >= 0.6
    assert receipt.aggregate_recall >= 0.5
    assert receipt.total_selected_tokens < receipt.total_naive_tokens
    assert receipt.failure_reasons == ()


def test_determinism_with_fixed_now_ts() -> None:
    first = run_context_economy_crucible(now_ts=FIXED_NOW_TS)
    second = run_context_economy_crucible(now_ts=FIXED_NOW_TS)
    assert first.to_dict() == second.to_dict()
    assert first.to_json() == second.to_json()


def test_fail_closed_on_savings_regression() -> None:
    receipt = run_context_economy_crucible(
        min_savings_ratio=0.99,
        now_ts=FIXED_NOW_TS,
    )
    assert receipt.passed is False
    assert any("aggregate_savings_ratio_below_floor" in r for r in receipt.failure_reasons)


def test_fail_closed_on_precision_regression() -> None:
    scenario = ContextEconomyScenario(
        scenario_id="precision_fail",
        role="builder",
        query="alpha beta",
        budget_tokens=200,
        min_savings_ratio=0.0,
        min_precision=0.9,
        min_recall=0.0,
        expected_relevant_ids=frozenset({"item_expected"}),
        candidates=(
            ContextCandidate(
                item_id="item_expected",
                text="alpha beta expected item for builder",
                roles=("builder",),
                priority="high",
            ),
            ContextCandidate(
                item_id="item_noise_1",
                text="alpha beta extra unexpected item one for builder",
                roles=("builder",),
                priority="normal",
            ),
            ContextCandidate(
                item_id="item_noise_2",
                text="alpha beta extra unexpected item two for builder",
                roles=("builder",),
                priority="normal",
            ),
        ),
    )
    receipt = run_context_economy_crucible(
        [scenario],
        min_savings_ratio=0.0,
        min_precision=0.9,
        min_recall=0.0,
        now_ts=FIXED_NOW_TS,
    )
    assert receipt.passed is False
    assert receipt.failed_count == 1
    assert any("precision_below_floor" in r for r in receipt.failure_reasons)


def test_fail_closed_on_recall_regression() -> None:
    scenario = ContextEconomyScenario(
        scenario_id="recall_fail",
        role="verifier",
        query="safety invariant receipt",
        budget_tokens=1,
        min_savings_ratio=0.0,
        min_precision=0.0,
        min_recall=0.8,
        expected_relevant_ids=frozenset({"exempt_safety"}),
        candidates=(
            ContextCandidate(
                item_id="exempt_safety",
                text="Safety invariant: always emit deterministic regression receipt.",
                roles=("all",),
                priority="safety",
                pin_tier="safety",
            ),
        ),
    )
    receipt = run_context_economy_crucible(
        [scenario],
        min_savings_ratio=0.0,
        min_precision=0.0,
        min_recall=0.8,
        now_ts=FIXED_NOW_TS,
    )
    assert receipt.passed is False
    assert receipt.failed_count == 1
    assert receipt.scenarios[0].missing_expected_ids == ("exempt_safety",)
    assert any("recall_below_floor" in r for r in receipt.failure_reasons)


def test_fail_closed_on_empty_scenarios() -> None:
    receipt = run_context_economy_crucible([], now_ts=FIXED_NOW_TS)
    assert receipt.passed is False
    assert receipt.scenario_count == 0
    assert receipt.failure_reasons == ("no_scenarios",)


def test_duplicates_dropped_and_exempt_items_preserved() -> None:
    receipt = run_context_economy_crucible(now_ts=FIXED_NOW_TS)
    by_id = {s.scenario_id: s for s in receipt.scenarios}

    assert by_id["l0_governance_pulse"].duplicate_dropped_count == 1
    assert "safety_invariant_0" in by_id["l0_governance_pulse"].selected_ids

    assert by_id["l1_l2_wave_handoff"].duplicate_dropped_count == 1
    assert "safety_hedge_1" in by_id["l1_l2_wave_handoff"].selected_ids

    assert by_id["verifier_skeptic_gate"].off_role_excluded_count >= 1
    assert "exempt_invariant_2" in by_id["verifier_skeptic_gate"].selected_ids


def test_receipt_serialization_and_utf8_without_bom(tmp_path: Path) -> None:
    receipt = run_context_economy_crucible(now_ts=FIXED_NOW_TS)
    out_path = tmp_path / "context_economy_receipt.json"
    written = receipt.write_receipt_json(out_path)
    assert written == out_path

    raw_bytes = out_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")

    parsed = json.loads(raw_bytes.decode("utf-8"))
    assert parsed == receipt.to_dict()
    assert parsed["passed"] is True


def test_evaluate_context_economy_helper_without_circular_import() -> None:
    receipt = evaluate_context_economy(now_ts=FIXED_NOW_TS)
    assert receipt.passed is True
    assert receipt.scenario_count == len(build_default_scenarios())
