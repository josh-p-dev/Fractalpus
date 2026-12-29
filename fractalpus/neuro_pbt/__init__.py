"""Neuro-Symbolic Property-Based Testing (PBT) Invariant Synthesizer & Runner."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from fractalpus.octopus_ledger import record_organ_activation
from fractalpus.neuro_pbt.ach_mutation_synthesizer import (
    ACHSynthesisResult,
    ACHWitnessV1,
    EquivalentMutantFilterReport,
    MutantKillRecord,
    SCHEMA_VERSION as ACH_SCHEMA_VERSION,
    SemanticMutant,
    ShrinkReceiptV1,
    eliminate_equivalent_mutants,
    generate_semantic_mutants,
    synthesize_ach_mutation_pbt,
    verify_ach_gauntlet,
)
from fractalpus.neuro_pbt.counterexample_shrinker import (
    PGSShrinkResult,
    ShrinkBudget,
    ShrinkMetric,
    compute_shrink_metric,
    pgs_shrink,
    pgs_shrink_python_ast,
)
from fractalpus.neuro_pbt.runner import (
    Counterexample,
    PBTReport,
    ShrinkResult,
    SpecRunResult,
    generate_value,
    run_ach_verified_pbt_suite,
    run_firewalled_pbt_suite,
    run_pbt_suite,
    shrink_counterexample,
    shrink_value,
)
from fractalpus.neuro_pbt.synthesizer import (
    FunctionProfile,
    InvariantSpec,
    SynthesisResult,
    parse_module_functions,
    render_pbt_harness,
    synthesize_invariants,
)
from fractalpus.neuro_pbt.theater_to_pbt_rewriter import (
    PBTRewriteResult,
    TheaterAuditReport,
    TheaterFinding,
    detect_tdd_theater,
    rewrite_and_verify_with_ach,
    rewrite_test_source,
    rewrite_theater_test,
)

__all__ = [
    "ACH_SCHEMA_VERSION",
    "ACHSynthesisResult",
    "ACHWitnessV1",
    "Counterexample",
    "EquivalentMutantFilterReport",
    "FunctionProfile",
    "InvariantSpec",
    "MutantKillRecord",
    "PBTReport",
    "PBTRewriteResult",
    "PGSShrinkResult",
    "SemanticMutant",
    "ShrinkBudget",
    "ShrinkMetric",
    "ShrinkReceiptV1",
    "ShrinkResult",
    "SpecRunResult",
    "SynthesisResult",
    "TheaterAuditReport",
    "TheaterFinding",
    "compute_shrink_metric",
    "detect_tdd_theater",
    "eliminate_equivalent_mutants",
    "generate_semantic_mutants",
    "generate_value",
    "parse_module_functions",
    "pgs_shrink",
    "pgs_shrink_python_ast",
    "render_pbt_harness",
    "rewrite_and_verify_with_ach",
    "rewrite_test_source",
    "rewrite_theater_test",
    "run_ach_verified_pbt_suite",
    "run_firewalled_pbt_suite",
    "run_pbt_suite",
    "shrink_counterexample",
    "shrink_value",
    "synthesize_ach_mutation_pbt",
    "synthesize_invariants",
    "verify_ach_gauntlet",
]


@contextmanager
def _pbt_decision(producer: str, event: str, consumer: Callable[..., Any]) -> Iterator[dict[str, Any]]:
    """Credit only a completed suite plan or a checked subprocess verdict."""
    delta: dict[str, Any] = {}
    completed = False
    try:
        yield delta
        completed = True
    finally:
        effective = completed and delta.get("before") != delta.get("after")
        record_organ_activation(
            producer,
            phase="pre_tool_use",
            invoked=True,
            effective=effective,
            provenance="live_execution",
            detail={"surface": "pre_tool_use", "event": event},
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": producer,
                "identified_consumer": f"{consumer.__module__}.{consumer.__qualname__}",
                "activation_mechanism": "pre_tool_use",
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "crashed": not completed,
                "behavioral_delta": delta if effective else {},
            },
        )


def _bind_suite(
    profiles: Sequence[FunctionProfile], specs: Sequence[InvariantSpec]
) -> tuple[InvariantSpec, ...]:
    """Check that the plan handed to runners and harnesses binds to the parsed module."""
    targets = {profile.name for profile in profiles}
    for spec in specs:
        if not spec.target_functions or not targets.issuperset(spec.target_functions):
            raise ValueError(f"Unbound invariant: {spec.name}")
    return tuple(specs)


def _verify_firewall_verdict(
    report: PBTReport, *, score: float | None, trials: int, seed: int
) -> None:
    """Reject a verdict inconsistent with the request or the individual trials."""
    passed = sum(result.passed for result in report.results)
    if (
        report.seed != seed
        or report.trials != trials
        or report.total != len(report.results)
        or report.passed != passed
        or report.failed != report.total - passed
        or report.failed != len(report.counterexamples)
        or score != float(report.ok)
        or any(
            result.passed != (result.counterexample is None)
            or (result.trials_run != trials if result.passed else not 0 < result.trials_run <= trials)
            for result in report.results
        )
    ):
        raise ValueError("inconsistent firewall verdict")
