"""Reflective trace harvesting, Jev-assisted mutation reflection, and fail-closed firewall.

Pure Python 3.10+ stdlib implementation that integrates with canonical SSOT helpers:
- Hosted Jev pricing: ``fractalpus.budget.ledger.estimate_hosted_jev_cost_usd``
- Hosted Jev adapter: ``fractalpus.jev_adapter.ask_pack``
- Immutable safety rails: ``fractalpus.rsi.immutable_rails``
- Atomic JSONL/hashing helpers: ``fractalpus.rsi._io``
- Anti-theater static scan: ``scripts.anti_theater_guard`` (imported via ``importlib``)
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import importlib
import json
import math
import os
from pathlib import Path
import posixpath
from typing import Any

from fractalpus.budget.ledger import estimate_hosted_jev_cost_usd
from fractalpus.jev_adapter import ask_pack
from fractalpus.rsi._io import (
    read_jsonl_safe,
    sha256_bytes,
    sha256_canonical_json,
    utc_now_iso,
)
from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_diff_immutable,
)

SCHEMA_VERSION = "fractalpus.rsi.pareto_evolver.v1"
VALID_ARTIFACT_KINDS: tuple[str, ...] = (
    "pcp_overlay",
    "prompt_cell",
    "smartscript_param",
)
DEFAULT_MAX_CHAR_BUDGET = 8192

_CALLER_SCOPE = "fractalpus.rsi.pareto_evolver"
_RSI_ORGAN_ID = "fractalpus.rsi.pareto_evolver"
_RSI_SURFACE = "stop"
_RSI_EVENT = "rsi.pareto_evolver.proposal_evaluated"
_RSI_CONSUMER_ID = "fractalpus.arena.gepa_evolve_loop_consumer"


def _emit_rsi_decision_effect(
    *,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff = bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _RSI_ORGAN_ID,
        "identified_consumer": _RSI_CONSUMER_ID,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
        "surface": _RSI_SURFACE,
        "event": _RSI_EVENT,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _RSI_ORGAN_ID,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": eff,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _RSI_ORGAN_ID,
            phase=f"rsi:{_RSI_SURFACE}:{_RSI_EVENT}",
            invoked=True,
            effective=eff,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "surface": _RSI_SURFACE,
                "event": _RSI_EVENT,
                **(detail or {}),
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return None


_NON_EFFECTIVE_REFLECTION_STATUSES: frozenset[str] = frozenset(
    {
        "skipped_no_jev",
        "skipped",
        "disabled",
        "timeout",
        "unavailable",
        "missing_key",
        "error",
        "unknown",
        "degraded",
        "fallback",
    }
)


def _is_reflection_effective(result: JevReflectionResult) -> bool:
    status = (result.status or "").strip().lower()
    if status in _NON_EFFECTIVE_REFLECTION_STATUSES:
        return False
    if not (result.rationale or "").strip():
        return False
    if result.evidence_class != "live_external_receipt":
        return False
    return True


_EVAL_HARNESS_EXACT: frozenset[str] = frozenset(
    {
        "fractalpus/arena/singularity_arena.py",
        "fractalpus/arena/frontier_tasks.py",
    }
)
_REFLECTION_AXIS_CRITERIA: dict[str, str] = {
    "accuracy": "Prioritize correctness and eliminating holdout or verification failures.",
    "latency": "Reduce execution time, round trips, or step overhead.",
    "token_efficiency": "Keep prompts and actions concise to minimize token usage per step.",
    "reliability": "Improve determinism, safety, and avoidance of graveyard regressions.",
    "clarity": "Make directives clearer, more concrete, and easier to follow.",
}
_REFLECTION_ACTION_CRITERIA: dict[str, str] = {
    "tighten_constraints": "Tighten acceptance checks, boundaries, or guardrails.",
    "clarify_instructions": "Rephrase ambiguous directives into concrete actionable steps.",
    "prune_redundancy": "Remove duplicate or noisy wording without losing invariants.",
    "avoid_graveyard_pattern": "Explicitly steer away from previously rejected mutation patterns.",
}


def _normalize_rel_path(target_path: str) -> str:
    """Normalize path separators to POSIX and strip leading ``./`` segments."""
    norm = str(target_path).replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if norm and not norm.startswith("/"):
        norm = posixpath.normpath(norm)
    return "" if norm == "." else norm


def _is_eval_harness_path(rel_path: str) -> bool:
    low = rel_path.lower()
    if low == "tests" or low.startswith("tests/"):
        return True
    if low in _EVAL_HARNESS_EXACT:
        return True
    return False


def _is_privacy_protected_path(rel_path: str) -> bool:
    low = rel_path.lower()
    if low == ".ops/captures" or low.startswith(".ops/captures/"):
        return True
    base = posixpath.basename(low)
    if fnmatchcase(low, "*.gh-capture.*") or fnmatchcase(base, "*.gh-capture.*"):
        return True
    if base == ".env" or base.startswith(".env.") or fnmatchcase(low, "**/.env*"):
        return True
    return False


def _derive_deterministic_axis(bundle: TraceReflectionBundle) -> tuple[str, str]:
    """Derive a concise deterministic reflection axis and action from trace counts."""
    if bundle.failed_holdout_diagnostics:
        return (
            "accuracy",
            "Tighten acceptance checks and address the recorded holdout failure pattern.",
        )
    if bundle.graveyard_entries:
        return (
            "reliability",
            "Avoid previously rejected mutation patterns recorded in graveyard history.",
        )
    if bundle.role_outcomes:
        return (
            "token_efficiency",
            "Refine instruction conciseness to improve outcome stability per step.",
        )
    return (
        "clarity",
        "Keep directives minimal, concrete, and verifiable against execution traces.",
    )


def _extract_answer_text(answer: Any, key: str) -> str | None:
    if not isinstance(answer, Mapping):
        return None
    raw = answer.get(key)
    if raw is None and isinstance(answer.get("answers"), Mapping):
        raw = answer["answers"].get(key)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, Mapping):
        for candidate_key in ("choice", "value", "answer", "label", "text", "rationale"):
            val = raw.get(candidate_key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


@dataclass(frozen=True)
class TraceReflectionBundle:
    repo_root: str
    ops_dir: str
    cognitive_traces: tuple[dict[str, Any], ...]
    role_outcomes: tuple[dict[str, Any], ...]
    graveyard_entries: tuple[dict[str, Any], ...]
    failed_holdout_diagnostics: tuple[dict[str, Any], ...]
    trace_count: int
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "repo_root": self.repo_root,
            "ops_dir": self.ops_dir,
            "cognitive_traces": [dict(x) for x in self.cognitive_traces],
            "role_outcomes": [dict(x) for x in self.role_outcomes],
            "graveyard_entries": [dict(x) for x in self.graveyard_entries],
            "failed_holdout_diagnostics": [
                dict(x) for x in self.failed_holdout_diagnostics
            ],
            "trace_count": self.trace_count,
            "summary": self.summary,
        }


def _require_finite_float(value: Any, name: str) -> float:
    """Validate and convert ``value`` to a finite float (reject bool, NaN, Inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def pareto_dominates(
    candidate: Mapping[str, float] | Sequence[float],
    other: Mapping[str, float] | Sequence[float],
    *,
    maximize: bool | Mapping[str, bool] = True,
) -> bool:
    """Return True iff ``candidate`` Pareto-dominates ``other`` with finite checks.

    Fails closed with ``ValueError`` if objectives are empty, mismatched,
    boolean, non-numeric, NaN, or Inf.
    """
    if isinstance(candidate, Mapping) and isinstance(other, Mapping):
        cand_keys = set(candidate.keys())
        other_keys = set(other.keys())
        if not cand_keys:
            raise ValueError("objectives must not be empty")
        if cand_keys != other_keys:
            raise ValueError(
                f"objective keys mismatch: {sorted(cand_keys)!r} != {sorted(other_keys)!r}"
            )
        keys = sorted(cand_keys)
        cand_vals = [_require_finite_float(candidate[k], f"candidate[{k}]") for k in keys]
        other_vals = [_require_finite_float(other[k], f"other[{k}]") for k in keys]
        dirs = [
            bool(maximize[k]) if isinstance(maximize, Mapping) else bool(maximize)
            for k in keys
        ]
    elif isinstance(candidate, Sequence) and not isinstance(candidate, (str, bytes)) and isinstance(other, Sequence) and not isinstance(other, (str, bytes)):
        if not candidate:
            raise ValueError("objectives must not be empty")
        if len(candidate) != len(other):
            raise ValueError(
                f"objective length mismatch: {len(candidate)} != {len(other)}"
            )
        if isinstance(maximize, Mapping):
            raise ValueError("maximize mapping cannot be used with sequence objectives")
        cand_vals = [
            _require_finite_float(v, f"candidate[{i}]") for i, v in enumerate(candidate)
        ]
        other_vals = [
            _require_finite_float(v, f"other[{i}]") for i, v in enumerate(other)
        ]
        dirs = [bool(maximize)] * len(cand_vals)
    else:
        raise ValueError(
            "candidate and other must both be Mappings or both be numeric Sequences"
        )

    strictly_better = False
    for c_val, o_val, is_max in zip(cand_vals, other_vals, dirs):
        if is_max:
            if c_val < o_val:
                return False
            if c_val > o_val:
                strictly_better = True
        else:
            if c_val > o_val:
                return False
            if c_val < o_val:
                strictly_better = True
    return strictly_better


def select_pareto_frontier(
    candidates: Sequence[Mapping[str, Any]],
    *,
    objective_keys: Sequence[str],
    maximize: bool | Mapping[str, bool] = True,
    id_key: str = "id",
) -> list[dict[str, Any]]:
    """Select the non-dominated Pareto frontier with fail-closed finite guards.

    Ordering is strictly deterministic under tied or permuted inputs:
    primary sort by objective values (best-first according to ``maximize``),
    tie-broken by ``id_key`` and then canonical JSON SHA-256 digest.
    """
    keys = tuple(str(k) for k in objective_keys)
    if not keys:
        raise ValueError("objective_keys must not be empty")
    if not candidates:
        return []

    normalized: list[tuple[dict[str, float], dict[str, Any], tuple[Any, ...]]] = []
    for idx, item in enumerate(candidates):
        if not isinstance(item, Mapping):
            raise ValueError(
                f"candidate[{idx}] must be a Mapping, got {type(item).__name__}"
            )
        scores: dict[str, float] = {}
        sort_vals: list[float] = []
        for k in keys:
            if k not in item:
                raise ValueError(f"candidate[{idx}] missing objective key {k!r}")
            val = _require_finite_float(item[k], f"candidate[{idx}][{k}]")
            scores[k] = val
            is_max = bool(maximize[k]) if isinstance(maximize, Mapping) else bool(maximize)
            sort_vals.append(-val if is_max else val)
        item_copy = dict(item)
        item_id = str(item_copy.get(id_key, ""))
        digest = sha256_canonical_json(item_copy)
        sort_key = (*sort_vals, item_id, digest)
        normalized.append((scores, item_copy, sort_key))

    frontier: list[tuple[dict[str, Any], tuple[Any, ...]]] = []
    for i, (cand_scores, cand_copy, cand_sort_key) in enumerate(normalized):
        dominated = False
        for j, (other_scores, _, _) in enumerate(normalized):
            if i == j:
                continue
            if pareto_dominates(other_scores, cand_scores, maximize=maximize):
                dominated = True
                break
        if not dominated:
            frontier.append((cand_copy, cand_sort_key))

    frontier.sort(key=lambda pair: pair[1])
    return [pair[0] for pair in frontier]


def _finite_non_negative_float(value: Any, *, default: float = 0.0) -> float:
    """Return ``float(value)`` if non-bool, finite, and ``>= 0.0``; else ``default``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    out = float(value)
    if not math.isfinite(out) or out < 0.0:
        return default
    return out


def _non_negative_int_or_none(value: Any) -> int | None:
    """Return ``int(value)`` if non-bool non-negative int/integral finite float; else ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer() or value < 0.0:
            return None
        return int(value)
    return None


def _validate_max_char_budget(max_char_budget: int) -> int:
    if (
        isinstance(max_char_budget, bool)
        or not isinstance(max_char_budget, int)
        or max_char_budget < 0
    ):
        raise ValueError(
            f"max_char_budget must be a non-negative integer, got {max_char_budget!r}"
        )
    return max_char_budget


@dataclass(frozen=True)
class JevReflectionResult:
    evidence_class: str
    call_id: str | None
    model: str | None
    status: str
    input_tokens: int | None
    output_tokens: int | None
    est_cost_usd: float | None
    latency_ms: float
    rationale: str
    recommended_axis: str
    recommended_action: str
    raw_answer: Any = None
    fallback_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "latency_ms",
            _require_finite_float(self.latency_ms, "latency_ms"),
        )
        if self.est_cost_usd is not None:
            object.__setattr__(
                self,
                "est_cost_usd",
                _require_finite_float(self.est_cost_usd, "est_cost_usd"),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "evidence_class": self.evidence_class,
            "call_id": self.call_id,
            "model": self.model,
            "status": self.status,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "est_cost_usd": self.est_cost_usd,
            "latency_ms": self.latency_ms,
            "rationale": self.rationale,
            "recommended_axis": self.recommended_axis,
            "recommended_action": self.recommended_action,
            "raw_answer": self.raw_answer,
            "fallback_reason": self.fallback_reason,
        }


