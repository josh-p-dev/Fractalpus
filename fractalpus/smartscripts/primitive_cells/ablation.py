"""Deterministic stack-descent ablation benchmark for SmartScripts.

Extracted verbatim from ``fractalpus/smartscripts/_primitives.py``.
"""

from __future__ import annotations

import random
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveTraceLedger,
    CognitiveTraceRecord,
    canonical_digest,
)

from .memo_guards import (
    IRTGuard,
    ReadSetMemoGraph,
    non_null_guard,
    range_guard,
    schema_guard,
)
from .trace_jit import GuardedTrace, SnapBailout, TraceStep

__all__ = [
    "AblationArmMetrics",
    "AblationReport",
    "_oracle_t4_compute",
    "_run_ablation_with_ledger",
    "run_stack_descent_ablation",
]


@dataclass(frozen=True)
class AblationArmMetrics:
    """Metrics for a single arm of the stack-descent ablation benchmark."""

    arm_name: str
    id_accuracy: float
    ood_accuracy: float
    id_tokens_total: int
    ood_tokens_total: int
    total_tokens: int
    id_bailout_rate: float
    ood_bailout_rate: float
    wall_clock_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AblationReport:
    """Falsification report comparing Baseline A, C2, and C3."""

    seed: int
    id_count: int
    ood_count: int
    t4_tokens_per_call: int
    baseline_a: AblationArmMetrics
    c2_guarded_jit: AblationArmMetrics
    c3_unguarded_t2: AblationArmMetrics
    c2_id_token_reduction_pct: float
    c2_vs_c3_ood_accuracy_delta: float
    c2_ood_bailout_rate: float
    c2_id_bailout_rate: float
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "id_count": self.id_count,
            "ood_count": self.ood_count,
            "t4_tokens_per_call": self.t4_tokens_per_call,
            "baseline_a": self.baseline_a.to_dict(),
            "c2_guarded_jit": self.c2_guarded_jit.to_dict(),
            "c3_unguarded_t2": self.c3_unguarded_t2.to_dict(),
            "c2_id_token_reduction_pct": self.c2_id_token_reduction_pct,
            "c2_vs_c3_ood_accuracy_delta": self.c2_vs_c3_ood_accuracy_delta,
            "c2_ood_bailout_rate": self.c2_ood_bailout_rate,
            "c2_id_bailout_rate": self.c2_id_bailout_rate,
            "passed": self.passed,
        }


def _oracle_t4_compute(state: dict[str, Any]) -> dict[str, Any]:
    kind = state.get("kind")
    if kind == "scale":
        value = state.get("value")
        factor = state.get("factor", 2)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {"result": 0, "tier": "T4", "handled": True}
        return {"result": round(value * factor, 4), "tier": "T4", "handled": True}
    if kind == "offset":
        value = state.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {"result": 0, "tier": "T4", "handled": True}
        return {"result": round(value + 100.0, 4), "tier": "T4", "handled": True}
    return {"result": -1, "tier": "T4", "handled": True}


