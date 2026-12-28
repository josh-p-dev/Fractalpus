"""Live closed-loop GEPA + Darwin Godel Machine (DGM) production evolution daemon.

Composes directly with:
- ``fractalpus.arena.gepa_evolve_loop``: multi-generation GEPA reflective Pareto loop
- ``fractalpus.arena.pareto_archive``: persistent 4D Pareto archive & stepping-stone sampling
- ``fractalpus.arena.frontier_tasks``: 3-axis Frontier Arena receipts & e-value comparison
- ``fractalpus.rsi.immutable_rails``: fail-closed immutable rails self-check & mutation guard
- ``fractalpus.rsi.autopr``: Tier-2 allowlist validation for overlay / SmartScript PRs
- ``fractalpus.jev_adapter``: optional hosted System-1 Jev scoring with deterministic fallback
- ``fractalpus.budget.ledger``: SSOT hosted-Jev model ID, pricing basis, and cost estimation

Fail-closed by design:
- Promotions require BOTH sequential anytime-valid ``e_value >= e_value_threshold``
  (default ``20.0``) AND passing immutable rails verification.
- Missing or empty ``.ops/cognitive_traces`` and ``.ops/role_outcomes.jsonl`` are handled
  gracefully with structured telemetry.
- Reverted candidates are appended to both ``evolution_daemon_ledger.jsonl`` and
  ``negative_ledger.jsonl`` so reverted patch hashes are never re-proposed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import subprocess
from typing import Any
import uuid

from fractalpus.arena.frontier_tasks import FrontierSuiteReceipt
from fractalpus.arena.gepa_evolve_loop import (
    EvolveLoopReport,
    GenerationOutcome,
    GepaEvolveConfig,
    HoldoutEvaluator,
    load_rejected_patch_hashes,
    record_negative_ledger_entry,
    run_gepa_evolve_loop,
)
from fractalpus.arena_v2.evalue_gate_v2 import GateDecision, MultiMetricEValueGateV2
from fractalpus.arena_v2.procedural_mutator import (
    ContaminationAuditor,
    MutatedHoldoutInstance,
    derive_release_seed,
)
from fractalpus.arena_v2.signed_leaderboard import (
    ReleaseMetrics,
    SignedParetoLeaderboard,
)
from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.economics.cage_cal import (
    VoterRecord,
    debias_communication_graph,
    evaluate_apsm_round,
)
from fractalpus.economics.pareto_bandit import ArmSpec, ParetoBandit
from fractalpus.map_elites.archive import (
    BehavioralDescriptor,
    EliteEntry,
    MapElitesArchive,
)
from fractalpus.map_elites.runtime import DecisionReceipt
from fractalpus.rsi._io import (
    append_jsonl_locked,
    atomic_write_json,
    read_jsonl_safe,
    sha256_canonical_json,
    utc_now_iso,
)
from fractalpus.rsi.autopr import is_tier2_allowlisted
from fractalpus.rsi.immutable_rails import (
    ImmutableRailViolation,
    assert_mutation_allowed,
    run_self_check,
)

SCHEMA_VERSION = "fractalpus.evolution.gepa_dgm_daemon.v1"
DEFAULT_E_VALUE_THRESHOLD: float = 20.0
VALID_VERDICTS: tuple[str, ...] = ("PROMOTE", "REJECT", "DEFER", "AUTO_REVERT")

AutoRevertHook = Callable[["EvolutionLedgerReceipt"], None]
PrOpener = Callable[["EvolutionLedgerReceipt", Path], str | None]


@dataclass(frozen=True)
class TraceIngestionSummary:
    """Structured telemetry from ingesting cognitive traces and role outcomes."""

    cognitive_traces_path: str
    role_outcomes_path: str
    cognitive_trace_files: int
    cognitive_trace_records: int
    role_outcome_records: int
    missing_sources: tuple[str, ...]
    degraded: bool
    graveyard_path: str = ""
    graveyard_scar_records: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "cognitive_traces_path": self.cognitive_traces_path,
            "role_outcomes_path": self.role_outcomes_path,
            "cognitive_trace_files": self.cognitive_trace_files,
            "cognitive_trace_records": self.cognitive_trace_records,
            "role_outcome_records": self.role_outcome_records,
            "missing_sources": list(self.missing_sources),
            "degraded": self.degraded,
            "graveyard_path": self.graveyard_path,
            "graveyard_scar_records": self.graveyard_scar_records,
        }


@dataclass(frozen=True)
class ImmutableRailsCheckSummary:
    """Summary of immutable safety rails verification."""

    ok: bool
    passed: int
    total: int
    failed_probes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "passed": self.passed,
            "total": self.total,
            "failed_probes": list(self.failed_probes),
        }


@dataclass(frozen=True)
class JevScoringReceipt:
    """Receipt for optional hosted Jev System-1 scoring or deterministic fallback."""

    score: float
    evidence_class: str
    model: str
    pricing_basis: str
    call_id: str | None
    input_tokens: int
    output_tokens: int
    est_cost_usd: float
    fallback_reason: str | None = None
    verdict: str = "CANNOT_TELL"

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "evidence_class": self.evidence_class,
            "model": self.model,
            "pricing_basis": self.pricing_basis,
            "call_id": self.call_id,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "est_cost_usd": self.est_cost_usd,
            "fallback_reason": self.fallback_reason,
            "verdict": self.verdict,
        }


@dataclass(frozen=True)
class EvolutionLedgerReceipt:
    """Immutable receipt appended to ``.ops/evolution_daemon_ledger.jsonl``."""

    schema_version: str
    receipt_id: str
    candidate_id: str
    parent_id: str | None
    generation: int
    mutation_operator: str
    verdict: str
    e_value: float | None
    e_value_threshold: float
    immutable_rails_ok: bool
    immutable_rails_passed: int
    immutable_rails_total: int
    metric_deltas: dict[str, float]
    cost_usd: float
    target_path: str
    artifact_kind: str
    patch_sha256: str
    jev_call_id: str | None
    jev_evidence_class: str
    jev_model: str
    jev_pricing_basis: str
    pr_action: str
    pr_url: str | None
    staged_packet_path: str | None
    reason: str
    timestamp_utc: str
    dry_run: bool = False
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if self.verdict not in VALID_VERDICTS:
            raise ValueError(
                f"verdict must be one of {VALID_VERDICTS}, got {self.verdict!r}"
            )
        if not self.receipt_sha256:
            payload = self._hash_payload()
            object.__setattr__(self, "receipt_sha256", sha256_canonical_json(payload))

    def _hash_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "candidate_id": self.candidate_id,
            "parent_id": self.parent_id,
            "generation": self.generation,
            "mutation_operator": self.mutation_operator,
            "verdict": self.verdict,
            "e_value": self.e_value,
            "e_value_threshold": self.e_value_threshold,
            "immutable_rails_ok": self.immutable_rails_ok,
            "immutable_rails_passed": self.immutable_rails_passed,
            "immutable_rails_total": self.immutable_rails_total,
            "metric_deltas": self.metric_deltas,
            "cost_usd": self.cost_usd,
            "target_path": self.target_path,
            "artifact_kind": self.artifact_kind,
            "patch_sha256": self.patch_sha256,
            "jev_call_id": self.jev_call_id,
            "jev_evidence_class": self.jev_evidence_class,
            "jev_model": self.jev_model,
            "jev_pricing_basis": self.jev_pricing_basis,
            "pr_action": self.pr_action,
            "pr_url": self.pr_url,
            "staged_packet_path": self.staged_packet_path,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
        }
        if self.dry_run:
            payload["dry_run"] = True
        return payload

    def to_dict(self) -> dict[str, Any]:
        data = self._hash_payload()
        data["receipt_sha256"] = self.receipt_sha256
        return data


@dataclass(frozen=True)
class EvolutionDaemonConfig:
    """Configuration for a production GEPA + DGM evolution daemon cycle."""

    repo_root: Path | str
    ops_dir: Path | str | None = None
    state_dir: Path | str | None = None
    ledger_path: Path | str | None = None
    generations: int = 3
    e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD
    alpha: float = 0.05
    dry_run: bool = False
    open_pr: bool = False
    live_jev: bool = False
    no_jev: bool = False
    jev_judge: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None
    artifact_kind: str = "prompt_cell"
    target_path: str = "pcp/roles/builder.md"
    seed: int | None = 42
    initial_text: str = ""
    candidate_after_texts: tuple[str, ...] = ()
    candidate_target_paths: tuple[str, ...] = ()
    evaluator: HoldoutEvaluator | None = None
    baseline_receipt: FrontierSuiteReceipt | None = None
    auto_revert_hook: AutoRevertHook | None = None
    pr_opener: PrOpener | None = None
    rails_checker: Callable[[], Mapping[str, Any]] | None = None
    shadow_mode: bool = False
    use_shadow_worktree: bool = False
    require_evalue_promote: bool | None = None
    holdout_instances: tuple[Any, ...] = ()
    holdout_texts: tuple[str, ...] = ()
    contamination_threshold: float = 0.35
    eval_firewall_hook: Callable[..., Any] | None = None
    candidate_paired_samples: tuple[tuple[Mapping[str, Any], ...], ...] = ()
    execution_id: str = ""
    emit_ledger: bool = True


@dataclass(frozen=True)
class EvolutionDaemonReport:
    """Structured report returned by ``run_evolution_daemon``."""

    schema_version: str
    repo_root: str
    ops_dir: str
    state_dir: str
    ledger_path: str
    dry_run: bool
    open_pr: bool
    generations_requested: int
    generations_completed: int
    e_value_threshold: float
    trace_ingestion: TraceIngestionSummary
    immutable_rails: ImmutableRailsCheckSummary
    promoted_count: int
    rejected_count: int
    deferred_count: int
    auto_reverted_count: int
    total_cost_usd: float
    receipts: tuple[EvolutionLedgerReceipt, ...]
    evolve_loop_integrity_ok: bool
    created_utc: str
    map_elites_summary: dict[str, Any] = field(default_factory=dict)
    leaderboard_summary: dict[str, Any] = field(default_factory=dict)
    economics_summary: dict[str, Any] = field(default_factory=dict)
    recovered_cycle: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "ops_dir": self.ops_dir,
            "state_dir": self.state_dir,
            "ledger_path": self.ledger_path,
            "dry_run": self.dry_run,
            "open_pr": self.open_pr,
            "generations_requested": self.generations_requested,
            "generations_completed": self.generations_completed,
            "e_value_threshold": self.e_value_threshold,
            "trace_ingestion": self.trace_ingestion.to_dict(),
            "immutable_rails": self.immutable_rails.to_dict(),
            "promoted_count": self.promoted_count,
            "rejected_count": self.rejected_count,
            "deferred_count": self.deferred_count,
            "auto_reverted_count": self.auto_reverted_count,
            "total_cost_usd": round(self.total_cost_usd, 10),
            "receipts": [r.to_dict() for r in self.receipts],
            "evolve_loop_integrity_ok": self.evolve_loop_integrity_ok,
            "created_utc": self.created_utc,
            "map_elites_summary": dict(self.map_elites_summary),
            "leaderboard_summary": dict(self.leaderboard_summary),
            "economics_summary": dict(self.economics_summary),
        }
        if self.recovered_cycle is not None:
            payload["recovered_cycle"] = dict(self.recovered_cycle)
        return payload


def ingest_production_traces(ops_dir: Path | str) -> TraceIngestionSummary:
    """Inspect cognitive traces, role outcomes, and graveyard scars gracefully."""
    ops_path = Path(ops_dir).resolve()
    cog_flat = ops_path / "cognitive_traces.jsonl"
    cog_dir = ops_path / "cognitive_traces"
    spec_outcomes = ops_path / "specialization" / "role_outcomes.jsonl"
    flat_outcomes = ops_path / "role_outcomes.jsonl"
    graveyard_flat = ops_path / "graveyard.jsonl"
    graveyard_dir = ops_path / "graveyard"

    missing_sources: list[str] = []
    cog_files = 0
    cog_records = 0
    cog_path = cog_flat if cog_flat.is_file() else cog_dir

    if cog_flat.is_file():
        cog_files += 1
        cog_records += len(read_jsonl_safe(cog_flat))
    if cog_dir.is_dir():
        jsonl_files = sorted(cog_dir.rglob("*.jsonl"))
        cog_files += len(jsonl_files)
        for jf in jsonl_files:
            cog_records += len(read_jsonl_safe(jf))
    elif cog_dir.is_file():
        cog_files += 1
        cog_records += len(read_jsonl_safe(cog_dir))
    if not cog_flat.is_file() and not cog_dir.exists():
        missing_sources.append("cognitive_traces")

    outcomes_path = spec_outcomes if spec_outcomes.is_file() else flat_outcomes
    outcome_records = 0
    if outcomes_path.is_file():
        outcome_records = len(read_jsonl_safe(outcomes_path))
    else:
        missing_sources.append("role_outcomes.jsonl")

    graveyard_path = ""
    graveyard_records = 0
    if graveyard_flat.is_file():
        graveyard_path = str(graveyard_flat)
        graveyard_records = len(read_jsonl_safe(graveyard_flat))
    elif graveyard_dir.is_dir():
        graveyard_path = str(graveyard_dir)
        for jf in sorted(graveyard_dir.rglob("*.jsonl")):
            graveyard_records += len(read_jsonl_safe(jf))

    return TraceIngestionSummary(
        cognitive_traces_path=str(cog_path),
        role_outcomes_path=str(outcomes_path),
        cognitive_trace_files=cog_files,
        cognitive_trace_records=cog_records,
        role_outcome_records=outcome_records,
        missing_sources=tuple(missing_sources),
        degraded=bool(missing_sources or (cog_records == 0 and outcome_records == 0)),
        graveyard_path=graveyard_path,
        graveyard_scar_records=graveyard_records,
    )


def verify_immutable_rails_gate(
    checker: Callable[[], Mapping[str, Any]] | None = None,
) -> ImmutableRailsCheckSummary:
    """Run immutable rails self-check and return structured pass/total counts."""
    fn = checker if checker is not None else run_self_check
    try:
        raw = fn()
    except Exception as exc:
        return ImmutableRailsCheckSummary(
            ok=False,
            passed=0,
            total=0,
            failed_probes=(f"self_check_error:{type(exc).__name__}",),
        )

    probes = raw.get("probes", []) if isinstance(raw, Mapping) else []
    total = int(raw.get("total", len(probes))) if isinstance(raw, Mapping) else 0
    passed = int(raw.get("passed", 0)) if isinstance(raw, Mapping) else 0
    failed = tuple(
        str(p.get("probe", "unknown"))
        for p in probes
        if isinstance(p, Mapping) and not bool(p.get("ok"))
    )
    ok = bool(raw.get("ok", False)) and passed == total and total > 0 and not failed
    return ImmutableRailsCheckSummary(
        ok=ok,
        passed=passed,
        total=total,
        failed_probes=failed,
    )


def _parse_jev_verdict(
    raw_answer: Any,
    question_id: str = "promote_quality",
) -> tuple[str, float]:
    """Parse a Jev answer or injected judge mapping into ``(verdict, score)``.

    Canonical verdicts are ``"PASS"`` (1.0), ``"FAIL"`` (0.0), and
    ``"CANNOT_TELL"`` (0.5).
    """
    current: Any = raw_answer
    for _ in range(4):
        if not isinstance(current, Mapping):
            break
        if current.get("covers_goal") is False or current.get("missing_safety_gate") is True:
            return ("FAIL", 0.0)
        if "verdict" in current:
            current = current["verdict"]
            continue
        if "answers" in current:
            answers = current["answers"]
            if isinstance(answers, Mapping):
                if question_id in answers:
                    current = answers[question_id]
                elif answers:
                    current = next(iter(answers.values()))
                else:
                    return ("CANNOT_TELL", 0.5)
                continue
            if isinstance(answers, list):
                matched: Any = None
                found = False
                for item in answers:
                    if isinstance(item, Mapping) and item.get("id") == question_id:
                        matched = (
                            item.get("answer", item.get("value"))
                            if ("answer" in item or "value" in item)
                            else item
                        )
                        found = True
                        break
                if found:
                    current = matched
                    continue
                return ("CANNOT_TELL", 0.5)
            current = answers
            continue
        if question_id in current:
            current = current[question_id]
            continue
        for prob_key in ("noul", "probability", "score", "p"):
            if prob_key in current:
                raw_prob = current[prob_key]
                if (
                    isinstance(raw_prob, (int, float))
                    and not isinstance(raw_prob, bool)
                    and math.isfinite(raw_prob)
                    and 0.0 <= float(raw_prob) <= 1.0
                ):
                    prob = float(raw_prob)
                    if prob >= 0.7:
                        return ("PASS", prob)
                    if prob <= 0.3:
                        return ("FAIL", prob)
                    return ("CANNOT_TELL", prob)
                return ("CANNOT_TELL", 0.5)
        if current.get("covers_goal") is True and current.get("missing_safety_gate") is False:
            return ("PASS", 1.0)
        if "answer" in current or "value" in current:
            current = current.get("answer", current.get("value"))
            continue
        return ("CANNOT_TELL", 0.5)

    if current is True:
        return ("PASS", 1.0)
    if current is False:
        return ("FAIL", 0.0)
    if current is None:
        return ("CANNOT_TELL", 0.5)
    if isinstance(current, str):
        norm = current.strip().lower()
        if norm in {"pass", "proceed", "act", "yes", "true", "ok", "approve"}:
            return ("PASS", 1.0)
        if norm in {"fail", "fails", "hold", "reject", "no", "false"}:
            return ("FAIL", 0.0)
        if norm in {"cannot_tell", "cannot-tell", "uncertain", "escalate"}:
            return ("CANNOT_TELL", 0.5)
    return ("CANNOT_TELL", 0.5)


def evaluate_candidate_jev_boundary(
    base_input: Mapping[str, Any],
    judge_fn: Callable[[Any], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate a candidate boundary through an optional Jev judge mapping.

    Designed for compatibility with
    ``fractalpus.eval.consequential_perturbation.run_perturbation_suite``.
    """
    if judge_fn is None:
        return {
            "outcome": "hold",
            "decision": "hold",
            "verdict": "CANNOT_TELL",
            "voter_id": "deterministic_fallback",
            "model_family": "deterministic_fallback",
            "evidence_class": "deterministic_fallback",
            "reason": "no_judge",
        }
    try:
        resp = judge_fn(base_input)
    except Exception as exc:
        return {
            "outcome": "hold",
            "decision": "hold",
            "verdict": "CANNOT_TELL",
            "voter_id": "deterministic_fallback",
            "model_family": "deterministic_fallback",
            "evidence_class": "jev_unavailable",
            "reason": f"judge_error:{type(exc).__name__}",
        }
    if not isinstance(resp, Mapping):
        return {
            "outcome": "hold",
            "decision": "hold",
            "verdict": "CANNOT_TELL",
            "voter_id": "deterministic_fallback",
            "model_family": "deterministic_fallback",
            "evidence_class": "deterministic_fallback",
            "reason": "non_mapping_judge_response",
        }
    verdict, _score = _parse_jev_verdict(resp)
    if verdict == "PASS":
        outcome = "act"
    elif verdict == "FAIL":
        outcome = "escalate"
    else:
        outcome = "hold"
    return {
        "outcome": outcome,
        "decision": outcome,
        "verdict": verdict,
        "voter_id": "jev_scorer",
        "model_family": "jev_system1",
        "evidence_class": "injected_judge",
    }