@dataclass(frozen=True)
class FirewallCheckResult:
    allowed: bool
    target_path: str
    violations: tuple[str, ...]
    rail_blocked: bool
    privacy_blocked: bool
    eval_harness_blocked: bool
    anti_theater_blocked: bool
    char_budget_exceeded: bool
    duplicate_rejected: bool
    patch_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "allowed": self.allowed,
            "target_path": self.target_path,
            "violations": list(self.violations),
            "rail_blocked": self.rail_blocked,
            "privacy_blocked": self.privacy_blocked,
            "eval_harness_blocked": self.eval_harness_blocked,
            "anti_theater_blocked": self.anti_theater_blocked,
            "char_budget_exceeded": self.char_budget_exceeded,
            "duplicate_rejected": self.duplicate_rejected,
            "patch_sha256": self.patch_sha256,
        }


@dataclass(frozen=True)
class MutationProposalRecord:
    proposal_id: str
    artifact_kind: str
    target_path: str
    parent_id: str | None
    before_text: str
    after_text: str
    patch_sha256: str
    char_budget_delta: int
    rationale: str
    reflection: JevReflectionResult
    firewall: FirewallCheckResult
    created_utc: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "proposal_id": self.proposal_id,
            "artifact_kind": self.artifact_kind,
            "target_path": self.target_path,
            "parent_id": self.parent_id,
            "before_text": self.before_text,
            "after_text": self.after_text,
            "patch_sha256": self.patch_sha256,
            "char_budget_delta": self.char_budget_delta,
            "rationale": self.rationale,
            "reflection": self.reflection.to_dict(),
            "firewall": self.firewall.to_dict(),
            "created_utc": self.created_utc,
            "metadata": dict(self.metadata),
        }