def _run_ablation_with_ledger(
    ledger: CognitiveTraceLedger,
    *,
    seed: int,
    id_count: int,
    ood_count: int,
    t4_tokens_per_call: int,
) -> AblationReport:
    rng = random.Random(seed)

    id_cases: list[dict[str, Any]] = [
        {"case_id": f"id-{i}", "kind": "scale", "value": rng.randint(1, 50), "factor": 2}
        for i in range(id_count)
    ]
    ood_cases: list[dict[str, Any]] = []
    for i in range(ood_count):
        if i % 3 == 0:
            ood_cases.append({"case_id": f"ood-{i}", "kind": "offset", "value": rng.randint(1, 50), "factor": 2})
        elif i % 3 == 1:
            ood_cases.append({"case_id": f"ood-{i}", "kind": "scale", "value": True, "factor": 2})
        else:
            ood_cases.append({"case_id": f"ood-{i}", "kind": "scale", "value": rng.randint(500, 900), "factor": 2})

    expected_id = [_oracle_t4_compute(c)["result"] for c in id_cases]
    expected_ood = [_oracle_t4_compute(c)["result"] for c in ood_cases]

    def _fast_scale_step(state: dict[str, Any]) -> dict[str, Any]:
        out = dict(state)
        out["result"] = round(state["value"] * state["factor"], 4)
        out["tier"] = "T2"
        out["handled"] = True
        return out

    guarded_trace = GuardedTrace(
        name="scale_fast_path",
        steps=[
            TraceStep(
                name="check_and_scale",
                guards=[
                    non_null_guard("value"),
                    schema_guard("value", (int, float)),
                    range_guard("value", min_value=0, max_value=100),
                    IRTGuard(
                        name="kind_is_scale",
                        predicate=lambda s: s.get("kind") == "scale",
                        expected_description="state['kind'] == 'scale'",
                        observe_fn=lambda s: s.get("kind", "<MISSING>"),
                    ),
                ],
                action=_fast_scale_step,
            )
        ],
    )

    unguarded_trace = GuardedTrace(
        name="scale_unguarded",
        steps=[TraceStep(name="blind_scale", guards=(), action=_fast_scale_step)],
    )

    memo = ReadSetMemoGraph()
    memo.define_node(
        "scaled_result",
        read_set=("value", "factor"),
        compute_fn=lambda snap: round(snap["value"] * snap["factor"], 4),
    )

    def _fallback_t4(bailout: SnapBailout) -> dict[str, Any]:
        return _oracle_t4_compute(bailout.snapshot_state)

    t0 = time.perf_counter()
    a_id_correct = sum(
        1 for c, exp in zip(id_cases, expected_id) if _oracle_t4_compute(c)["result"] == exp
    )
    a_ood_correct = sum(
        1 for c, exp in zip(ood_cases, expected_ood) if _oracle_t4_compute(c)["result"] == exp
    )
    a_id_tokens = id_count * t4_tokens_per_call
    a_ood_tokens = ood_count * t4_tokens_per_call
    a_ms = (time.perf_counter() - t0) * 1000.0
    baseline_a = AblationArmMetrics(
        arm_name="baseline_a_all_t4",
        id_accuracy=a_id_correct / max(id_count, 1),
        ood_accuracy=a_ood_correct / max(ood_count, 1),
        id_tokens_total=a_id_tokens,
        ood_tokens_total=a_ood_tokens,
        total_tokens=a_id_tokens + a_ood_tokens,
        id_bailout_rate=0.0,
        ood_bailout_rate=0.0,
        wall_clock_ms=a_ms,
    )

    t0 = time.perf_counter()
    c2_id_correct = 0
    c2_ood_correct = 0
    c2_id_tokens = 0
    c2_ood_tokens = 0
    c2_id_bailouts = 0
    c2_ood_bailouts = 0

    for c, exp in zip(id_cases, expected_id):
        res = guarded_trace.execute(c, fallback_t4=_fallback_t4, fallback_tokens=t4_tokens_per_call)
        if res.guard_result == "bailout":
            c2_id_bailouts += 1
        else:
            memo.set_input("value", c["value"])
            memo.set_input("factor", c["factor"])
            res_val = memo.get("scaled_result")
            trace_val = res.final_state.get("result")
            is_correct = trace_val == exp and res_val == exp
            if is_correct:
                c2_id_correct += 1
            c2_id_tokens += res.tokens_used
            ledger.record_safely(
                CognitiveTraceRecord(
                    trace_signature_hash=guarded_trace.trace_signature_hash,
                    tier="T2",
                    perception_input_hash=canonical_digest(c),
                    perception_diff_bytes=len(str(c).encode("utf-8")),
                    read_set_keys=("value", "factor"),
                    binding_classification=BindingClassification(
                        constants=["factor"],
                        inputs=["value"],
                        transforms=["scale_fast_path"],
                        residual_llm_slots=0,
                    ),
                    guard_result=res.guard_result,
                    tokens_in=res.tokens_used,
                    tokens_out=0,
                    wall_clock_ms=res.wall_clock_ms,
                    outcome_verified=is_correct,
                )
            )
            continue
        c2_id_tokens += res.tokens_used
        is_bailout_correct = res.final_state.get("result") == exp
        if is_bailout_correct:
            c2_id_correct += 1
        ledger.record_safely(
            CognitiveTraceRecord(
                trace_signature_hash=guarded_trace.trace_signature_hash,
                tier="T4",
                perception_input_hash=canonical_digest(c),
                perception_diff_bytes=len(str(c).encode("utf-8")),
                read_set_keys=("value", "factor"),
                binding_classification=BindingClassification(
                    constants=["factor"],
                    inputs=["value"],
                    transforms=["scale_fast_path"],
                    residual_llm_slots=1,
                ),
                guard_result=res.guard_result,
                bailout_reason=(res.bailout.guard_name if res.bailout else None),
                tokens_in=res.tokens_used,
                tokens_out=0,
                wall_clock_ms=res.wall_clock_ms,
                outcome_verified=is_bailout_correct,
            )
        )

    for c, exp in zip(ood_cases, expected_ood):
        res = guarded_trace.execute(c, fallback_t4=_fallback_t4, fallback_tokens=t4_tokens_per_call)
        if res.guard_result == "bailout":
            c2_ood_bailouts += 1
        c2_ood_tokens += res.tokens_used
        if res.final_state.get("result") == exp:
            c2_ood_correct += 1
        ledger.record_safely(
            CognitiveTraceRecord(
                trace_signature_hash=guarded_trace.trace_signature_hash,
                tier="T4" if res.guard_result == "bailout" else "T2",
                perception_input_hash=canonical_digest(c),
                perception_diff_bytes=len(str(c).encode("utf-8")),
                read_set_keys=("value", "factor"),
                binding_classification=BindingClassification(
                    constants=["factor"],
                    inputs=["value"],
                    transforms=["scale_fast_path"],
                    residual_llm_slots=1 if res.guard_result == "bailout" else 0,
                ),
                guard_result=res.guard_result,
                bailout_reason=(res.bailout.guard_name if res.bailout else None),
                tokens_in=res.tokens_used,
                tokens_out=0,
                wall_clock_ms=res.wall_clock_ms,
                outcome_verified=(res.final_state.get("result") == exp),
            )
        )

    c2_ms = (time.perf_counter() - t0) * 1000.0
    c2_id_bailout_rate = c2_id_bailouts / max(id_count, 1)
    c2_ood_bailout_rate = c2_ood_bailouts / max(ood_count, 1)
    c2_metrics = AblationArmMetrics(
        arm_name="c2_guarded_jit_salsa",
        id_accuracy=c2_id_correct / max(id_count, 1),
        ood_accuracy=c2_ood_correct / max(ood_count, 1),
        id_tokens_total=c2_id_tokens,
        ood_tokens_total=c2_ood_tokens,
        total_tokens=c2_id_tokens + c2_ood_tokens,
        id_bailout_rate=c2_id_bailout_rate,
        ood_bailout_rate=c2_ood_bailout_rate,
        wall_clock_ms=c2_ms,
    )

    t0 = time.perf_counter()
    c3_id_correct = 0
    c3_ood_correct = 0
    for c, exp in zip(id_cases, expected_id):
        res = unguarded_trace.execute(c)
        if res.final_state.get("result") == exp:
            c3_id_correct += 1
    for c, exp in zip(ood_cases, expected_ood):
        res = unguarded_trace.execute(c)
        if res.final_state.get("result") == exp:
            c3_ood_correct += 1
    c3_ms = (time.perf_counter() - t0) * 1000.0
    c3_metrics = AblationArmMetrics(
        arm_name="c3_unguarded_t2",
        id_accuracy=c3_id_correct / max(id_count, 1),
        ood_accuracy=c3_ood_correct / max(ood_count, 1),
        id_tokens_total=0,
        ood_tokens_total=0,
        total_tokens=0,
        id_bailout_rate=0.0,
        ood_bailout_rate=0.0,
        wall_clock_ms=c3_ms,
    )

    c2_id_token_reduction_pct = (
        ((baseline_a.id_tokens_total - c2_metrics.id_tokens_total) / baseline_a.id_tokens_total) * 100.0
        if baseline_a.id_tokens_total > 0
        else 0.0
    )
    c2_vs_c3_ood_accuracy_delta = c2_metrics.ood_accuracy - c3_metrics.ood_accuracy

    passed = (
        c2_id_token_reduction_pct >= 50.0
        and c2_vs_c3_ood_accuracy_delta >= 0.15
        and c2_ood_bailout_rate > 0.0
        and c2_id_bailout_rate < 0.10
    )

    return AblationReport(
        seed=seed,
        id_count=id_count,
        ood_count=ood_count,
        t4_tokens_per_call=t4_tokens_per_call,
        baseline_a=baseline_a,
        c2_guarded_jit=c2_metrics,
        c3_unguarded_t2=c3_metrics,
        c2_id_token_reduction_pct=c2_id_token_reduction_pct,
        c2_vs_c3_ood_accuracy_delta=c2_vs_c3_ood_accuracy_delta,
        c2_ood_bailout_rate=c2_ood_bailout_rate,
        c2_id_bailout_rate=c2_id_bailout_rate,
        passed=passed,
    )


def run_stack_descent_ablation(
    *,
    ledger_path: str | Path | None = None,
    seed: int = 42,
    id_count: int = 40,
    ood_count: int = 20,
    t4_tokens_per_call: int = 1000,
) -> AblationReport:
    """Run the deterministic stack-descent falsification benchmark."""
    if ledger_path is None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = CognitiveTraceLedger(Path(tmpdir) / "ablation_ledger.jsonl")
            return _run_ablation_with_ledger(
                ledger,
                seed=seed,
                id_count=id_count,
                ood_count=ood_count,
                t4_tokens_per_call=t4_tokens_per_call,
            )

    ledger = CognitiveTraceLedger(Path(ledger_path))
    return _run_ablation_with_ledger(
        ledger,
        seed=seed,
        id_count=id_count,
        ood_count=ood_count,
        t4_tokens_per_call=t4_tokens_per_call,
    )
