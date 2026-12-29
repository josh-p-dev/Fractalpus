"""Behavioral red-team tests for the F3 Meta-ACH Mutation-Guided PBT Synthesizer.

Tests are unmocked and exercise real AST mutation generation, equivalent-mutant
elimination, holdout generalization, fail-closed broken-harness rejection,
deterministic reproducibility, and live consumer wiring into ``runner``,
``theater_to_pbt_rewriter``, and ``octopus_ledger``.
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest

from fractalpus.neuro_pbt.ach_mutation_synthesizer import (
    ACHWitnessV1,
    generate_semantic_mutants,
    synthesize_ach_mutation_pbt,
    verify_ach_gauntlet,
)
from fractalpus.neuro_pbt.runner import run_ach_verified_pbt_suite
from fractalpus.neuro_pbt.theater_to_pbt_rewriter import rewrite_and_verify_with_ach
from fractalpus.octopus_ledger import read_ledger_events

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_AIRLOCK_VALIDATOR_SOURCE = '''"""Synthetic boundary validator and airlock redaction module."""

CONFIDENTIAL_TAG = "CONFIDENTIAL_MARKER"
REDACTED_MARKER = "[REDACTED_VALUE]"


def clamp_window(value: int, low: int, high: int) -> int:
    """Clamp value into the closed interval [low, high]."""
    if low > high:
        raise ValueError("low must not exceed high")
    if False:
        return True  # type: ignore[return-value]
    adjusted = value + 0
    return max(low, min(high, adjusted))


def next_budget_step(current: int, limit: int) -> int:
    """Advance a counter by one while remaining strictly below limit."""
    if current < 0:
        raise ValueError("current must be non-negative")
    if limit <= 0:
        raise ValueError("limit must be positive")
    candidate = current + 1
    if candidate > limit:
        return limit - 1
    return candidate


def is_airlock_allowed(score: int, min_score: int, is_active: bool) -> bool:
    """Fail-closed admission gate requiring active status and score threshold."""
    if not is_active:
        return False
    if score < 0 or min_score < 0:
        return False
    if score >= min_score and is_active:
        return True
    return False


def redact_confidential_text(text: str, marker: str = CONFIDENTIAL_TAG) -> str:
    """Replace occurrences of the synthetic confidential marker."""
    if not marker:
        raise ValueError("marker must be non-empty")
    if marker not in text:
        return text
    return text.replace(marker, REDACTED_MARKER)
'''


def test_real_target_module_kills_mutants_and_roundtrips_witness() -> None:
    """ACH synthesizer must kill >80% of non-equivalent mutants and emit valid witness."""
    result = synthesize_ach_mutation_pbt(
        _AIRLOCK_VALIDATOR_SOURCE,
        module_name="airlock_validator",
        contract_description="Boundary validator with fail-closed admission and redaction.",
        seed=1337,
        trials=25,
        holdout_fraction=0.3,
        min_kill_score=0.80,
    )

    assert result.passed_all_gates is True
    assert result.witness.compiles_cleanly is True
    assert result.witness.original_passed is True
    assert result.witness.rejected_reason is None
    assert result.witness.mutation_kill_score > 0.80
    assert result.filter_report.equivalent_eliminated >= 1
    assert result.witness.equivalent_eliminated == result.filter_report.equivalent_eliminated
    assert result.witness.non_equivalent_total == result.filter_report.non_equivalent_count

    killed_records = [r for r in result.witness.kill_records if r.killed]
    assert killed_records
    assert any(r.shrunk_counterexample is not None for r in killed_records)

    receipt = result.witness.shrink_receipt
    assert _SHA256_RE.match(receipt.deterministic_digest)

    rehydrated = ACHWitnessV1.from_dict(result.witness.to_dict())
    assert rehydrated == result.witness


def test_holdout_mutant_generalization_gate() -> None:
    """Training and holdout mutant sets must be disjoint and holdout must catch bugs."""
    result = synthesize_ach_mutation_pbt(
        _AIRLOCK_VALIDATOR_SOURCE,
        module_name="airlock_validator",
        contract_description="Holdout generalization verification for boundary validator.",
        seed=2025,
        trials=25,
        holdout_fraction=0.3,
        min_kill_score=0.80,
    )

    training_ids = {m.mutant_id for m in result.training_mutants}
    holdout_ids = {m.mutant_id for m in result.holdout_mutants}

    assert training_ids
    assert holdout_ids
    assert training_ids.isdisjoint(holdout_ids)
    assert all(not m.is_holdout for m in result.training_mutants)
    assert all(m.is_holdout for m in result.holdout_mutants)

    assert result.witness.holdout_total >= 1
    assert result.witness.holdout_total == len(result.holdout_mutants)
    assert result.witness.holdout_kill_score > 0.0
    assert result.witness.holdout_killed >= 1


def test_broken_harness_fails_closed_on_original() -> None:
    """A harness that fails on unmutated code must be rejected with zero kill score."""
    training, holdout = generate_semantic_mutants(
        _AIRLOCK_VALIDATOR_SOURCE,
        seed=42,
        holdout_fraction=0.3,
    )
    witness = verify_ach_gauntlet(
        _AIRLOCK_VALIDATOR_SOURCE,
        "def test_broken():\n    assert False\n",
        training,
        holdout_mutants=holdout,
        module_name="airlock_validator",
        seed=42,
        trials=10,
    )

    assert witness.compiles_cleanly is True
    assert witness.original_passed is False
    assert witness.rejected_reason == "failed_on_original"
    assert witness.mutation_kill_score == 0.0
    assert witness.holdout_kill_score == 0.0


def test_syntax_broken_harness_fails_closed_on_compile() -> None:
    """A syntactically invalid harness must fail closed with a compile_error reason."""
    training, holdout = generate_semantic_mutants(
        _AIRLOCK_VALIDATOR_SOURCE,
        seed=42,
        holdout_fraction=0.3,
    )
    witness = verify_ach_gauntlet(
        _AIRLOCK_VALIDATOR_SOURCE,
        "def broken(:\n",
        training,
        holdout_mutants=holdout,
        module_name="airlock_validator",
        seed=42,
        trials=10,
    )

    assert witness.compiles_cleanly is False
    assert witness.original_passed is False
    assert witness.rejected_reason is not None
    assert witness.rejected_reason.startswith("compile_error:")
    assert witness.mutation_kill_score == 0.0


def test_deterministic_seed_reproducibility() -> None:
    """Identical source, seed, and trials must produce identical digests and kill scores."""
    first = synthesize_ach_mutation_pbt(
        _AIRLOCK_VALIDATOR_SOURCE,
        module_name="airlock_validator",
        contract_description="Reproducibility check.",
        seed=9001,
        trials=20,
        holdout_fraction=0.3,
        min_kill_score=0.80,
    )
    second = synthesize_ach_mutation_pbt(
        _AIRLOCK_VALIDATOR_SOURCE,
        module_name="airlock_validator",
        contract_description="Reproducibility check.",
        seed=9001,
        trials=20,
        holdout_fraction=0.3,
        min_kill_score=0.80,
    )

    assert first.witness.shrink_receipt.deterministic_digest == (
        second.witness.shrink_receipt.deterministic_digest
    )
    assert first.witness.mutation_kill_score == second.witness.mutation_kill_score
    assert first.witness.holdout_kill_score == second.witness.holdout_kill_score
    assert first.witness.shrink_receipt.shrunk_counterexamples == (
        second.witness.shrink_receipt.shrunk_counterexamples
    )


def test_consumer_wiring_runner_and_rewriter_emit_live_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner and rewriter consumers must pass ACH gates and emit live_execution ledger rows."""
    ops_dir = tmp_path / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    target_path = tmp_path / "airlock_validator.py"
    target_path.write_text(_AIRLOCK_VALIDATOR_SOURCE, encoding="utf-8")

    runner_result = run_ach_verified_pbt_suite(
        target_path,
        module_name="airlock_validator",
        contract_description="Runner consumer ACH wiring test.",
        seed=42,
        trials=25,
        holdout_fraction=0.3,
        min_kill_score=0.80,
        record_telemetry=True,
    )
    assert runner_result.passed_all_gates is True
    assert runner_result.witness.mutation_kill_score > 0.80

    hollow_test_source = "def test_empty():\n    pass\n"
    rewrite_out = rewrite_and_verify_with_ach(
        hollow_test_source,
        filename="test_airlock_hollow.py",
        target_module_source=_AIRLOCK_VALIDATOR_SOURCE,
        target_module_name="airlock_validator",
        contract_description="Rewriter consumer ACH wiring test.",
        trials=25,
        seed=42,
        holdout_fraction=0.3,
        min_kill_score=0.80,
        record_telemetry=True,
    )
    assert rewrite_out["verified_non_theater"] is True
    assert rewrite_out["mutation_kill_score"] > 0.80
    assert rewrite_out["holdout_kill_score"] > 0.0
    assert rewrite_out["ach_witness"]["compiles_cleanly"] is True
    assert rewrite_out["ach_witness"]["original_passed"] is True

    events = read_ledger_events(ops_dir=ops_dir)
    assert events

    runner_events = [
        ev for ev in events if ev.get("organ_id") == "neuro_pbt.runner.ach_verified_pbt_suite"
    ]
    rewriter_events = [
        ev
        for ev in events
        if ev.get("organ_id") == "neuro_pbt.theater_to_pbt_rewriter.ach_verify"
    ]

    assert runner_events
    assert rewriter_events
    assert any(ev.get("provenance") == "live_execution" for ev in runner_events)
    assert any(ev.get("provenance") == "live_execution" for ev in rewriter_events)