def harvest_execution_traces(
    repo_root: Path | str,
    *,
    ops_dir: Path | str | None = None,
    failed_holdout_diagnostics: Sequence[Mapping[str, Any]] = (),
    max_tail_bytes: int = 262144,
) -> TraceReflectionBundle:
    """Harvest cognitive traces, role outcomes, graveyard entries, and holdout diagnostics."""
    if (
        isinstance(max_tail_bytes, bool)
        or not isinstance(max_tail_bytes, int)
        or max_tail_bytes < 0
    ):
        raise ValueError(
            f"max_tail_bytes must be a non-negative integer, got {max_tail_bytes!r}"
        )
    resolved_root = Path(repo_root).resolve()
    resolved_ops = (
        Path(ops_dir).resolve() if ops_dir is not None else (resolved_root / ".ops")
    )

    cognitive: list[dict[str, Any]] = []
    if resolved_ops.is_dir():
        for trace_file in sorted(resolved_ops.glob("cognitive_traces*.jsonl")):
            if trace_file.is_file():
                cognitive.extend(
                    read_jsonl_safe(trace_file, tail_bytes=max_tail_bytes)
                )

    role_outcomes = read_jsonl_safe(
        resolved_ops / "role_outcomes.jsonl", tail_bytes=max_tail_bytes
    )
    graveyard_entries = read_jsonl_safe(
        resolved_ops / "graveyard.jsonl", tail_bytes=max_tail_bytes
    )
    diagnostics = tuple(dict(item) for item in failed_holdout_diagnostics)

    cognitive_t = tuple(cognitive)
    role_t = tuple(role_outcomes)
    graveyard_t = tuple(graveyard_entries)
    total = len(cognitive_t) + len(role_t) + len(graveyard_t) + len(diagnostics)

    summary = (
        f"Harvested {total} records from {resolved_ops.name}: "
        f"cognitive_traces={len(cognitive_t)}, "
        f"role_outcomes={len(role_t)}, "
        f"graveyard_entries={len(graveyard_t)}, "
        f"failed_holdout_diagnostics={len(diagnostics)}."
    )
    bundle = TraceReflectionBundle(
        repo_root=str(resolved_root),
        ops_dir=str(resolved_ops),
        cognitive_traces=cognitive_t,
        role_outcomes=role_t,
        graveyard_entries=graveyard_t,
        failed_holdout_diagnostics=diagnostics,
        trace_count=total,
        summary=summary,
    )
    receipt_digest = sha256_canonical_json(
        {
            "ops_dir": str(resolved_ops),
            "trace_count": total,
            "cognitive": len(cognitive_t),
            "role_outcomes": len(role_t),
            "graveyard": len(graveyard_t),
            "diagnostics": len(diagnostics),
        }
    )
    _emit_rsi_decision_effect(
        activation_mechanism="pareto_evolver.harvest_execution_traces",
        before=f"harvest:{resolved_ops.name}:pending",
        after=(
            f"bundle:records={total}:cognitive={len(cognitive_t)}"
            f":role_outcomes={len(role_t)}:graveyard={len(graveyard_t)}"
            f":diagnostics={len(diagnostics)}"
        ),
        receipt_id=f"harvest-{receipt_digest[:16]}",
        effective=bool(bundle.trace_count > 0),
        crashed=False,
        ops_dir=resolved_ops,
        detail={
            "operation": "harvest_execution_traces",
            "trace_count": total,
            "cognitive_trace_count": len(cognitive_t),
            "role_outcome_count": len(role_t),
            "graveyard_count": len(graveyard_t),
            "diagnostic_count": len(diagnostics),
        },
    )
    return bundle