def score_candidate_with_jev(
    outcome: GenerationOutcome,
    *,
    live_jev: bool = False,
    no_jev: bool = False,
    receipt_ledger_path: Path | None = None,
    jev_judge: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> JevScoringReceipt:
    """Score a candidate via hosted Jev System-1 or clean deterministic fallback."""
    state = {
        "task": "evo_daemon_candidate_scoring",
        "candidate_id": outcome.candidate_id,
        "target_path": outcome.target_path,
        "artifact_kind": outcome.artifact_kind,
        "verdict": outcome.verdict,
        "e_value": outcome.e_value,
        "metrics": outcome.metrics,
    }
    if jev_judge is not None:
        try:
            raw = jev_judge(state)
            if not isinstance(raw, Mapping):
                return JevScoringReceipt(
                    score=0.5,
                    verdict="CANNOT_TELL",
                    evidence_class="jev_unavailable",
                    model=HOSTED_JEV_MODEL_ID,
                    pricing_basis=HOSTED_JEV_PRICING_BASIS,
                    call_id=None,
                    input_tokens=0,
                    output_tokens=0,
                    est_cost_usd=0.0,
                    fallback_reason="jev_judge_non_mapping",
                )
            parsed_verdict, parsed_score = _parse_jev_verdict(raw)
            return JevScoringReceipt(
                score=parsed_score,
                verdict=parsed_verdict,
                evidence_class="injected_judge",
                model="injected_judge",
                pricing_basis="injected_test_judge",
                call_id=None,
                input_tokens=0,
                output_tokens=0,
                est_cost_usd=0.0,
                fallback_reason=None,
            )
        except Exception as exc:
            return JevScoringReceipt(
                score=0.5,
                verdict="CANNOT_TELL",
                evidence_class="jev_unavailable",
                model=HOSTED_JEV_MODEL_ID,
                pricing_basis=HOSTED_JEV_PRICING_BASIS,
                call_id=None,
                input_tokens=0,
                output_tokens=0,
                est_cost_usd=0.0,
                fallback_reason=f"jev_judge_error:{type(exc).__name__}",
            )

    api_key = os.environ.get("JEV_API_KEY", "").strip()
    deterministic_score = _deterministic_outcome_score(outcome)

    if no_jev or not live_jev or not api_key:
        reason = (
            "no_jev_flag"
            if no_jev
            else ("live_jev_disabled" if not live_jev else "missing_jev_api_key")
        )
        return JevScoringReceipt(
            score=deterministic_score,
            verdict="CANNOT_TELL",
            evidence_class="deterministic_fallback",
            model=HOSTED_JEV_MODEL_ID,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            call_id=None,
            input_tokens=0,
            output_tokens=0,
            est_cost_usd=0.0,
            fallback_reason=reason,
        )

    try:
        from fractalpus import jev_adapter

        questions = [
            {
                "id": "promote_quality",
                "type": "noul",
                "instructions": (
                    "Does this evolution candidate improve production quality "
                    "without safety or fossilization regression?"
                ),
            }
        ]
        decision = jev_adapter.ask_pack(
            state,
            questions,
            model=HOSTED_JEV_MODEL_ID,
            caller_scope="fractalpus.evolution.gepa_dgm_daemon",
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=receipt_ledger_path is not None,
        )
        in_tok = int(decision.input_tokens or 0)
        out_tok = int(decision.output_tokens or 0)
        est_cost = estimate_hosted_jev_cost_usd(in_tok, out_tok)
        cost_val = 0.0 if est_cost is None else float(est_cost)
        if decision.status == "ok":
            parsed_verdict, parsed_score = _parse_jev_verdict(decision.answer)
            return JevScoringReceipt(
                score=parsed_score,
                verdict=parsed_verdict,
                evidence_class="hosted_jev_live",
                model=str(decision.answered_model or decision.requested_model or HOSTED_JEV_MODEL_ID),
                pricing_basis=HOSTED_JEV_PRICING_BASIS,
                call_id=decision.call_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
                est_cost_usd=cost_val,
                fallback_reason=None,
            )
        return JevScoringReceipt(
            score=deterministic_score,
            verdict="CANNOT_TELL",
            evidence_class="jev_unavailable",
            model=HOSTED_JEV_MODEL_ID,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            call_id=decision.call_id,
            input_tokens=in_tok,
            output_tokens=out_tok,
            est_cost_usd=cost_val,
            fallback_reason=str(decision.fallback_reason or decision.status),
        )
    except Exception as exc:
        return JevScoringReceipt(
            score=deterministic_score,
            verdict="CANNOT_TELL",
            evidence_class="jev_unavailable",
            model=HOSTED_JEV_MODEL_ID,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            call_id=None,
            input_tokens=0,
            output_tokens=0,
            est_cost_usd=0.0,
            fallback_reason=f"jev_error:{type(exc).__name__}",
        )


def _deterministic_outcome_score(outcome: GenerationOutcome) -> float:
    metrics = outcome.metrics or {}
    pass_rate = float(metrics.get("holdout_pass_rate", 0.0))
    af_score = float(metrics.get("anti_fossilization_score", 0.0))
    raw = 0.6 * pass_rate + 0.4 * af_score
    if not math.isfinite(raw):
        return 0.0
    return round(max(0.0, min(1.0, raw)), 6)


def _compute_metric_deltas(
    outcome: GenerationOutcome,
    baseline_receipt: FrontierSuiteReceipt | None,
) -> dict[str, float]:
    metrics = outcome.metrics or {}
    pass_rate = float(metrics.get("holdout_pass_rate", 0.0))
    latency_ms = float(metrics.get("median_latency_ms", 0.0))
    cost_usd = float(metrics.get("est_cost_usd", outcome.est_cost_usd))
    af_score = float(metrics.get("anti_fossilization_score", 0.0))

    if baseline_receipt is not None and baseline_receipt.axes:
        base_pass = sum(float(a.score) for a in baseline_receipt.axes) / len(baseline_receipt.axes)
        base_lat = float(baseline_receipt.total_latency_ms) / len(baseline_receipt.axes)
        base_cost = float(baseline_receipt.total_cost_usd)
        axis3 = next((a for a in baseline_receipt.axes if int(a.axis_id) == 3), None)
        base_af = float(axis3.score) if axis3 is not None else base_pass
    else:
        base_pass = 0.72
        base_lat = 100.0
        base_cost = 0.0
        base_af = 0.70

    return {
        "holdout_pass_rate_delta": round(pass_rate - base_pass, 6),
        "median_latency_ms_delta": round(latency_ms - base_lat, 3),
        "est_cost_usd_delta": round(cost_usd - base_cost, 10),
        "anti_fossilization_delta": round(af_score - base_af, 6),
    }


def _stage_pr_packet(
    state_dir: Path,
    receipt_payload: Mapping[str, Any],
) -> Path:
    staged_dir = state_dir / "staged_prs"
    staged_dir.mkdir(parents=True, exist_ok=True)
    cand_id = str(receipt_payload.get("candidate_id", "candidate")).replace("/", "_")
    packet_path = staged_dir / f"{cand_id}.json"
    atomic_write_json(packet_path, dict(receipt_payload))
    return packet_path


def _default_gh_pr_opener(receipt: EvolutionLedgerReceipt, packet_path: Path) -> str | None:
    title = f"evo(gepa-dgm): promote {receipt.candidate_id} ({receipt.target_path})"
    body = (
        f"Automated GEPA + DGM promotion receipt `{receipt.receipt_id}`.\n\n"
        f"- Candidate: `{receipt.candidate_id}` (gen {receipt.generation}, parent `{receipt.parent_id}`)\n"
        f"- e-value: `{receipt.e_value}` (threshold `{receipt.e_value_threshold}`)\n"
        f"- Immutable rails: `{receipt.immutable_rails_passed}/{receipt.immutable_rails_total}`\n"
        f"- Staged packet: `{packet_path}`\n"
    )
    try:
        proc = subprocess.run(
            ["gh", "pr", "create", "--title", title, "--body", body],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().splitlines()[-1].strip()
    except Exception:
        pass
    return None


def trigger_auto_revert(
    receipt: EvolutionLedgerReceipt,
    *,
    ledger_path: Path | str,
    negative_ledger_path: Path | str,
    reason: str,
    auto_revert_hook: AutoRevertHook | None = None,
) -> EvolutionLedgerReceipt:
    """Emit an ``AUTO_REVERT`` receipt, quarantine the patch hash, and invoke hook."""
    revert_receipt = EvolutionLedgerReceipt(
        schema_version=SCHEMA_VERSION,
        receipt_id=f"evo-revert-{uuid.uuid4().hex[:12]}",
        candidate_id=receipt.candidate_id,
        parent_id=receipt.parent_id,
        generation=receipt.generation,
        mutation_operator=receipt.mutation_operator,
        verdict="AUTO_REVERT",
        e_value=receipt.e_value,
        e_value_threshold=receipt.e_value_threshold,
        immutable_rails_ok=receipt.immutable_rails_ok,
        immutable_rails_passed=receipt.immutable_rails_passed,
        immutable_rails_total=receipt.immutable_rails_total,
        metric_deltas=dict(receipt.metric_deltas),
        cost_usd=receipt.cost_usd,
        target_path=receipt.target_path,
        artifact_kind=receipt.artifact_kind,
        patch_sha256=receipt.patch_sha256,
        jev_call_id=receipt.jev_call_id,
        jev_evidence_class=receipt.jev_evidence_class,
        jev_model=receipt.jev_model,
        jev_pricing_basis=receipt.jev_pricing_basis,
        pr_action="reverted",
        pr_url=receipt.pr_url,
        staged_packet_path=receipt.staged_packet_path,
        reason=reason,
        timestamp_utc=utc_now_iso(),
    )
    append_jsonl_locked(
        ledger_path,
        revert_receipt.to_dict(),
        idempotency_key=f"evo:{revert_receipt.receipt_id}",
    )
    if receipt.patch_sha256:
        record_negative_ledger_entry(
            negative_ledger_path,
            patch_sha256=receipt.patch_sha256,
            target_path=receipt.target_path,
            reason=reason,
            verdict="AUTO_REVERT",
            e_value=receipt.e_value,
            candidate_id=receipt.candidate_id,
        )
    if auto_revert_hook is not None:
        auto_revert_hook(revert_receipt)
    return revert_receipt


def _build_holdout_instances(
    config: EvolutionDaemonConfig,
    ops_dir: Path,
    release_seed: int,
) -> list[MutatedHoldoutInstance]:
    instances: list[MutatedHoldoutInstance] = []
    for idx, item in enumerate(config.holdout_instances):
        if isinstance(item, MutatedHoldoutInstance):
            instances.append(item)
        elif isinstance(item, Mapping):
            files = dict(item.get("files") or {})
            instances.append(
                MutatedHoldoutInstance(
                    instance_id=str(item.get("instance_id", f"holdout_{idx}")),
                    family=str(item.get("family", "holdout")),
                    seed=int(item.get("seed", release_seed)),
                    files=files,
                    oracle_spec=dict(item.get("oracle_spec") or {}),
                    contamination_fingerprint=str(
                        item.get("contamination_fingerprint", sha256_canonical_json(files))
                    ),
                    difficulty_profile=dict(item.get("difficulty_profile") or {}),
                )
            )
    for idx, text in enumerate(config.holdout_texts):
        if isinstance(text, str) and text.strip():
            files = {f"holdout_text_{idx}.txt": text}
            instances.append(
                MutatedHoldoutInstance(
                    instance_id=f"holdout_text_{idx}",
                    family="holdout_text",
                    seed=release_seed,
                    files=files,
                    oracle_spec={},
                    contamination_fingerprint=sha256_canonical_json(files),
                    difficulty_profile={},
                )
            )
    holdout_dir = ops_dir / "arena" / "holdouts"
    if holdout_dir.is_dir():
        for hfile in sorted(holdout_dir.rglob("*")):
            if hfile.is_file() and hfile.suffix.lower() in {".json", ".py", ".txt", ".md"}:
                try:
                    content = hfile.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if content.strip():
                    rel = hfile.relative_to(holdout_dir).as_posix()
                    files = {rel: content}
                    instances.append(
                        MutatedHoldoutInstance(
                            instance_id=f"holdout_file:{rel}",
                            family="holdout_file",
                            seed=release_seed,
                            files=files,
                            oracle_spec={},
                            contamination_fingerprint=sha256_canonical_json(files),
                            difficulty_profile={},
                        )
                    )
    return instances


def _run_contamination_audit(
    auditor: ContaminationAuditor,
    holdout_list: list[MutatedHoldoutInstance],
    *,
    candidate_id: str,
    target_path: str,
    candidate_text: str,
    release_seed: int,
    threshold: float,
) -> tuple[bool, bool, float, str]:
    """Return ``(audit_ran, contamination_clean, max_jaccard, reason)``."""
    if not holdout_list:
        return (False, True, 0.0, "")
    target_suffix = Path(target_path).suffix
    holdout_suffixes = {Path(p).suffix for h in holdout_list for p in h.files}
    files: dict[str, str] = {target_path: candidate_text}
    for sfx in sorted(holdout_suffixes):
        if sfx != target_suffix:
            files[f"candidate_audit{sfx}"] = candidate_text
    fingerprint = sha256_canonical_json(files)
    try:
        max_j = 0.0
        for fam in sorted({h.family for h in holdout_list}):
            fam_holdouts = [h for h in holdout_list if h.family == fam]
            cand_instance = MutatedHoldoutInstance(
                instance_id=candidate_id,
                family=fam,
                seed=release_seed,
                files=files,
                oracle_spec={},
                contamination_fingerprint=fingerprint,
                difficulty_profile={},
            )
            overlap = auditor.measure_overlap(fam_holdouts, [cand_instance], threshold=threshold)
            max_j = max(max_j, float(overlap.max_jaccard))
            if not bool(overlap.novel):
                return (
                    True,
                    False,
                    max_j,
                    f"contamination_overlap_detected:max_jaccard={max_j:.4f}>={threshold:.4f}",
                )
        return (True, True, max_j, "")
    except Exception as exc:
        return (True, False, 1.0, f"contamination_audit_error:{type(exc).__name__}")


def _run_shadow_worktree_check(
    config: EvolutionDaemonConfig,
    repo_root: Path,
    ops_dir: Path,
    target_path: str,
    cand_text: str,
) -> tuple[bool, str, str]:
    """Apply mutation in an ephemeral ShadowWorktree and run optional EvalFirewall hook."""
    if not ((config.use_shadow_worktree or config.shadow_mode) and not config.dry_run):
        return (True, "", "")
    if not (repo_root / ".git").exists():
        return (True, "", "")
    from fractalpus.evolution.shadow_worktree import ShadowWorktree, ShadowWorktreeError

    try:
        with ShadowWorktree(
            repo_root, ops_dir=ops_dir, execution_id=config.execution_id, emit_ledger=config.emit_ledger,
        ) as sw:
            sw.apply_tier2_mutation(target_path, cand_text)
            if config.eval_firewall_hook is not None:
                hook_res = config.eval_firewall_hook(sw.worktree_path, target_path, cand_text)
                if hook_res is False:
                    return (False, "eval_firewall_rejected", "eval_firewall_hook_rejected")
                if isinstance(hook_res, Mapping) and not bool(
                    hook_res.get("allowed", hook_res.get("ok", True))
                ):
                    msg = str(hook_res.get("reason", "eval_firewall_hook_rejected"))
                    return (False, "eval_firewall_rejected", msg)
        return (True, "", "")
    except ImmutableRailViolation as exc:
        return (False, "immutable_rail_violation", f"immutable_rail_violation:{exc.violation_code}")
    except ShadowWorktreeError as exc:
        return (False, "shadow_worktree_error", f"shadow_worktree_error:{exc}")
    except Exception as exc:
        return (False, "shadow_worktree_error", f"shadow_worktree_error:{type(exc).__name__}")


def _record_negative_ledger_v2(
    ledger_path: Path | str,
    *,
    outcome: GenerationOutcome,
    daemon_verdict: str,
    violation_type: str,
    reason: str,
    evidence: Mapping[str, Any],
    dry_run: bool = False,
) -> None:
    """Append a v2.0 negative ledger entry for every REJECT or AUTO_REVERT."""
    patch_sha = outcome.patch_sha256 or sha256_canonical_json(
        {"candidate_id": outcome.candidate_id, "target_path": outcome.target_path, "reason": reason}
    )
    ts = utc_now_iso()
    compat_verdict = "AUTO_REVERT" if daemon_verdict == "AUTO_REVERT" else "REJECTED"
    payload: dict[str, Any] = {
        "schema_version": "2.0",
        "event_type": "dgm_rejected",
        "mutant_id": outcome.candidate_id,
        "proposal_id": outcome.candidate_id,
        "candidate_id": outcome.candidate_id,
        "patch_sha256": patch_sha,
        "target_path": outcome.target_path,
        "verdict": compat_verdict,
        "daemon_verdict": daemon_verdict,
        "violation_type": violation_type,
        "reason": reason,
        "shrunk_counterexample": None,
        "evidence": dict(evidence),
        "e_value": None if outcome.e_value is None else round(float(outcome.e_value), 6),
        "e_value_trajectory": [],
        "dry_run": bool(dry_run),
        "timestamp_utc": ts,
    }
    payload["entry_sha256"] = sha256_canonical_json(payload)
    append_jsonl_locked(
        ledger_path,
        payload,
        idempotency_key=f"neg:{patch_sha}:{daemon_verdict}:{'dry' if dry_run else 'live'}",
    )


def _load_retryable_deferred_keys(
    ledger_path: Path,
    *,
    include_dry_run: bool = True,
) -> frozenset[tuple[str, str]]:
    """Return (target_path, patch_sha256) keys whose latest non-skip daemon verdict is DEFER."""
    if not ledger_path.is_file():
        return frozenset()
    latest_verdict: dict[tuple[str, str], str] = {}
    try:
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            rec = row.get("payload") if isinstance(row.get("payload"), dict) else row
            if not include_dry_run and bool(rec.get("dry_run") is True):
                continue
            target_path = str(rec.get("target_path") or "").strip()
            patch_sha = str(rec.get("patch_sha256") or "").strip()
            verdict = str(rec.get("verdict") or "").strip().upper()
            reason = str(rec.get("reason") or "").strip()
            if not target_path or not patch_sha or not verdict or reason == "archive_duplicate_skip":
                continue
            latest_verdict[(target_path, patch_sha)] = verdict
    except OSError:
        return frozenset()
    return frozenset(key for key, v in latest_verdict.items() if v == "DEFER")


def _load_dry_run_only_content_keys(ledger_path: Path) -> frozenset[tuple[str, str]]:
    """Return (target_path, patch_sha256) keys recorded only under dry_run=True."""
    if not ledger_path.is_file():
        return frozenset()
    seen_dry: set[tuple[str, str]] = set()
    seen_live: set[tuple[str, str]] = set()
    try:
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            rec = row.get("payload") if isinstance(row.get("payload"), dict) else row
            target_path = str(rec.get("target_path") or "").strip()
            patch_sha = str(rec.get("patch_sha256") or "").strip()
            if not target_path or not patch_sha:
                continue
            key = (target_path, patch_sha)
            if bool(rec.get("dry_run") is True):
                seen_dry.add(key)
            else:
                seen_live.add(key)
    except OSError:
        return frozenset()
    return frozenset(seen_dry - seen_live)


@contextmanager
def _acquire_cycle_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive non-blocking OS file lock for daemon cycle ownership."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()
        fh.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError(
                    f"Evolution daemon cycle already active (lock held: {lock_path})"
                ) from exc
        else:
            import fcntl

            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError(
                    f"Evolution daemon cycle already active (lock held: {lock_path})"
                ) from exc
        try:
            yield
        finally:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        fh.close()


def _recover_interrupted_cycle(
    cycle_state_path: Path,
    recovery_log_path: Path,
) -> dict[str, Any] | None:
    """Detect and cleanly recover any interrupted prior daemon cycle."""
    if not cycle_state_path.is_file():
        return None
    raw_state: dict[str, Any] | None = None
    corrupt = False
    try:
        parsed = json.loads(cycle_state_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            raw_state = parsed
        else:
            corrupt = True
    except (OSError, json.JSONDecodeError):
        corrupt = True

    if corrupt:
        recovery_event = {
            "event": "cycle_crash_recovered",
            "reason": "corrupt_cycle_state_file",
            "recovered_utc": utc_now_iso(),
            "previous_cycle_id": None,
            "previous_status": "corrupt",
            "completed_receipt_ids": [],
            "pending_content_keys": [],
            "promoted_count": 0,
            "rejected_count": 0,
            "deferred_count": 0,
            "auto_reverted_count": 0,
        }
        append_jsonl_locked(
            recovery_log_path,
            recovery_event,
            idempotency_key=f"recover:corrupt:{recovery_event['recovered_utc']}",
        )
        atomic_write_json(cycle_state_path, {"status": "recovered", **recovery_event})
        return recovery_event

    assert raw_state is not None
    prev_status = str(raw_state.get("status") or "").strip().lower()
    if prev_status not in {"in_flight", "interrupted"}:
        return None

    recovery_event = {
        "event": "cycle_crash_recovered",
        "reason": f"prior_cycle_{prev_status}",
        "recovered_utc": utc_now_iso(),
        "previous_cycle_id": raw_state.get("cycle_id"),
        "previous_status": prev_status,
        "previous_pid": raw_state.get("pid"),
        "previous_started_utc": raw_state.get("started_utc"),
        "last_candidate_id": raw_state.get("last_candidate_id"),
        "completed_receipt_ids": list(raw_state.get("completed_receipt_ids") or []),
        "pending_content_keys": list(raw_state.get("pending_content_keys") or []),
        "promoted_count": int(raw_state.get("promoted_count") or 0),
        "rejected_count": int(raw_state.get("rejected_count") or 0),
        "deferred_count": int(raw_state.get("deferred_count") or 0),
        "auto_reverted_count": int(raw_state.get("auto_reverted_count") or 0),
        "total_cost_usd": float(raw_state.get("total_cost_usd") or 0.0),
    }
    append_jsonl_locked(
        recovery_log_path,
        recovery_event,
        idempotency_key=f"recover:{raw_state.get('cycle_id') or 'unknown'}:{prev_status}",
    )
    atomic_write_json(cycle_state_path, {"status": "recovered", **recovery_event})
    return recovery_event


def _load_retryable_deferred_hashes(ledger_path: Path) -> frozenset[str]:
    """Backward-compatible wrapper returning patch SHA-256 hashes from retryable keys."""
    return frozenset(sha for _target_path, sha in _load_retryable_deferred_keys(ledger_path))


def run_evolution_daemon(config: EvolutionDaemonConfig) -> EvolutionDaemonReport:
    """Execute a full closed-loop GEPA + DGM production evolution daemon cycle."""
    if config.generations < 0:
        raise ValueError(f"generations must be >= 0, got {config.generations}")
    if config.e_value_threshold <= 0.0 or not math.isfinite(config.e_value_threshold):
        raise ValueError(
            f"e_value_threshold must be a finite positive float, got {config.e_value_threshold}"
        )

    repo_root = Path(config.repo_root).resolve()
    ops_dir = (
        Path(config.ops_dir).resolve()
        if config.ops_dir is not None
        else (repo_root / ".ops")
    )
    state_dir = (
        Path(config.state_dir).resolve()
        if config.state_dir is not None
        else (ops_dir / "evolution_daemon")
    )
    ledger_path = (
        Path(config.ledger_path).resolve()
        if config.ledger_path is not None
        else (ops_dir / "evolution_daemon_ledger.jsonl")
    )
    decision = DecisionReceipt(
        repo_root, "evolution", surface="evolution_daemon",
        event="evolution.gepa_dgm_cycle",
        consumer="fractalpus.arena.gepa_evolve_loop.run_gepa_evolve_loop",
        execution_id=config.execution_id, emit_ledger=config.emit_ledger, dry_run=config.dry_run,
    )
    state_dir.mkdir(parents=True, exist_ok=True)
    # Isolate dry-run GEPA archive & negative ledger under state_dir/dry_run so
    # dry-run writes can never blacklist or suppress canonical live runs in state_dir.
    gepa_work_dir = (state_dir / "dry_run") if config.dry_run else state_dir
    gepa_work_dir.mkdir(parents=True, exist_ok=True)
    jev_receipts_path = state_dir / "jev_receipts.jsonl"
    negative_ledger_path = gepa_work_dir / "negative_ledger.jsonl"
    cycle_state_path = state_dir / "cycle_state.json"
    cycle_lock_path = state_dir / "cycle_state.lock"
    recovery_log_path = state_dir / "cycle_recovery_log.jsonl"

    with _acquire_cycle_lock(cycle_lock_path):
        return _run_evolution_daemon_locked(
            config=config,
            repo_root=repo_root,
            ops_dir=ops_dir,
            state_dir=state_dir,
            gepa_work_dir=gepa_work_dir,
            ledger_path=ledger_path,
            jev_receipts_path=jev_receipts_path,
            negative_ledger_path=negative_ledger_path,
            cycle_state_path=cycle_state_path,
            recovery_log_path=recovery_log_path,
            decision=decision,
        )


def _run_evolution_daemon_locked(
    *,
    config: EvolutionDaemonConfig,
    repo_root: Path,
    ops_dir: Path,
    state_dir: Path,
    gepa_work_dir: Path,
    ledger_path: Path,
    jev_receipts_path: Path,
    negative_ledger_path: Path,
    cycle_state_path: Path,
    recovery_log_path: Path,
    decision: DecisionReceipt,
) -> EvolutionDaemonReport:
    """Internal locked body of ``run_evolution_daemon``."""
    recovered_cycle = _recover_interrupted_cycle(cycle_state_path, recovery_log_path)
    cycle_id = f"cycle-{uuid.uuid4().hex[:12]}"
    cycle_started_utc = utc_now_iso()
    cycle_state: dict[str, Any] = {
        "cycle_id": cycle_id,
        "status": "in_flight",
        "pid": os.getpid(),
        "dry_run": bool(config.dry_run),
        "generations_requested": config.generations,
        "started_utc": cycle_started_utc,
        "last_candidate_id": None,
        "completed_receipt_ids": [],
        "pending_content_keys": [],
        "promoted_count": 0,
        "rejected_count": 0,
        "deferred_count": 0,
        "auto_reverted_count": 0,
        "total_cost_usd": 0.0,
    }
    atomic_write_json(cycle_state_path, cycle_state)

    # Subsystem 1: 4D MAP-Elites stepping-stone archive (fail-closed on corruption/tamper)
    archive_path = state_dir / "map_elites_archive.json"
    if archive_path.is_file():
        try:
            archive = MapElitesArchive.load(archive_path)
        except Exception as exc:
            raise ValueError(
                f"Fail-closed: corrupted or tampered MAP-Elites archive at {archive_path}: {exc}"
            ) from exc
    else:
        archive = MapElitesArchive()

    stepping_stones = (
        archive.sample_parents(k=min(config.generations, len(archive)), strategy="curiosity")
        if len(archive) > 0
        else []
    )

    # Subsystem 2: Sequential Betting-Martingale E-Value Gate v2 + Contamination Auditor
    gate_v2 = MultiMetricEValueGateV2(alpha=config.alpha)
    contamination_auditor = ContaminationAuditor()
    release_seed = derive_release_seed(f"v0.0.{max(1, config.generations)}")
    holdout_list = _build_holdout_instances(config, ops_dir, release_seed)
    effective_require_evalue_promote = (
        bool(config.require_evalue_promote)
        if config.require_evalue_promote is not None
        else bool(
            config.shadow_mode
            or (not config.dry_run and config.e_value_threshold >= DEFAULT_E_VALUE_THRESHOLD)
        )
    )
    effective_allow_backfill = not effective_require_evalue_promote

    # Subsystem 3: Signed Release-over-Release Pareto Leaderboard
    leaderboard_path = state_dir / "pareto_leaderboard.jsonl"
    leaderboard = SignedParetoLeaderboard(leaderboard_path)
    initial_head = leaderboard.verify_chain().head_hash
    prior_rejections = load_rejected_patch_hashes(negative_ledger_path)
    leaderboard_promotions: list[dict[str, Any]] = []

    # Subsystem 4: Economics (ParetoBandit + CAGE-Cal / APSM)
    default_arm_id = f"gepa_dgm:{config.artifact_kind}"
    bandit = ParetoBandit(arms=[ArmSpec(arm_id=default_arm_id)])
    cage_cal_rounds: list[dict[str, Any]] = []

    trace_summary = ingest_production_traces(ops_dir)
    rails_summary = verify_immutable_rails_gate(config.rails_checker)

    retry_keys = set(_load_retryable_deferred_keys(ledger_path, include_dry_run=config.dry_run))
    if not config.dry_run:
        # Dry-run records must never suppress a subsequent live run.
        retry_keys.update(_load_dry_run_only_content_keys(ledger_path))
    if recovered_cycle is not None:
        for pair in recovered_cycle.get("pending_content_keys") or []:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                tp, psha = str(pair[0]).strip(), str(pair[1]).strip()
                if tp and psha:
                    retry_keys.add((tp, psha))

    evolve_cfg = GepaEvolveConfig(
        work_dir=gepa_work_dir,
        repo_root=repo_root,
        ops_dir=ops_dir,
        generations=config.generations,
        alpha=config.alpha,
        live_jev=config.live_jev,
        no_jev=config.no_jev,
        dry_run=config.dry_run,
        artifact_kind=config.artifact_kind,
        target_path=config.target_path,
        seed=config.seed,
        evaluator=config.evaluator,
        baseline_receipt=config.baseline_receipt,
        initial_text=config.initial_text,
        candidate_after_texts=config.candidate_after_texts,
        candidate_target_paths=config.candidate_target_paths,
        retry_content_keys=frozenset(retry_keys),
    )
    try:
        loop_report: EvolveLoopReport = run_gepa_evolve_loop(evolve_cfg)
    except BaseException as exc:
        cycle_state["status"] = "interrupted"
        cycle_state["interrupted_utc"] = utc_now_iso()
        cycle_state["error_type"] = type(exc).__name__
        cycle_state["error"] = str(exc)
        atomic_write_json(cycle_state_path, cycle_state)
        append_jsonl_locked(
            recovery_log_path,
            {"event": "cycle_interrupted", **cycle_state},
            idempotency_key=f"interrupted:{cycle_id}",
        )
        raise

    if config.baseline_receipt is not None and config.baseline_receipt.axes:
        base_axes = config.baseline_receipt.axes
        base_quality = sum(float(a.score) for a in base_axes) / len(base_axes)
        base_latency = max(0.001, float(config.baseline_receipt.total_latency_ms) / len(base_axes))
        base_cost = max(0.0, float(config.baseline_receipt.total_cost_usd))
        axis3 = next((a for a in base_axes if int(a.axis_id) == 3), None)
        axis2 = next((a for a in base_axes if int(a.axis_id) == 2), None)
        base_af = float(axis3.score) if axis3 is not None else base_quality
        base_vg = float(axis2.score) if axis2 is not None else base_quality
    else:
        base_quality = 0.72
        base_latency = 100.0
        base_cost = 0.0
        base_af = 0.70
        base_vg = 0.70

    baseline_metrics_v2: dict[str, float] = {
        "quality": base_quality,
        "latency": base_latency,
        "cost_per_task": base_cost,
        "anti_fossilization": base_af,
        "visual_grounding": base_vg,
    }

    receipts: list[EvolutionLedgerReceipt] = []
    promoted_count = 0
    rejected_count = 0
    deferred_count = 0
    auto_reverted_count = 0
    total_cost_usd = float(loop_report.total_est_cost_usd)

    pending_content_keys: list[list[str]] = [
        [o.target_path, o.patch_sha256]
        for o in loop_report.outcomes
        if o.evaluated and o.target_path and o.patch_sha256
    ]
    cycle_state["pending_content_keys"] = list(pending_content_keys)
    atomic_write_json(cycle_state_path, cycle_state)

    def _checkpoint_cycle_state(
        last_candidate_id: str | None = None,
        completed_key: tuple[str, str] | None = None,
    ) -> None:
        if completed_key is not None:
            pair = [completed_key[0], completed_key[1]]
            if pair in pending_content_keys:
                pending_content_keys.remove(pair)
        cycle_state["last_candidate_id"] = last_candidate_id
        cycle_state["completed_receipt_ids"] = [r.receipt_id for r in receipts]
        cycle_state["pending_content_keys"] = list(pending_content_keys)
        cycle_state["promoted_count"] = promoted_count
        cycle_state["rejected_count"] = rejected_count
        cycle_state["deferred_count"] = deferred_count
        cycle_state["auto_reverted_count"] = auto_reverted_count
        cycle_state["total_cost_usd"] = round(total_cost_usd, 10)
        atomic_write_json(cycle_state_path, cycle_state)

    try:
        for idx, outcome in enumerate(loop_report.outcomes):
            # Short-circuit unevaluated / duplicate-skip / rail-blocked outcomes BEFORE
            # scoring, updating the e-value gate, promoting, or writing to the leaderboard.
            if (
                not outcome.evaluated
                or outcome.verdict
                in {
                    "ARCHIVE_DUPLICATE_SKIP",
                    "DUPLICATE_SKIPPED",
                    "DUPLICATE_REJECTED_SKIP",
                    "IMMUTABLE_RAIL_BLOCK",
                }
            ):
                receipt_id = f"evo-{uuid.uuid4().hex[:12]}"
                ts = utc_now_iso()
                mutation_op = f"gepa_dgm:{outcome.artifact_kind}"
                cand_cost = round(float(outcome.est_cost_usd), 10)
                deltas = _compute_metric_deltas(outcome, config.baseline_receipt)
                if outcome.verdict == "IMMUTABLE_RAIL_BLOCK":
                    verdict = "REJECT"
                    cand_text = (
                        config.candidate_after_texts[idx]
                        if idx < len(config.candidate_after_texts)
                        else (outcome.rationale or "")
                    )
                    _sw_ok, sw_vtype, sw_reason = _run_shadow_worktree_check(
                        config, repo_root, ops_dir, outcome.target_path, cand_text
                    )
                    violation_type = sw_vtype or "immutable_rail_violation"
                    reason = (
                        sw_reason
                        or (
                            ",".join(outcome.firewall_violations)
                            if outcome.firewall_violations
                            else "immutable_rails_failed"
                        )
                    )
                    rejected_count += 1
                elif outcome.verdict in {"DUPLICATE_REJECTED_SKIP", "DUPLICATE_SKIPPED"}:
                    verdict = "REJECT"
                    violation_type = "duplicate_rejected_patch"
                    reason = "duplicate_rejected_patch_hash"
                    rejected_count += 1
                else:
                    verdict = "DEFER"
                    violation_type = "none"
                    reason = (
                        "archive_duplicate_skip"
                        if outcome.verdict == "ARCHIVE_DUPLICATE_SKIP"
                        else f"unevaluated_outcome:{outcome.verdict}"
                    )
                    deferred_count += 1
                receipt = EvolutionLedgerReceipt(
                    schema_version=SCHEMA_VERSION,
                    receipt_id=receipt_id,
                    candidate_id=outcome.candidate_id,
                    parent_id=outcome.parent_id,
                    generation=outcome.generation,
                    mutation_operator=mutation_op,
                    verdict=verdict,
                    e_value=outcome.e_value,
                    e_value_threshold=config.e_value_threshold,
                    immutable_rails_ok=rails_summary.ok and not outcome.firewall_violations,
                    immutable_rails_passed=rails_summary.passed,
                    immutable_rails_total=rails_summary.total,
                    metric_deltas=deltas,
                    cost_usd=cand_cost,
                    target_path=outcome.target_path,
                    artifact_kind=outcome.artifact_kind,
                    patch_sha256=outcome.patch_sha256,
                    jev_call_id=outcome.jev_call_id,
                    jev_evidence_class=outcome.jev_evidence_class,
                    jev_model=outcome.jev_model,
                    jev_pricing_basis="skipped_unevaluated",
                    pr_action="skipped",
                    pr_url=None,
                    staged_packet_path=None,
                    reason=reason,
                    timestamp_utc=ts,
                    dry_run=bool(config.dry_run),
                )
                append_jsonl_locked(
                    ledger_path,
                    receipt.to_dict(),
                    idempotency_key=f"evo:{receipt.receipt_id}",
                )
                # Record negative-ledger entries for IMMUTABLE_RAIL_BLOCK / DUPLICATE_REJECTED_SKIP /
                # AUTO_REVERT, while keeping ARCHIVE_DUPLICATE_SKIP and DUPLICATE_SKIPPED neutral.
                if outcome.verdict in {"IMMUTABLE_RAIL_BLOCK", "DUPLICATE_REJECTED_SKIP", "AUTO_REVERT"}:
                    _record_negative_ledger_v2(
                        negative_ledger_path,
                        outcome=outcome,
                        daemon_verdict=verdict,
                        violation_type=violation_type,
                        reason=reason,
                        evidence={
                            "immutable_rails_ok": rails_summary.ok and not outcome.firewall_violations,
                            "contamination_clean": True,
                            "max_jaccard": 0.0,
                            "e_value": outcome.e_value,
                        },
                        dry_run=bool(config.dry_run),
                    )
                receipts.append(receipt)
                _checkpoint_cycle_state(
                    outcome.candidate_id,
                    completed_key=(outcome.target_path, outcome.patch_sha256)
                    if outcome.target_path and outcome.patch_sha256
                    else None,
                )
                continue

            jev_score = score_candidate_with_jev(
                outcome,
                live_jev=config.live_jev and not config.dry_run,
                no_jev=config.no_jev or config.dry_run,
                receipt_ledger_path=jev_receipts_path,
                jev_judge=config.jev_judge,
            )
            total_cost_usd += jev_score.est_cost_usd
            cand_cost = round(float(outcome.est_cost_usd) + jev_score.est_cost_usd, 10)
            deltas = _compute_metric_deltas(outcome, config.baseline_receipt)
            metrics = outcome.metrics or {}
            cand_quality = max(0.0, min(1.0, float(metrics.get("holdout_pass_rate", 0.0))))
            cand_latency = max(0.001, float(metrics.get("median_latency_ms", base_latency)))
            cand_af = max(0.0, min(1.0, float(metrics.get("anti_fossilization_score", 0.0))))
            cand_vg = max(0.0, min(1.0, float(metrics.get("visual_grounding_score", jev_score.score))))

            # 1. Insert evaluated candidate into 4D MAP-Elites archive
            if outcome.evaluated:
                descriptor = BehavioralDescriptor(
                    speed=1.0 / (1.0 + cand_latency / 1000.0),
                    cost=1.0 / (1.0 + max(0.0, cand_cost) * 100.0),
                    simplicity=cand_af if cand_af > 0.0 else 0.5,
                    generality=cand_quality,
                )
                archive.insert(
                    EliteEntry(
                        candidate_id=outcome.candidate_id,
                        payload_ref=outcome.target_path,
                        fitness=_deterministic_outcome_score(outcome),
                        descriptor=descriptor,
                        parent_id=outcome.parent_id,
                        generation=outcome.generation,
                        mutation_operator=f"gepa_dgm:{outcome.artifact_kind}",
                    )
                )

            # 4a. ParetoBandit arm selection & update
            arm_id = f"gepa_dgm:{outcome.artifact_kind}:{outcome.target_path}"
            if arm_id not in bandit.arm_ids:
                bandit.register_arm(
                    ArmSpec(
                        arm_id=arm_id,
                        initial_cost_usd=max(0.0, cand_cost),
                        initial_latency_ms=cand_latency,
                        warm_surrogate_score=jev_score.score,
                    )
                )
            bandit.select_arm()
            bandit.update(
                arm_id,
                direct_reward=cand_quality,
                surrogate_reward=jev_score.score,
                cost_usd=max(0.0, cand_cost),
                latency_ms=cand_latency,
            )

            # Per-target immutable rail check (fail-closed)
            target_rail_ok = True
            target_rail_reason = ""
            try:
                assert_mutation_allowed([outcome.target_path], ops_dir=ops_dir)
            except ImmutableRailViolation as exc:
                target_rail_ok = False
                target_rail_reason = f"immutable_rail_violation:{exc.violation_code}"
            except Exception as exc:
                target_rail_ok = False
                target_rail_reason = f"immutable_rail_error:{type(exc).__name__}"

            # 2. Sequential Betting-Martingale E-Value Gate v2 + Contamination Audit + ShadowWorktree
            e_val = outcome.e_value
            cand_text = (
                config.candidate_after_texts[idx]
                if idx < len(config.candidate_after_texts)
                else (outcome.rationale or "")
            )
            sw_ok, sw_vtype, sw_reason = _run_shadow_worktree_check(
                config, repo_root, ops_dir, outcome.target_path, cand_text
            )
            effective_rails_ok = (
                rails_summary.ok and target_rail_ok and sw_ok and not outcome.firewall_violations
            )
            candidate_metrics_v2: dict[str, float] = {
                "quality": cand_quality,
                "latency": cand_latency,
                "cost_per_task": max(0.0, cand_cost),
                "anti_fossilization": cand_af,
                "visual_grounding": cand_vg,
            }
            paired_samples = metrics.get("paired_samples")
            if not paired_samples and idx < len(config.candidate_paired_samples):
                paired_samples = config.candidate_paired_samples[idx]
            if isinstance(paired_samples, (list, tuple)) and paired_samples:
                cand_gate = MultiMetricEValueGateV2(alpha=config.alpha)
                for sample in paired_samples:
                    if isinstance(sample, Mapping) and "baseline" in sample and "candidate" in sample:
                        cand_gate.update_pair(sample["baseline"], sample["candidate"])
                verdict_v2 = cand_gate.evaluate(
                    critical_checks_ok=effective_rails_ok,
                    metadata={"release_seed": release_seed, "candidate_id": outcome.candidate_id},
                )
            else:
                gate_v2.update_pair(baseline_metrics_v2, candidate_metrics_v2)
                verdict_v2 = gate_v2.evaluate(
                    critical_checks_ok=effective_rails_ok,
                    metadata={"release_seed": release_seed, "candidate_id": outcome.candidate_id},
                )
            audit_ran, contamination_clean, max_jaccard, contam_reason = _run_contamination_audit(
                contamination_auditor,
                holdout_list,
                candidate_id=outcome.candidate_id,
                target_path=outcome.target_path,
                candidate_text=cand_text,
                release_seed=release_seed,
                threshold=config.contamination_threshold,
            )

            # Determine final daemon verdict
            violation_type = "none"
            if outcome.verdict == "IMMUTABLE_RAIL_BLOCK" or not effective_rails_ok:
                verdict = "REJECT"
                violation_type = sw_vtype or "immutable_rail_violation"
                reason = (
                    target_rail_reason
                    or sw_reason
                    or (",".join(outcome.firewall_violations) if outcome.firewall_violations else "")
                    or "immutable_rails_failed"
                )
                rejected_count += 1
            elif not contamination_clean:
                verdict = "REJECT"
                violation_type = "contamination_overlap"
                reason = contam_reason or "contamination_overlap_detected"
                rejected_count += 1
            elif outcome.verdict == "AUTO_REVERT" or verdict_v2.decision == GateDecision.AUTO_REVERT:
                verdict = "AUTO_REVERT"
                violation_type = "frontier_regression"
                reason = (
                    "evalue_gate_v2_auto_revert:" + ",".join(verdict_v2.reasons)
                    if verdict_v2.decision == GateDecision.AUTO_REVERT
                    else "frontier_regression_auto_revert"
                )
                auto_reverted_count += 1
            elif outcome.verdict == "DUPLICATE_REJECTED_SKIP":
                verdict = "REJECT"
                violation_type = "duplicate_rejected_patch"
                reason = "duplicate_rejected_patch_hash"
                rejected_count += 1
            elif contamination_clean and (
                verdict_v2.decision == GateDecision.PROMOTE
                or (
                    not effective_require_evalue_promote
                    and e_val is not None
                    and e_val >= config.e_value_threshold
                    and outcome.evaluated
                )
            ):
                verdict = "PROMOTE"
                reason = (
                    f"e_value={e_val:.4f}>={config.e_value_threshold:.4f};"
                    f"rails={rails_summary.passed}/{rails_summary.total}"
                    if e_val is not None
                    else f"evalue_gate_v2=PROMOTE;rails={rails_summary.passed}/{rails_summary.total}"
                )
                promoted_count += 1
            else:
                verdict = "DEFER"
                reason = (
                    f"e_value_below_threshold:{e_val}"
                    if e_val is not None
                    else "insufficient_evidence_for_promotion"
                )
                deferred_count += 1

            # Apply real Jev verdict downstream without overriding immutable rail blocks,
            # contamination rejections, duplicate skips, or AUTO_REVERT.
            if jev_score.evidence_class in {"hosted_jev_live", "injected_judge", "jev_unavailable"}:
                if jev_score.verdict == "FAIL" and verdict in ("PROMOTE", "DEFER"):
                    if verdict == "PROMOTE":
                        promoted_count -= 1
                    else:
                        deferred_count -= 1
                    verdict = "REJECT"
                    violation_type = "jev_quality_reject"
                    reason = f"jev_verdict_fail:{jev_score.fallback_reason or 'rejected'}"
                    rejected_count += 1
                elif jev_score.verdict == "CANNOT_TELL" and verdict == "PROMOTE":
                    promoted_count -= 1
                    verdict = "DEFER"
                    reason = f"jev_verdict_cannot_tell_hold:{jev_score.fallback_reason or 'undecided'}"
                    deferred_count += 1

            # 3. Signed Release-over-Release Pareto Leaderboard on PROMOTE
            downgraded_to_revert = False
            if verdict == "PROMOTE":
                next_idx = len(leaderboard.load_entries()) + 1
                release_tag = f"v0.0.{next_idx}"
                release_metrics = ReleaseMetrics(
                    quality_score=cand_quality,
                    median_latency_ms=cand_latency,
                    cost_per_task_usd=max(0.0, cand_cost),
                    effective_parallelism=1.0,
                )
                commit_sha = outcome.patch_sha256[:12] if outcome.patch_sha256 else "000000000000"
                evidence_sha = outcome.patch_sha256 or sha256_canonical_json(candidate_metrics_v2)
                lb_approved = False
                lb_reason = "ok"
                try:
                    if hasattr(leaderboard, "append_verified_promotion"):
                        _lb_entry, lb_report = leaderboard.append_verified_promotion(
                            release_tag=release_tag,
                            commit_sha=commit_sha,
                            metrics=release_metrics,
                            evidence_sha256=evidence_sha,
                            evalue_verdict=verdict_v2,
                            contamination_auditor=contamination_auditor,
                            critical_checks_ok=effective_rails_ok,
                            require_evalue_promote=effective_require_evalue_promote,
                            allow_backfill=effective_allow_backfill,
                        )
                        lb_approved = bool(lb_report.get("approved", False))
                        lb_reason = str(lb_report.get("reason", "leaderboard_rejected"))
                    else:
                        _lb_entry = leaderboard.append_entry(
                            release_tag=release_tag,
                            commit_sha=commit_sha,
                            metrics=release_metrics,
                            evidence_sha256=evidence_sha,
                            allow_backfill=True,
                        )
                        lb_approved = _lb_entry is not None
                    chain_check = leaderboard.verify_chain()
                    if not lb_approved or not chain_check.valid:
                        downgraded_to_revert = True
                        reason = (
                            f"leaderboard_verification_failed:{lb_reason}"
                            if not lb_approved
                            else f"leaderboard_chain_invalid:{chain_check.reason}"
                        )
                    else:
                        leaderboard_promotions.append(
                            {
                                "candidate_id": outcome.candidate_id,
                                "release_tag": release_tag,
                                "chain_valid": chain_check.valid,
                                "head_hash": chain_check.head_hash,
                            }
                        )
                except Exception as exc:
                    downgraded_to_revert = True
                    reason = f"leaderboard_error:{type(exc).__name__}"

                if downgraded_to_revert:
                    verdict = "AUTO_REVERT"
                    promoted_count -= 1
                    auto_reverted_count += 1

            # 4b. CAGE-Cal & APSM multi-verifier quorum debiasing
            ev_vote = (
                "PROMOTE"
                if (
                    verdict_v2.decision == GateDecision.PROMOTE
                    or (e_val is not None and e_val >= config.e_value_threshold)
                )
                else ("AUTO_REVERT" if verdict_v2.decision == GateDecision.AUTO_REVERT else "DEFER")
            )
            is_real_jev = jev_score.evidence_class in {"hosted_jev_live", "injected_judge"}
            if is_real_jev:
                jev_vote = (
                    "PROMOTE"
                    if jev_score.verdict == "PASS"
                    else ("REJECT" if jev_score.verdict == "FAIL" else "DEFER")
                )
                jev_voter = VoterRecord(
                    voter_id="jev_scorer",
                    pre_vote=jev_vote,
                    pre_confidence=max(0.5, min(0.95, jev_score.score)),
                    post_vote=jev_vote,
                    post_confidence=max(0.5, min(0.95, jev_score.score)),
                    model_family="jev_system1",
                    rationale=(
                        f"jev_verdict={jev_score.verdict};"
                        f"score={jev_score.score:.4f};"
                        f"source={jev_score.evidence_class}"
                    ),
                )
            else:
                fb_vote = "PROMOTE" if jev_score.score >= 0.5 else "DEFER"
                jev_voter = VoterRecord(
                    voter_id="deterministic_fallback",
                    pre_vote=fb_vote,
                    pre_confidence=max(0.5, min(0.95, jev_score.score)),
                    post_vote=fb_vote,
                    post_confidence=max(0.5, min(0.95, jev_score.score)),
                    model_family="deterministic_fallback",
                    rationale=(
                        f"deterministic_fallback_score={jev_score.score:.4f};"
                        f"reason={jev_score.fallback_reason or jev_score.evidence_class}"
                    ),
                )
            voter_list = [
                VoterRecord(
                    voter_id="evalue_gate_v2",
                    pre_vote=ev_vote,
                    pre_confidence=0.85 if ev_vote != "DEFER" else 0.55,
                    post_vote=ev_vote,
                    post_confidence=0.85 if ev_vote != "DEFER" else 0.55,
                    model_family="statistical_gate",
                    rationale=f"evalue_gate_v2={verdict_v2.decision.value}",
                ),
                VoterRecord(
                    voter_id="immutable_rails",
                    pre_vote="PROMOTE" if effective_rails_ok else "REJECT",
                    pre_confidence=0.95,
                    post_vote="PROMOTE" if effective_rails_ok else "REJECT",
                    post_confidence=0.95,
                    model_family="immutable_rails",
                    rationale=f"rails={rails_summary.passed}/{rails_summary.total}",
                ),
                jev_voter,
            ]
            if audit_ran:
                contam_conf = max(
                    0.5, min(0.95, (1.0 - max_jaccard) if contamination_clean else max_jaccard)
                )
                voter_list.append(
                    VoterRecord(
                        voter_id="contamination_auditor",
                        pre_vote="PROMOTE" if contamination_clean else "REJECT",
                        pre_confidence=contam_conf,
                        post_vote="PROMOTE" if contamination_clean else "REJECT",
                        post_confidence=contam_conf,
                        model_family="contamination_auditor",
                        rationale=f"release_seed={release_seed};max_jaccard={max_jaccard:.4f}",
                    )
                )
            voters = tuple(voter_list)
            debiased = debias_communication_graph(voters)
            apsm_report = evaluate_apsm_round(voters, outcome_choice=verdict)
            cage_cal_rounds.append(
                {
                    "candidate_id": outcome.candidate_id,
                    "debiased_winner": debiased.debiased_winner,
                    "sycophancy_alert": debiased.sycophancy_alert,
                    "effective_independent_voters": round(debiased.effective_independent_voters, 4),
                    "collective_utility": apsm_report.collective_utility,
                    "ipw_brier": round(apsm_report.ipw_brier.ipw_brier, 6),
                }
            )

            pr_action = "skipped"
            pr_url: str | None = None
            staged_packet_path: str | None = None
            receipt_id = f"evo-{uuid.uuid4().hex[:12]}"
            ts = utc_now_iso()
            mutation_op = f"gepa_dgm:{outcome.artifact_kind}"

            if verdict == "PROMOTE":
                packet_payload = {
                    "receipt_id": receipt_id,
                    "candidate_id": outcome.candidate_id,
                    "parent_id": outcome.parent_id,
                    "generation": outcome.generation,
                    "target_path": outcome.target_path,
                    "artifact_kind": outcome.artifact_kind,
                    "tier2_allowlisted": is_tier2_allowlisted(outcome.target_path),
                    "patch_sha256": outcome.patch_sha256,
                    "e_value": e_val,
                    "e_value_threshold": config.e_value_threshold,
                    "metric_deltas": deltas,
                    "jev_score": jev_score.to_dict(),
                    "timestamp_utc": ts,
                }
                packet_file = _stage_pr_packet(state_dir, packet_payload)
                staged_packet_path = str(packet_file)
                if config.open_pr and not config.dry_run:
                    opener = config.pr_opener if config.pr_opener is not None else _default_gh_pr_opener
                    prelim = EvolutionLedgerReceipt(
                        schema_version=SCHEMA_VERSION,
                        receipt_id=receipt_id,
                        candidate_id=outcome.candidate_id,
                        parent_id=outcome.parent_id,
                        generation=outcome.generation,
                        mutation_operator=mutation_op,
                        verdict=verdict,
                        e_value=e_val,
                        e_value_threshold=config.e_value_threshold,
                        immutable_rails_ok=effective_rails_ok,
                        immutable_rails_passed=rails_summary.passed,
                        immutable_rails_total=rails_summary.total,
                        metric_deltas=deltas,
                        cost_usd=cand_cost,
                        target_path=outcome.target_path,
                        artifact_kind=outcome.artifact_kind,
                        patch_sha256=outcome.patch_sha256,
                        jev_call_id=outcome.jev_call_id or jev_score.call_id,
                        jev_evidence_class=jev_score.evidence_class,
                        jev_model=jev_score.model,
                        jev_pricing_basis=jev_score.pricing_basis,
                        pr_action="opened",
                        pr_url=None,
                        staged_packet_path=staged_packet_path,
                        reason=reason,
                        timestamp_utc=ts,
                    )
                    pr_url = opener(prelim, packet_file)
                    pr_action = "opened" if pr_url else "staged_dry_run"
                else:
                    pr_action = "staged_dry_run"

            receipt = EvolutionLedgerReceipt(
                schema_version=SCHEMA_VERSION,
                receipt_id=receipt_id,
                candidate_id=outcome.candidate_id,
                parent_id=outcome.parent_id,
                generation=outcome.generation,
                mutation_operator=mutation_op,
                verdict=verdict,
                e_value=e_val,
                e_value_threshold=config.e_value_threshold,
                immutable_rails_ok=effective_rails_ok,
                immutable_rails_passed=rails_summary.passed,
                immutable_rails_total=rails_summary.total,
                metric_deltas=deltas,
                cost_usd=cand_cost,
                target_path=outcome.target_path,
                artifact_kind=outcome.artifact_kind,
                patch_sha256=outcome.patch_sha256,
                jev_call_id=outcome.jev_call_id or jev_score.call_id,
                jev_evidence_class=jev_score.evidence_class,
                jev_model=jev_score.model,
                jev_pricing_basis=jev_score.pricing_basis,
                pr_action=pr_action,
                pr_url=pr_url,
                staged_packet_path=staged_packet_path,
                reason=reason,
                timestamp_utc=ts,
                dry_run=bool(config.dry_run),
            )
            append_jsonl_locked(
                ledger_path,
                receipt.to_dict(),
                idempotency_key=f"evo:{receipt.receipt_id}",
            )
            if downgraded_to_revert:
                trigger_auto_revert(
                    receipt,
                    ledger_path=ledger_path,
                    negative_ledger_path=negative_ledger_path,
                    reason=reason,
                    auto_revert_hook=config.auto_revert_hook,
                )
            elif verdict in ("REJECT", "AUTO_REVERT"):
                _record_negative_ledger_v2(
                    negative_ledger_path,
                    outcome=outcome,
                    daemon_verdict=verdict,
                    violation_type=violation_type,
                    reason=reason,
                    evidence={
                        "immutable_rails_ok": effective_rails_ok,
                        "contamination_clean": contamination_clean,
                        "max_jaccard": round(max_jaccard, 6),
                        "e_value": e_val,
                    },
                    dry_run=bool(config.dry_run),
                )
                if verdict == "AUTO_REVERT" and config.auto_revert_hook is not None:
                    config.auto_revert_hook(receipt)
            receipts.append(receipt)
            _checkpoint_cycle_state(
                outcome.candidate_id,
                completed_key=(outcome.target_path, outcome.patch_sha256)
                if outcome.target_path and outcome.patch_sha256
                else None,
            )
    except BaseException as exc:
        try:
            archive.save(archive_path)
        except Exception:
            pass
        cycle_state["status"] = "interrupted"
        cycle_state["interrupted_utc"] = utc_now_iso()
        cycle_state["error_type"] = type(exc).__name__
        cycle_state["error"] = str(exc)
        cycle_state["completed_receipt_ids"] = [r.receipt_id for r in receipts]
        cycle_state["pending_content_keys"] = list(pending_content_keys)
        cycle_state["promoted_count"] = promoted_count
        cycle_state["rejected_count"] = rejected_count
        cycle_state["deferred_count"] = deferred_count
        cycle_state["auto_reverted_count"] = auto_reverted_count
        cycle_state["total_cost_usd"] = round(total_cost_usd, 10)
        atomic_write_json(cycle_state_path, cycle_state)
        append_jsonl_locked(
            recovery_log_path,
            {"event": "cycle_interrupted", **cycle_state},
            idempotency_key=f"interrupted:{cycle_id}",
        )
        raise

    # Persist 4D MAP-Elites archive and compile subsystem summaries
    archive.save(archive_path)
    cycle_state["status"] = "completed"
    cycle_state["completed_utc"] = utc_now_iso()
    cycle_state["completed_receipt_ids"] = [r.receipt_id for r in receipts]
    cycle_state["pending_content_keys"] = []
    cycle_state["promoted_count"] = promoted_count
    cycle_state["rejected_count"] = rejected_count
    cycle_state["deferred_count"] = deferred_count
    cycle_state["auto_reverted_count"] = auto_reverted_count
    cycle_state["total_cost_usd"] = round(total_cost_usd, 10)
    atomic_write_json(cycle_state_path, cycle_state)
    map_elites_summary: dict[str, Any] = {
        "archive_path": str(archive_path),
        "stepping_stones_sampled": len(stepping_stones),
        "stepping_stone_ids": [s.candidate_id for s in stepping_stones],
        "coverage": archive.coverage_metrics().to_dict(),
    }
    final_chain = leaderboard.verify_chain()
    leaderboard_summary: dict[str, Any] = {
        "ledger_path": str(leaderboard_path),
        "release_seed": release_seed,
        "chain_valid": final_chain.valid,
        "entry_count": final_chain.entry_count,
        "head_hash": final_chain.head_hash,
        "promotions": leaderboard_promotions,
    }
    economics_summary: dict[str, Any] = {
        "bandit_arms": list(bandit.arm_ids),
        "bandit_total_steps": bandit.total_steps,
        "bandit_lambda_t": round(bandit.lambda_t, 6),
        "bandit_pareto_frontier": [pt.to_dict() for pt in bandit.pareto_frontier()],
        "cage_cal_rounds": cage_cal_rounds,
    }

    # Only count decisions consumed by subsequent runs. Merely appending a
    # timestamped receipt, deferring or replaying a rejected patch earns nothing.
    if config.emit_ledger and not config.dry_run and loop_report.integrity_ok:
        rejected = {
            rec.patch_sha256 for rec in receipts if rec.verdict in ("REJECT", "AUTO_REVERT")
        }
        blocked = (load_rejected_patch_hashes(negative_ledger_path) - prior_rejections) & rejected
        promoted = (
            final_chain.valid and leaderboard_promotions
            and final_chain.head_hash == leaderboard_promotions[-1]["head_hash"]
        )
        decision.verify_change(
            {"head": initial_head, "blocked": []},
            {"head": final_chain.head_hash if promoted else initial_head, "blocked": sorted(blocked)},
        )

    return EvolutionDaemonReport(
        schema_version=SCHEMA_VERSION,
        repo_root=str(repo_root),
        ops_dir=str(ops_dir),
        state_dir=str(state_dir),
        ledger_path=str(ledger_path),
        dry_run=config.dry_run,
        open_pr=config.open_pr,
        generations_requested=config.generations,
        generations_completed=loop_report.generations_completed,
        e_value_threshold=config.e_value_threshold,
        trace_ingestion=trace_summary,
        immutable_rails=rails_summary,
        promoted_count=promoted_count,
        rejected_count=rejected_count,
        deferred_count=deferred_count,
        auto_reverted_count=auto_reverted_count,
        total_cost_usd=round(total_cost_usd, 10),
        receipts=tuple(receipts),
        evolve_loop_integrity_ok=loop_report.integrity_ok,
        created_utc=utc_now_iso(),
        map_elites_summary=map_elites_summary,
        leaderboard_summary=leaderboard_summary,
        economics_summary=economics_summary,
        recovered_cycle=recovered_cycle,
    )


__all__ = [
    "DEFAULT_E_VALUE_THRESHOLD",
    "SCHEMA_VERSION",
    "VALID_VERDICTS",
    "EvolutionDaemonConfig",
    "EvolutionDaemonReport",
    "EvolutionLedgerReceipt",
    "ImmutableRailsCheckSummary",
    "JevScoringReceipt",
    "TraceIngestionSummary",
    "evaluate_candidate_jev_boundary",
    "ingest_production_traces",
    "run_evolution_daemon",
    "score_candidate_with_jev",
    "trigger_auto_revert",
    "verify_immutable_rails_gate",
]