def reflect_with_jev(
    bundle: TraceReflectionBundle,
    *,
    artifact_kind: str = "prompt_cell",
    target_path: str = "",
    parent_rationale: str = "",
    live_jev: bool = True,
    no_jev: bool = False,
    ops_dir: Path | str | None = None,
    receipt_ledger_path: Path | str | None = None,
    timeout_s: float = 5.0,
) -> JevReflectionResult:
    """Reflect on harvested traces via hosted Jev API with strict receipt honesty."""
    timeout_s = _require_finite_float(timeout_s, "timeout_s")
    if timeout_s <= 0.0:
        raise ValueError(f"timeout_s must be positive and finite, got {timeout_s!r}")
    default_axis, default_action = _derive_deterministic_axis(bundle)
    eff_ops_dir = ops_dir if ops_dir is not None else bundle.ops_dir

    def _finalize_reflection(result: JevReflectionResult) -> JevReflectionResult:
        eff = _is_reflection_effective(result)
        crashed = (result.status or "").strip().lower() == "error"
        receipt_id = (
            result.call_id
            if result.call_id
            else f"refl-{sha256_canonical_json({'status': result.status, 'axis': result.recommended_axis, 'action': result.recommended_action, 'trace_count': bundle.trace_count, 'target_path': _normalize_rel_path(target_path)})[:16]}"
        )
        _emit_rsi_decision_effect(
            activation_mechanism="pareto_evolver.reflect_with_jev",
            before=f"traces={bundle.trace_count}:artifact_kind={artifact_kind}:pending",
            after=(
                f"status={result.status}:evidence={result.evidence_class}"
                f":axis={result.recommended_axis}:action={result.recommended_action}"
            ),
            receipt_id=receipt_id,
            effective=eff,
            crashed=crashed,
            ops_dir=eff_ops_dir,
            detail={
                "operation": "reflect_with_jev",
                "artifact_kind": artifact_kind,
                "target_path": _normalize_rel_path(target_path),
                "trace_count": bundle.trace_count,
                "reflection_status": result.status,
                "evidence_class": result.evidence_class,
                "recommended_axis": result.recommended_axis,
                "recommended_action": result.recommended_action,
                "call_id": result.call_id,
            },
        )
        return result

    if not live_jev or no_jev:
        rationale = (
            f"Deterministic reflection (Jev skipped): {bundle.summary} "
            f"Axis={default_axis}."
        )
        return _finalize_reflection(
            JevReflectionResult(
                evidence_class="deterministic_fallback",
                call_id=None,
                model=None,
                status="skipped_no_jev",
                input_tokens=None,
                output_tokens=None,
                est_cost_usd=0.0,
                latency_ms=0.0,
                rationale=rationale,
                recommended_axis=default_axis,
                recommended_action=default_action,
                raw_answer=None,
                fallback_reason="jev_disabled_by_flag",
            )
        )

    ledger = (
        Path(receipt_ledger_path)
        if receipt_ledger_path is not None
        else (Path(bundle.ops_dir) / "jev_receipts.jsonl")
    )

    state: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "artifact_kind": artifact_kind,
        "target_path": _normalize_rel_path(target_path),
        "parent_rationale": parent_rationale,
        "trace_count": bundle.trace_count,
        "trace_summary": bundle.summary,
        "cognitive_trace_sample": list(bundle.cognitive_traces[-5:]),
        "role_outcome_sample": list(bundle.role_outcomes[-5:]),
        "graveyard_sample": list(bundle.graveyard_entries[-5:]),
        "failed_holdout_diagnostics": list(bundle.failed_holdout_diagnostics[-5:]),
    }
    questions: list[dict[str, Any]] = [
        {
            "id": "recommended_axis",
            "type": "choice",
            "criteria": dict(_REFLECTION_AXIS_CRITERIA),
            "instructions": (
                "Select the highest-leverage optimization axis for the next mutation "
                "based on the execution traces and failure diagnostics."
            ),
        },
        {
            "id": "recommended_action",
            "type": "choice",
            "criteria": dict(_REFLECTION_ACTION_CRITERIA),
            "instructions": "Select the most appropriate minimal mutation action.",
        },
    ]

    try:
        decision = ask_pack(
            state,
            questions,
            emit_receipt=True,
            caller_scope=_CALLER_SCOPE,
            receipt_ledger_path=ledger,
            timeout_s=timeout_s,
        )
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        return _finalize_reflection(
            JevReflectionResult(
                evidence_class="deterministic_fallback",
                call_id=None,
                model=None,
                status="error",
                input_tokens=None,
                output_tokens=None,
                est_cost_usd=None,
                latency_ms=0.0,
                rationale=f"Deterministic fallback after Jev call error: {reason}",
                recommended_axis=default_axis,
                recommended_action=default_action,
                raw_answer=None,
                fallback_reason=reason,
            )
        )

    call_id_raw = getattr(decision, "call_id", None)
    call_id = str(call_id_raw).strip() if call_id_raw else None
    status = str(getattr(decision, "status", "unknown"))
    answered_model = getattr(decision, "answered_model", None)
    requested_model = getattr(decision, "requested_model", None)
    model = str(answered_model or requested_model) if (answered_model or requested_model) else None
    input_tokens = _non_negative_int_or_none(getattr(decision, "input_tokens", None))
    output_tokens = _non_negative_int_or_none(getattr(decision, "output_tokens", None))
    latency_ms = _finite_non_negative_float(getattr(decision, "latency_ms", 0.0), default=0.0)
    raw_answer = getattr(decision, "answer", None)

    est_cost_usd: float | None = None
    if input_tokens is not None or output_tokens is not None:
        raw_cost = estimate_hosted_jev_cost_usd(input_tokens, output_tokens)
        if (
            not isinstance(raw_cost, bool)
            and isinstance(raw_cost, (int, float))
            and math.isfinite(float(raw_cost))
            and float(raw_cost) >= 0.0
        ):
            est_cost_usd = float(raw_cost)

    has_live_receipt = status == "ok" and bool(call_id)
    evidence_class = (
        "live_external_receipt" if has_live_receipt else "deterministic_fallback"
    )

    fallback_reason: str | None = None
    if not has_live_receipt:
        fallback_reason = (
            getattr(decision, "fallback_reason", None)
            or getattr(decision, "http_error_summary", None)
            or getattr(decision, "error_code", None)
            or ("missing_call_id" if status == "ok" else f"jev_status_{status}")
        )

    rec_axis = _extract_answer_text(raw_answer, "recommended_axis") or default_axis
    rec_action = _extract_answer_text(raw_answer, "recommended_action") or default_action
    rec_rationale = _extract_answer_text(raw_answer, "rationale")
    if rec_rationale:
        rationale = rec_rationale
    elif has_live_receipt:
        rationale = (
            f"Hosted Jev reflection ({call_id}) recommended axis={rec_axis}, "
            f"action={rec_action} across {bundle.trace_count} trace records."
        )
    else:
        rationale = (
            f"Deterministic fallback ({fallback_reason}) recommended "
            f"axis={rec_axis}, action={rec_action} across {bundle.trace_count} trace records."
        )

    return _finalize_reflection(
        JevReflectionResult(
            evidence_class=evidence_class,
            call_id=call_id,
            model=model,
            status=status,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            est_cost_usd=est_cost_usd,
            latency_ms=latency_ms,
            rationale=rationale,
            recommended_axis=rec_axis,
            recommended_action=rec_action,
            raw_answer=raw_answer,
            fallback_reason=fallback_reason,
        )
    )


def enforce_mutation_firewall(
    target_path: str,
    *,
    before_text: str = "",
    after_text: str = "",
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    rejected_patch_hashes: set[str] | frozenset[str] = frozenset(),
    max_char_budget: int = DEFAULT_MAX_CHAR_BUDGET,
) -> FirewallCheckResult:
    """Enforce privacy, eval-harness, immutable-rail, anti-theater, budget, and dedup checks."""
    max_char_budget = _validate_max_char_budget(max_char_budget)
    rel_path = _normalize_rel_path(target_path)
    patch_sha256 = sha256_bytes(after_text.encode("utf-8"))
    violations: list[str] = []

    privacy_blocked = _is_privacy_protected_path(rel_path)
    if privacy_blocked:
        violations.append(f"privacy_protected_path: {rel_path}")

    eval_harness_blocked = _is_eval_harness_path(rel_path)
    if eval_harness_blocked:
        violations.append(f"eval_harness_protected_path: {rel_path}")

    rail_blocked = False
    try:
        assert_mutation_allowed([rel_path], repo_root=repo_root, ops_dir=ops_dir)
        check_diff_immutable(
            rel_path,
            before_text=before_text,
            after_text=after_text,
            repo_root=repo_root,
            ops_dir=ops_dir,
        )
    except ImmutableRailViolation as exc:
        rail_blocked = True
        violations.append(f"immutable_rail_violation: {exc}")

    anti_theater_blocked = False
    if rel_path.endswith(".py"):
        try:
            from fractalpus._paths import load_plugin_script

            guard_mod = load_plugin_script("anti_theater_guard")
            findings = guard_mod.scan_source(after_text, rel_path=rel_path)
        except Exception as exc:
            anti_theater_blocked = True
            violations.append(
                f"anti_theater_guard_unavailable: {type(exc).__name__}: {exc}"
            )
        else:
            if findings:
                anti_theater_blocked = True
                for item in findings:
                    rule = item.get("rule", "anti_theater")
                    line = item.get("line", 0)
                    msg = item.get("message", "finding detected")
                    violations.append(f"anti_theater:{rule}:L{line}: {msg}")

    char_budget_exceeded = len(after_text) > max_char_budget
    if char_budget_exceeded:
        violations.append(
            f"char_budget_exceeded: {len(after_text)} > {max_char_budget}"
        )

    duplicate_rejected = patch_sha256 in rejected_patch_hashes
    if duplicate_rejected:
        violations.append(f"duplicate_rejected_patch_sha256: {patch_sha256}")

    allowed = not (
        rail_blocked
        or privacy_blocked
        or eval_harness_blocked
        or anti_theater_blocked
        or char_budget_exceeded
        or duplicate_rejected
    )
    result = FirewallCheckResult(
        allowed=allowed,
        target_path=rel_path,
        violations=tuple(violations),
        rail_blocked=rail_blocked,
        privacy_blocked=privacy_blocked,
        eval_harness_blocked=eval_harness_blocked,
        anti_theater_blocked=anti_theater_blocked,
        char_budget_exceeded=char_budget_exceeded,
        duplicate_rejected=duplicate_rejected,
        patch_sha256=patch_sha256,
    )
    fw_ops_dir = (
        ops_dir
        if ops_dir is not None
        else (Path(repo_root).resolve() / ".ops" if repo_root is not None else None)
    )
    guard_unavailable = any(
        v.startswith("anti_theater_guard_unavailable:") for v in violations
    )
    inputs_empty = not (before_text.strip() or after_text.strip())
    fw_effective = bool(allowed and not guard_unavailable and not inputs_empty)
    _emit_rsi_decision_effect(
        activation_mechanism="pareto_evolver.enforce_mutation_firewall",
        before=f"candidate:{rel_path}:pending",
        after=(
            f"allowed={allowed}:violations={len(violations)}"
            f":patch={patch_sha256[:12]}"
        ),
        receipt_id=f"fw-{patch_sha256[:16]}",
        effective=fw_effective,
        crashed=False,
        ops_dir=fw_ops_dir,
        detail={
            "operation": "enforce_mutation_firewall",
            "target_path": rel_path,
            "allowed": allowed,
            "violation_count": len(violations),
            "rail_blocked": rail_blocked,
            "privacy_blocked": privacy_blocked,
            "eval_harness_blocked": eval_harness_blocked,
            "anti_theater_blocked": anti_theater_blocked,
            "guard_unavailable": guard_unavailable,
            "inputs_empty": inputs_empty,
            "char_budget_exceeded": char_budget_exceeded,
            "duplicate_rejected": duplicate_rejected,
            "patch_sha256": patch_sha256,
        },
    )
    return result


def _synthesize_minimal_mutation(
    artifact_kind: str,
    before_text: str,
    reflection: JevReflectionResult,
) -> str:
    axis = reflection.recommended_axis.strip() or "clarity"
    action = reflection.recommended_action.strip() or "clarify_instructions"
    base = before_text.rstrip("\n")

    if artifact_kind == "pcp_overlay":
        snippet = (
            f"## Pareto Overlay ({axis})\n"
            f"- Action: {action}\n"
            f"- Evidence: {reflection.evidence_class}"
        )
        return f"{base}\n\n{snippet}\n" if base else f"{snippet}\n"

    if artifact_kind == "prompt_cell":
        bullet = f"- [{axis}] {action}"
        return f"{base}\n{bullet}\n" if base else f"{bullet}\n"

    # smartscript_param
    if before_text.strip():
        try:
            parsed = json.loads(before_text)
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            updated = dict(parsed)
            updated["pareto_guidance"] = {
                "axis": axis,
                "action": action,
                "evidence_class": reflection.evidence_class,
            }
            return json.dumps(updated, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    comment = f"# pareto_guidance: axis={axis} action={action}"
    return f"{base}\n{comment}\n" if base else f"{comment}\n"


def propose_reflective_mutation(
    bundle: TraceReflectionBundle,
    *,
    artifact_kind: str,
    target_path: str,
    before_text: str = "",
    after_text: str | None = None,
    parent_id: str | None = None,
    parent_rationale: str = "",
    live_jev: bool = True,
    no_jev: bool = False,
    rejected_patch_hashes: set[str] | frozenset[str] = frozenset(),
    max_char_budget: int = DEFAULT_MAX_CHAR_BUDGET,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    receipt_ledger_path: Path | str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> MutationProposalRecord:
    """Reflect on traces, synthesize (or accept) a mutation, and enforce the firewall."""
    if artifact_kind not in VALID_ARTIFACT_KINDS:
        raise ValueError(
            f"Invalid artifact_kind {artifact_kind!r}; expected one of {VALID_ARTIFACT_KINDS}"
        )
    max_char_budget = _validate_max_char_budget(max_char_budget)

    rel_path = _normalize_rel_path(target_path)
    reflection = reflect_with_jev(
        bundle,
        artifact_kind=artifact_kind,
        target_path=rel_path,
        parent_rationale=parent_rationale,
        live_jev=live_jev,
        no_jev=no_jev,
        ops_dir=ops_dir,
        receipt_ledger_path=receipt_ledger_path,
    )

    candidate_text = (
        _synthesize_minimal_mutation(artifact_kind, before_text, reflection)
        if after_text is None
        else after_text
    )

    firewall = enforce_mutation_firewall(
        rel_path,
        before_text=before_text,
        after_text=candidate_text,
        repo_root=repo_root if repo_root is not None else bundle.repo_root,
        ops_dir=ops_dir if ops_dir is not None else bundle.ops_dir,
        rejected_patch_hashes=rejected_patch_hashes,
        max_char_budget=max_char_budget,
    )

    patch_sha256 = firewall.patch_sha256
    created_utc = utc_now_iso()
    proposal_digest = sha256_canonical_json(
        {
            "artifact_kind": artifact_kind,
            "target_path": rel_path,
            "parent_id": parent_id,
            "patch_sha256": patch_sha256,
            "created_utc": created_utc,
        }
    )
    proposal_id = f"prop-{proposal_digest[:16]}"

    record = MutationProposalRecord(
        proposal_id=proposal_id,
        artifact_kind=artifact_kind,
        target_path=rel_path,
        parent_id=parent_id,
        before_text=before_text,
        after_text=candidate_text,
        patch_sha256=patch_sha256,
        char_budget_delta=len(candidate_text) - len(before_text),
        rationale=reflection.rationale,
        reflection=reflection,
        firewall=firewall,
        created_utc=created_utc,
        metadata=dict(metadata) if metadata is not None else {},
    )
    prop_ops_dir = ops_dir if ops_dir is not None else bundle.ops_dir
    reflection_effective = _is_reflection_effective(reflection)
    prop_effective = bool(
        firewall.allowed and candidate_text != before_text and reflection_effective
    )
    prop_crashed = (reflection.status or "").strip().lower() == "error"
    _emit_rsi_decision_effect(
        activation_mechanism="pareto_evolver.propose_reflective_mutation",
        before=(
            f"parent={parent_id or 'none'}:target={rel_path}:len={len(before_text)}"
        ),
        after=(
            f"proposal={proposal_id}:allowed={firewall.allowed}"
            f":len={len(candidate_text)}:delta={record.char_budget_delta}"
        ),
        receipt_id=proposal_id,
        effective=prop_effective,
        crashed=prop_crashed,
        ops_dir=prop_ops_dir,
        detail={
            "operation": "propose_reflective_mutation",
            "proposal_id": proposal_id,
            "artifact_kind": artifact_kind,
            "target_path": rel_path,
            "parent_id": parent_id,
            "firewall_allowed": firewall.allowed,
            "violation_count": len(firewall.violations),
            "reflection_status": reflection.status,
            "reflection_effective": reflection_effective,
            "changed": candidate_text != before_text,
            "evidence_class": reflection.evidence_class,
            "recommended_axis": reflection.recommended_axis,
            "char_budget_delta": record.char_budget_delta,
            "patch_sha256": patch_sha256,
        },
    )
    return record
