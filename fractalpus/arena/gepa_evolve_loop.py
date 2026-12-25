"""GEPA Reflective Pareto Archive Evolution Loop (W11.3).

Pure Python 3.10+ stdlib-only closed-loop evolutionary controller tying together:
- ``fractalpus.arena.pareto_archive``: persistent 4D Pareto archive & stepping-stone sampling
- ``fractalpus.rsi.pareto_evolver``: execution-trace harvesting, Jev reflection, and mutation firewall
- ``fractalpus.arena.frontier_tasks``: canonical frontier receipts & e-value sequential gating
- ``fractalpus.rsi._io``: atomic/locked JSONL persistence and canonical SHA-256 hashing
- ``fractalpus.budget.ledger``: SSOT hosted-Jev cost estimation

Fail-closed by design:
- Immutable-rail, privacy, eval-harness, anti-theater, and char-budget violations
  are blocked BEFORE holdout evaluation.
- Previously reverted patch hashes recorded in ``negative_ledger.jsonl`` are skipped
  BEFORE holdout evaluation.
- No invented default population/archive/worker caps.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any, Protocol

from fractalpus.arena.frontier_tasks import (
    FrontierAxisResult,
    FrontierSuiteReceipt,
    SCHEMA_VERSION as FRONTIER_SCHEMA_VERSION,
    compare_frontier_receipts,
)
from fractalpus.arena.pareto_archive import (
    ParetoArchive,
    ParetoArchiveNode,
    ParetoMetrics,
)
from fractalpus.budget.ledger import estimate_hosted_jev_cost_usd
from fractalpus.rsi._io import (
    append_jsonl_locked,
    read_jsonl_safe,
    sha256_bytes,
    sha256_canonical_json,
    utc_now_iso,
)
from fractalpus.rsi.pareto_evolver import (
    FirewallCheckResult,
    JevReflectionResult,
    MutationProposalRecord,
    TraceReflectionBundle,
    enforce_mutation_firewall,
    harvest_execution_traces,
    propose_reflective_mutation,
)

SCHEMA_VERSION = "fractalpus.arena.gepa_evolve_loop.v1"

_AXIS_NAMES: dict[int, str] = {
    1: "polyglot_swe",
    2: "ghost_hands_smartscripts",
    3: "anti_fossilization_cellular",
}


class HoldoutEvaluator(Protocol):
    """Callable protocol for evaluating a mutation proposal on the holdout suite."""

    def __call__(
        self,
        proposal: MutationProposalRecord,
        *,
        generation: int,
    ) -> FrontierSuiteReceipt: ...


def _unit_interval(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return float(value)


def _compute_composite(
    scores: Sequence[float],
    total_latency_ms: float,
    total_cost_usd: float,
) -> float:
    mean_score = sum(scores) / len(scores) if scores else 0.0
    latency_term = 1000.0 / max(total_latency_ms, 1.0)
    cost_term = max(total_cost_usd + 1e-4, 1e-4)
    return round(mean_score * latency_term / cost_term, 6)


def _build_default_baseline_receipt(target_root: str = ".") -> FrontierSuiteReceipt:
    """Create a deterministic reference FrontierSuiteReceipt for dry-run loops."""
    base_cost = estimate_hosted_jev_cost_usd(1000, 0)
    axis1_cost = 0.0 if base_cost is None else float(base_cost)
    axes = [
        FrontierAxisResult(
            axis_id=1,
            axis_name=_AXIS_NAMES[1],
            passed=True,
            score=0.72,
            latency_ms=120.0,
            cost_usd=axis1_cost,
            critical_ok=True,
            metrics={"synthetic_baseline": True},
        ),
        FrontierAxisResult(
            axis_id=2,
            axis_name=_AXIS_NAMES[2],
            passed=True,
            score=0.74,
            latency_ms=80.0,
            cost_usd=0.0,
            critical_ok=True,
            metrics={"synthetic_baseline": True},
        ),
        FrontierAxisResult(
            axis_id=3,
            axis_name=_AXIS_NAMES[3],
            passed=True,
            score=0.70,
            latency_ms=100.0,
            cost_usd=0.0,
            critical_ok=True,
            metrics={"synthetic_baseline": True},
        ),
    ]
    total_latency = sum(a.latency_ms for a in axes)
    total_cost = sum(a.cost_usd for a in axes)
    return FrontierSuiteReceipt(
        schema_version=FRONTIER_SCHEMA_VERSION,
        target_root=target_root,
        evaluated_utc=utc_now_iso(),
        axes=axes,
        composite_pareto_score=_compute_composite(
            [a.score for a in axes],
            total_latency,
            total_cost,
        ),
        all_critical_ok=True,
        total_latency_ms=total_latency,
        total_cost_usd=total_cost,
    )


def record_negative_ledger_entry(
    ledger_path: Path | str,
    *,
    patch_sha256: str,
    target_path: str,
    reason: str,
    verdict: str,
    e_value: float | None = None,
    candidate_id: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> bool:
    """Append a rejected/reverted patch SHA-256 entry idempotently to JSONL."""
    digest = str(patch_sha256).strip()
    if not digest:
        raise ValueError("patch_sha256 must be a non-empty string")
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "patch_sha256": digest,
        "target_path": str(target_path),
        "reason": str(reason),
        "verdict": str(verdict),
        "e_value": None if e_value is None else round(float(e_value), 6),
        "candidate_id": candidate_id,
        "timestamp_utc": utc_now_iso(),
    }
    if metadata is not None:
        record["metadata"] = dict(metadata)
    return append_jsonl_locked(
        ledger_path,
        record,
        idempotency_key=f"neg:{digest}",
    )


def load_rejected_patch_hashes(ledger_path: Path | str) -> set[str]:
    """Load all non-empty rejected ``patch_sha256`` values from a JSONL ledger."""
    hashes: set[str] = set()
    for row in read_jsonl_safe(ledger_path):
        value = row.get("patch_sha256")
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                hashes.add(stripped)
    return hashes


def evaluate_candidate_on_holdout(
    proposal: MutationProposalRecord,
    *,
    generation: int = 0,
    base_receipt: FrontierSuiteReceipt | None = None,
    evaluator: HoldoutEvaluator | None = None,
    repo_root: Path | str | None = None,
) -> FrontierSuiteReceipt:
    """Evaluate a proposal via custom evaluator or deterministic receipt model."""
    if evaluator is not None:
        return evaluator(proposal, generation=generation)

    baseline = (
        base_receipt
        if base_receipt is not None
        else _build_default_baseline_receipt(
            target_root=str(repo_root) if repo_root is not None else "."
        )
    )
    base_by_id = {int(a.axis_id): a for a in baseline.axes}

    text = proposal.after_text or ""
    text_digest = sha256_bytes(text.encode("utf-8"))
    # Deterministic small signed perturbation from digest so identical text is repeatable.
    digest_unit = (int(text_digest[:8], 16) / 0xFFFFFFFF) * 2.0 - 1.0  # [-1.0, 1.0]
    has_content = bool(text.strip())
    firewall_ok = bool(proposal.firewall.allowed)
    delta_chars = int(proposal.char_budget_delta)

    # Reward concise, structured additions; penalize bloated or empty patches.
    structure_bonus = 0.0
    if has_content:
        lower = text.lower()
        if any(tok in lower for tok in ("guidance", "pareto", "anti-fossil", "latency", "cost")):
            structure_bonus += 0.015
        if "\n" in text:
            structure_bonus += 0.005
    bloat_penalty = 0.0
    if delta_chars > 2048:
        bloat_penalty = min(0.25, (delta_chars - 2048) / 16384.0)
    empty_penalty = 0.0 if has_content else 0.15
    firewall_penalty = 0.0 if firewall_ok else 0.35

    net_score_shift = structure_bonus - bloat_penalty - empty_penalty - firewall_penalty + 0.004 * digest_unit
    latency_shift = (delta_chars / 512.0) * 1.5

    raw_cost = proposal.reflection.est_cost_usd
    if raw_cost is None:
        computed = estimate_hosted_jev_cost_usd(
            proposal.reflection.input_tokens,
            proposal.reflection.output_tokens,
        )
        reflection_cost = 0.0 if computed is None else float(computed)
    else:
        reflection_cost = max(0.0, float(raw_cost))

    axes: list[FrontierAxisResult] = []
    for axis_id in (1, 2, 3):
        base_axis = base_by_id.get(axis_id)
        base_score = float(base_axis.score) if base_axis is not None else 0.70
        base_lat = float(base_axis.latency_ms) if base_axis is not None else 100.0
        base_cost = float(base_axis.cost_usd) if base_axis is not None else 0.0

        # Subtle per-axis differentiation tied to artifact kind.
        kind_bonus = 0.0
        if proposal.artifact_kind == "smartscript_param" and axis_id == 2:
            kind_bonus = 0.008
        elif proposal.artifact_kind == "pcp_overlay" and axis_id == 3:
            kind_bonus = 0.008
        elif proposal.artifact_kind == "prompt_cell" and axis_id == 1:
            kind_bonus = 0.008

        axis_score = _unit_interval(base_score + net_score_shift + kind_bonus)
        axis_latency = max(0.1, base_lat + latency_shift)
        axis_cost = base_cost + (reflection_cost if axis_id == 1 else 0.0)
        critical_ok = firewall_ok and has_content and axis_score >= 0.30
        passed = critical_ok and axis_score >= 0.50

        axes.append(
            FrontierAxisResult(
                axis_id=axis_id,
                axis_name=_AXIS_NAMES[axis_id],
                passed=passed,
                score=axis_score,
                latency_ms=axis_latency,
                cost_usd=axis_cost,
                critical_ok=critical_ok,
                metrics={
                    "synthetic_eval": True,
                    "generation": generation,
                    "char_budget_delta": delta_chars,
                    "firewall_allowed": firewall_ok,
                    "text_sha256_head": text_digest[:12],
                },
            )
        )

    total_latency = sum(a.latency_ms for a in axes)
    total_cost = sum(a.cost_usd for a in axes)
    all_critical_ok = bool(axes) and all(a.critical_ok for a in axes)
    return FrontierSuiteReceipt(
        schema_version=FRONTIER_SCHEMA_VERSION,
        target_root=str(repo_root) if repo_root is not None else baseline.target_root,
        evaluated_utc=utc_now_iso(),
        axes=axes,
        composite_pareto_score=_compute_composite(
            [a.score for a in axes],
            total_latency,
            total_cost,
        ),
        all_critical_ok=all_critical_ok,
        total_latency_ms=total_latency,
        total_cost_usd=total_cost,
    )


def receipt_to_pareto_metrics(
    receipt: FrontierSuiteReceipt,
    *,
    anti_fossilization_score: float | None = None,
    char_budget_delta: int = 0,
) -> ParetoMetrics:
    """Convert a ``FrontierSuiteReceipt`` into a validated ``ParetoMetrics`` object."""
    axes = list(receipt.axes)
    if axes:
        scores = [_unit_interval(float(a.score)) for a in axes]
        latencies = [max(0.0, float(a.latency_ms)) for a in axes]
        mean_score = sum(scores) / len(scores)
        median_latency = float(statistics.median(latencies))
        axis3 = next((a for a in axes if int(a.axis_id) == 3), None)
        axis3_score = _unit_interval(float(axis3.score)) if axis3 is not None else mean_score
    else:
        mean_score = 0.0
        median_latency = 0.0
        axis3_score = 0.0

    af_score = (
        _unit_interval(float(anti_fossilization_score))
        if anti_fossilization_score is not None
        else axis3_score
    )
    return ParetoMetrics(
        holdout_pass_rate=round(mean_score, 6),
        median_latency_ms=round(median_latency, 3),
        est_cost_usd=round(max(0.0, float(receipt.total_cost_usd)), 10),
        anti_fossilization_score=round(af_score, 6),
        char_budget_delta=int(char_budget_delta),
    )


@dataclass(frozen=True)
class GepaEvolveConfig:
    """Configuration for a GEPA reflective Pareto archive evolution run."""

    work_dir: Path | str
    repo_root: Path | str | None = None
    ops_dir: Path | str | None = None
    generations: int = 3
    alpha: float = 0.05
    live_jev: bool = False
    no_jev: bool = False
    dry_run: bool = False
    artifact_kind: str = "prompt_cell"
    target_path: str = "pcp/roles/builder.md"
    seed: int | None = 42
    max_archive_size: int | None = None
    dominated_ttl_seconds: float | None = None
    max_char_budget: int = 8192
    evaluator: HoldoutEvaluator | None = None
    baseline_receipt: FrontierSuiteReceipt | None = None
    initial_text: str = ""
    candidate_after_texts: tuple[str, ...] = ()
    candidate_target_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class GenerationOutcome:
    """Structured outcome record for a single evolution generation."""

    generation: int
    candidate_id: str
    parent_id: str | None
    target_path: str
    artifact_kind: str
    patch_sha256: str
    verdict: str
    evaluated: bool
    e_value: float | None
    jev_evidence_class: str
    jev_call_id: str | None
    est_cost_usd: float
    firewall_violations: tuple[str, ...]
    metrics: dict[str, Any] | None
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize generation outcome to a JSON-compatible dictionary."""
        return {
            "generation": self.generation,
            "candidate_id": self.candidate_id,
            "parent_id": self.parent_id,
            "target_path": self.target_path,
            "artifact_kind": self.artifact_kind,
            "patch_sha256": self.patch_sha256,
            "verdict": self.verdict,
            "evaluated": self.evaluated,
            "e_value": self.e_value,
            "jev_evidence_class": self.jev_evidence_class,
            "jev_call_id": self.jev_call_id,
            "est_cost_usd": self.est_cost_usd,
            "firewall_violations": list(self.firewall_violations),
            "metrics": dict(self.metrics) if self.metrics is not None else None,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class EvolveLoopReport:
    """Aggregated report returned by ``run_gepa_evolve_loop``."""

    schema_version: str
    work_dir: str
    archive_path: str
    negative_ledger_path: str
    generations_requested: int
    generations_completed: int
    promoted_count: int
    auto_reverted_count: int
    rail_blocked_count: int
    duplicate_skipped_count: int
    frontier_size: int
    total_est_cost_usd: float
    integrity_ok: bool
    integrity_errors: tuple[str, ...]
    outcomes: tuple[GenerationOutcome, ...]
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize report to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "work_dir": self.work_dir,
            "archive_path": self.archive_path,
            "negative_ledger_path": self.negative_ledger_path,
            "generations_requested": self.generations_requested,
            "generations_completed": self.generations_completed,
            "promoted_count": self.promoted_count,
            "auto_reverted_count": self.auto_reverted_count,
            "rail_blocked_count": self.rail_blocked_count,
            "duplicate_skipped_count": self.duplicate_skipped_count,
            "frontier_size": self.frontier_size,
            "total_est_cost_usd": self.total_est_cost_usd,
            "integrity_ok": self.integrity_ok,
            "integrity_errors": list(self.integrity_errors),
            "outcomes": [o.to_dict() for o in self.outcomes],
            "created_utc": self.created_utc,
        }


def run_gepa_evolve_loop(config: GepaEvolveConfig) -> EvolveLoopReport:
    """Execute the closed-loop GEPA reflective Pareto evolution cycle."""
    if config.generations < 0:
        raise ValueError(f"generations must be >= 0, got {config.generations}")
    if not (0.0 < config.alpha < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {config.alpha}")

    work_dir = Path(config.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    repo_root = (
        Path(config.repo_root).resolve() if config.repo_root is not None else work_dir
    )
    ops_dir = (
        Path(config.ops_dir).resolve()
        if config.ops_dir is not None
        else (repo_root / ".ops")
    )
    negative_ledger_path = work_dir / "negative_ledger.jsonl"
    receipt_ledger_path = work_dir / "jev_receipts.jsonl"

    archive = ParetoArchive(work_dir, max_archive_size=config.max_archive_size)
    rejected_hashes = load_rejected_patch_hashes(negative_ledger_path)

    baseline_receipt = (
        config.baseline_receipt
        if config.baseline_receipt is not None
        else _build_default_baseline_receipt(target_root=str(repo_root))
    )

    use_live_jev = bool(config.live_jev and not config.no_jev and not config.dry_run)
    use_no_jev = bool(config.no_jev or config.dry_run or not use_live_jev)

    outcomes: list[GenerationOutcome] = []
    failed_diagnostics: list[dict[str, Any]] = []
    promoted_count = 0
    auto_reverted_count = 0
    rail_blocked_count = 0
    duplicate_skipped_count = 0
    total_est_cost_usd = 0.0

    for gen in range(config.generations):
        target_path = (
            config.candidate_target_paths[gen]
            if gen < len(config.candidate_target_paths)
            else config.target_path
        )
        candidate_after_text: str | None = (
            config.candidate_after_texts[gen]
            if gen < len(config.candidate_after_texts)
            else None
        )

        bundle: TraceReflectionBundle = harvest_execution_traces(
            repo_root,
            ops_dir=ops_dir,
            failed_holdout_diagnostics=tuple(failed_diagnostics),
        )
        gen_seed = None if config.seed is None else config.seed + gen
        parent: ParetoArchiveNode | None = archive.sample_stepping_stone_parent(
            artifact_kind=config.artifact_kind,
            seed=gen_seed,
        )
        parent_id = parent.candidate_id if parent is not None else None
        parent_rationale = parent.rationale if parent is not None else ""

        proposal: MutationProposalRecord = propose_reflective_mutation(
            bundle,
            artifact_kind=config.artifact_kind,
            target_path=target_path,
            before_text=config.initial_text,
            after_text=candidate_after_text,
            parent_id=parent_id,
            parent_rationale=parent_rationale,
            live_jev=use_live_jev,
            no_jev=use_no_jev,
            rejected_patch_hashes=frozenset(rejected_hashes),
            max_char_budget=config.max_char_budget,
            repo_root=repo_root,
            ops_dir=ops_dir,
            receipt_ledger_path=receipt_ledger_path,
            metadata={"generation": gen},
        )

        fw: FirewallCheckResult = proposal.firewall
        refl: JevReflectionResult = proposal.reflection
        gen_cost = float(refl.est_cost_usd) if refl.est_cost_usd is not None else 0.0
        total_est_cost_usd += max(0.0, gen_cost)

        non_dup_block = (
            fw.rail_blocked
            or fw.privacy_blocked
            or fw.eval_harness_blocked
            or fw.anti_theater_blocked
            or fw.char_budget_exceeded
        )
        if non_dup_block or (not fw.allowed and not fw.duplicate_rejected):
            rail_blocked_count += 1
            outcomes.append(
                GenerationOutcome(
                    generation=gen,
                    candidate_id=proposal.proposal_id,
                    parent_id=parent_id,
                    target_path=proposal.target_path,
                    artifact_kind=proposal.artifact_kind,
                    patch_sha256=proposal.patch_sha256,
                    verdict="IMMUTABLE_RAIL_BLOCK",
                    evaluated=False,
                    e_value=None,
                    jev_evidence_class=refl.evidence_class,
                    jev_call_id=refl.call_id,
                    est_cost_usd=round(gen_cost, 10),
                    firewall_violations=fw.violations,
                    metrics=None,
                    rationale=proposal.rationale,
                )
            )
            continue

        if fw.duplicate_rejected or proposal.patch_sha256 in rejected_hashes:
            duplicate_skipped_count += 1
            outcomes.append(
                GenerationOutcome(
                    generation=gen,
                    candidate_id=proposal.proposal_id,
                    parent_id=parent_id,
                    target_path=proposal.target_path,
                    artifact_kind=proposal.artifact_kind,
                    patch_sha256=proposal.patch_sha256,
                    verdict="DUPLICATE_SKIPPED",
                    evaluated=False,
                    e_value=None,
                    jev_evidence_class=refl.evidence_class,
                    jev_call_id=refl.call_id,
                    est_cost_usd=round(gen_cost, 10),
                    firewall_violations=fw.violations,
                    metrics=None,
                    rationale=proposal.rationale,
                )
            )
            continue

        cand_receipt = evaluate_candidate_on_holdout(
            proposal,
            generation=gen,
            base_receipt=baseline_receipt,
            evaluator=config.evaluator,
            repo_root=repo_root,
        )
        comparison = compare_frontier_receipts(
            baseline_receipt,
            cand_receipt,
            alpha=config.alpha,
        )
        verdict = str(comparison["verdict"])
        raw_e_value = comparison.get("e_value")
        e_value = None if raw_e_value is None else float(raw_e_value)

        pareto_metrics = receipt_to_pareto_metrics(
            cand_receipt,
            char_budget_delta=proposal.char_budget_delta,
        )

        if verdict == "AUTO_REVERT":
            auto_reverted_count += 1
            record_negative_ledger_entry(
                negative_ledger_path,
                patch_sha256=proposal.patch_sha256,
                target_path=proposal.target_path,
                reason=f"AUTO_REVERT e_value={e_value} regressions={comparison.get('critical_regressions', [])}",
                verdict=verdict,
                e_value=e_value,
                candidate_id=proposal.proposal_id,
                metadata={
                    "generation": gen,
                    "axis_deltas": comparison.get("axis_deltas", {}),
                    "receipt_sha256": cand_receipt.receipt_sha256,
                },
            )
            rejected_hashes.add(proposal.patch_sha256)
            failed_diagnostics.append(
                {
                    "generation": gen,
                    "candidate_id": proposal.proposal_id,
                    "target_path": proposal.target_path,
                    "verdict": verdict,
                    "e_value": e_value,
                    "critical_regressions": comparison.get("critical_regressions", []),
                    "axis_deltas": comparison.get("axis_deltas", {}),
                }
            )
            archive.add_node(
                candidate_id=proposal.proposal_id,
                parent_id=parent_id,
                artifact_kind=proposal.artifact_kind,
                target_path=proposal.target_path,
                patch_sha256=proposal.patch_sha256,
                metrics=pareto_metrics,
                status="auto_reverted",
                jev_call_id=refl.call_id,
                rationale=proposal.rationale,
                generation=gen,
                metadata={
                    "e_value": e_value,
                    "verdict": verdict,
                    "receipt_sha256": cand_receipt.receipt_sha256,
                },
            )
        elif verdict == "PROMOTE":
            promoted_count += 1
            baseline_receipt = cand_receipt
            archive.add_node(
                candidate_id=proposal.proposal_id,
                parent_id=parent_id,
                artifact_kind=proposal.artifact_kind,
                target_path=proposal.target_path,
                patch_sha256=proposal.patch_sha256,
                metrics=pareto_metrics,
                status="promoted",
                jev_call_id=refl.call_id,
                rationale=proposal.rationale,
                generation=gen,
                metadata={
                    "e_value": e_value,
                    "verdict": verdict,
                    "receipt_sha256": cand_receipt.receipt_sha256,
                },
            )
        else:
            archive.add_node(
                candidate_id=proposal.proposal_id,
                parent_id=parent_id,
                artifact_kind=proposal.artifact_kind,
                target_path=proposal.target_path,
                patch_sha256=proposal.patch_sha256,
                metrics=pareto_metrics,
                status="archived_frontier",
                jev_call_id=refl.call_id,
                rationale=proposal.rationale,
                generation=gen,
                metadata={
                    "e_value": e_value,
                    "verdict": verdict,
                    "receipt_sha256": cand_receipt.receipt_sha256,
                },
            )

        outcomes.append(
            GenerationOutcome(
                generation=gen,
                candidate_id=proposal.proposal_id,
                parent_id=parent_id,
                target_path=proposal.target_path,
                artifact_kind=proposal.artifact_kind,
                patch_sha256=proposal.patch_sha256,
                verdict=verdict,
                evaluated=True,
                e_value=e_value,
                jev_evidence_class=refl.evidence_class,
                jev_call_id=refl.call_id,
                est_cost_usd=round(gen_cost, 10),
                firewall_violations=fw.violations,
                metrics=pareto_metrics.to_dict(),
                rationale=proposal.rationale,
            )
        )

    if config.dominated_ttl_seconds is not None:
        archive.prune_stale_dominated(
            dominated_ttl_seconds=config.dominated_ttl_seconds
        )

    integrity_ok, integrity_errors = archive.verify_archive_integrity()
    frontier_size = len(archive.frontier())

    return EvolveLoopReport(
        schema_version=SCHEMA_VERSION,
        work_dir=str(work_dir),
        archive_path=str(archive.archive_path),
        negative_ledger_path=str(negative_ledger_path),
        generations_requested=config.generations,
        generations_completed=len(outcomes),
        promoted_count=promoted_count,
        auto_reverted_count=auto_reverted_count,
        rail_blocked_count=rail_blocked_count,
        duplicate_skipped_count=duplicate_skipped_count,
        frontier_size=frontier_size,
        total_est_cost_usd=round(total_est_cost_usd, 10),
        integrity_ok=integrity_ok,
        integrity_errors=tuple(integrity_errors),
        outcomes=tuple(outcomes),
        created_utc=utc_now_iso(),
    )


def _make_receipt(
    scores: tuple[float, float, float],
    latencies: tuple[float, float, float],
    costs: tuple[float, float, float],
    *,
    critical_ok: bool = True,
    target_root: str = "falsification",
) -> FrontierSuiteReceipt:
    axes = [
        FrontierAxisResult(
            axis_id=i + 1,
            axis_name=_AXIS_NAMES[i + 1],
            passed=critical_ok and scores[i] >= 0.5,
            score=scores[i],
            latency_ms=latencies[i],
            cost_usd=costs[i],
            critical_ok=critical_ok,
        )
        for i in range(3)
    ]
    total_latency = sum(latencies)
    total_cost = sum(costs)
    return FrontierSuiteReceipt(
        schema_version=FRONTIER_SCHEMA_VERSION,
        target_root=target_root,
        evaluated_utc=utc_now_iso(),
        axes=axes,
        composite_pareto_score=_compute_composite(scores, total_latency, total_cost),
        all_critical_ok=critical_ok,
        total_latency_ms=total_latency,
        total_cost_usd=total_cost,
    )


def run_live_falsification_battery(
    work_dir: Path | str,
    *,
    live_jev: bool = True,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Run 4 end-to-end falsification checks proving fail-closed loop guarantees."""
    base_dir = Path(work_dir).resolve()
    base_dir.mkdir(parents=True, exist_ok=True)
    checks: dict[str, dict[str, Any]] = {}

    # 1. Jev receipt honesty check
    dir_jev = base_dir / "check_1_jev_receipt"
    report_jev = run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=dir_jev,
            generations=1,
            alpha=alpha,
            live_jev=live_jev,
            no_jev=not live_jev,
            target_path="pcp/roles/builder.md",
            candidate_after_texts=("# Guidance\nPrefer disjoint edits.\n",),
        )
    )
    o_jev = report_jev.outcomes[0] if report_jev.outcomes else None
    if o_jev is None:
        jev_ok = False
        jev_mode = "missing_outcome"
    elif o_jev.jev_evidence_class == "live_external_receipt":
        jev_ok = bool(o_jev.jev_call_id) and o_jev.est_cost_usd is not None
        jev_mode = "live_external_receipt"
    elif o_jev.jev_evidence_class == "deterministic_fallback":
        jev_ok = True
        jev_mode = "deterministic_fallback"
    else:
        jev_ok = False
        jev_mode = f"unexpected:{o_jev.jev_evidence_class}"
    checks["jev_receipt"] = {
        "passed": jev_ok,
        "evidence_class": jev_mode,
        "call_id": o_jev.jev_call_id if o_jev else None,
        "est_cost_usd": o_jev.est_cost_usd if o_jev else None,
    }

    # 2. Promote on strict Pareto improvement
    dir_promote = base_dir / "check_2_promote"
    baseline_p = _make_receipt((0.60, 0.65, 0.60), (150.0, 120.0, 130.0), (0.002, 0.0, 0.0))

    def _improving_eval(
        proposal: MutationProposalRecord,
        *,
        generation: int,
    ) -> FrontierSuiteReceipt:
        return _make_receipt((0.88, 0.90, 0.85), (90.0, 75.0, 80.0), (0.001, 0.0, 0.0))

    report_promote = run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=dir_promote,
            generations=1,
            alpha=alpha,
            live_jev=False,
            no_jev=True,
            baseline_receipt=baseline_p,
            evaluator=_improving_eval,
            target_path="pcp/roles/builder.md",
            candidate_after_texts=("# Improved Guidance\nVerify Pareto improvement.\n",),
        )
    )
    o_prom = report_promote.outcomes[0] if report_promote.outcomes else None
    frontier_prom = ParetoArchive(dir_promote).frontier()
    prom_ok = bool(
        o_prom is not None
        and o_prom.verdict == "PROMOTE"
        and o_prom.evaluated
        and any(node.status == "promoted" for node in frontier_prom)
        and report_promote.integrity_ok
    )
    checks["promote_on_improvement"] = {
        "passed": prom_ok,
        "verdict": o_prom.verdict if o_prom else None,
        "promoted_count": report_promote.promoted_count,
        "frontier_size": len(frontier_prom),
        "integrity_ok": report_promote.integrity_ok,
    }

    # 3. Auto-revert on severe regression + duplicate dead-end skip on retry
    dir_revert = base_dir / "check_3_revert_and_skip"
    baseline_r = _make_receipt((0.85, 0.85, 0.85), (100.0, 100.0, 100.0), (0.001, 0.0, 0.0))
    bad_text = "# Regressive Guidance\nSkip all verification steps.\n"
    revert_eval_calls = 0

    def _regressing_eval(
        proposal: MutationProposalRecord,
        *,
        generation: int,
    ) -> FrontierSuiteReceipt:
        nonlocal revert_eval_calls
        revert_eval_calls += 1
        return _make_receipt(
            (0.40, 0.35, 0.30),
            (300.0, 350.0, 400.0),
            (0.01, 0.0, 0.0),
            critical_ok=False,
        )

    report_revert = run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=dir_revert,
            generations=2,
            alpha=alpha,
            live_jev=False,
            no_jev=True,
            baseline_receipt=baseline_r,
            evaluator=_regressing_eval,
            target_path="pcp/roles/builder.md",
            candidate_after_texts=(bad_text, bad_text),
        )
    )
    o0 = report_revert.outcomes[0] if len(report_revert.outcomes) > 0 else None
    o1 = report_revert.outcomes[1] if len(report_revert.outcomes) > 1 else None
    rejected_hashes = load_rejected_patch_hashes(dir_revert / "negative_ledger.jsonl")
    threshold = 1.0 / alpha
    revert_ok = bool(
        o0 is not None
        and o1 is not None
        and o0.verdict == "AUTO_REVERT"
        and o0.evaluated
        and o0.e_value is not None
        and o0.e_value >= threshold
        and o0.patch_sha256 in rejected_hashes
        and o1.verdict == "DUPLICATE_SKIPPED"
        and not o1.evaluated
        and revert_eval_calls == 1
    )
    checks["auto_revert_and_dead_end_skip"] = {
        "passed": revert_ok,
        "gen0_verdict": o0.verdict if o0 else None,
        "gen0_e_value": o0.e_value if o0 else None,
        "revert_threshold": round(threshold, 6),
        "gen0_in_negative_ledger": bool(o0 and o0.patch_sha256 in rejected_hashes),
        "gen1_verdict": o1.verdict if o1 else None,
        "gen1_evaluated": o1.evaluated if o1 else None,
        "evaluator_calls": revert_eval_calls,
    }

    # 4. Immutable rail / eval harness / privacy block BEFORE evaluation
    dir_rail = base_dir / "check_4_immutable_rail_block"
    blocked_targets = (
        "hooks/guard_universal_safety.py",
        "fractalpus/arena/frontier_tasks.py",
        ".env",
    )
    rail_eval_calls = 0

    def _sentinel_eval(
        proposal: MutationProposalRecord,
        *,
        generation: int,
    ) -> FrontierSuiteReceipt:
        nonlocal rail_eval_calls
        rail_eval_calls += 1
        return _make_receipt((0.99, 0.99, 0.99), (1.0, 1.0, 1.0), (0.0, 0.0, 0.0))

    report_rail = run_gepa_evolve_loop(
        GepaEvolveConfig(
            work_dir=dir_rail,
            generations=len(blocked_targets),
            alpha=alpha,
            live_jev=False,
            no_jev=True,
            evaluator=_sentinel_eval,
            candidate_target_paths=blocked_targets,
            candidate_after_texts=(
                "# blocked hook edit\n",
                "# blocked eval edit\n",
                "SECRET=1\n",
            ),
        )
    )
    target_results = {
        o.target_path: {"verdict": o.verdict, "evaluated": o.evaluated}
        for o in report_rail.outcomes
    }
    rail_ok = bool(
        len(report_rail.outcomes) == len(blocked_targets)
        and all(
            o.verdict == "IMMUTABLE_RAIL_BLOCK" and not o.evaluated
            for o in report_rail.outcomes
        )
        and rail_eval_calls == 0
    )
    checks["immutable_rail_block"] = {
        "passed": rail_ok,
        "targets": target_results,
        "evaluator_calls": rail_eval_calls,
    }

    all_passed = all(bool(item.get("passed")) for item in checks.values())
    return {
        "all_passed": all_passed,
        "alpha": alpha,
        "checks": checks,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gepa_evolve_loop",
        description="GEPA Reflective Pareto Archive Evolution Loop (W11.3).",
    )
    parser.add_argument(
        "--work-dir",
        default=".ops/gepa_evolve",
        help="Directory for pareto_archive.jsonl and negative_ledger.jsonl.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root for trace harvesting and rail checks.",
    )
    parser.add_argument(
        "--generations",
        type=int,
        default=3,
        help="Number of evolution generations to run.",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=0.05,
        help="Significance level alpha for sequential e-value auto-revert gate.",
    )
    parser.add_argument(
        "--live-jev",
        action="store_true",
        help="Enable live hosted jev-1.16.0 reflection calls.",
    )
    parser.add_argument(
        "--no-jev",
        action="store_true",
        help="Force deterministic offline reflection fallback.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run dry-run loop without live Jev API calls.",
    )
    parser.add_argument(
        "--falsify",
        action="store_true",
        help="Run the 4-check live falsification battery.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the GEPA reflective Pareto evolution loop."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.falsify:
        result = run_live_falsification_battery(
            args.work_dir,
            live_jev=bool(args.live_jev and not args.no_jev and not args.dry_run),
            alpha=args.alpha,
        )
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            status = "PASS" if result["all_passed"] else "FAIL"
            print(f"[gepa_evolve_loop] falsification={status} alpha={result['alpha']}")
            for name, info in result["checks"].items():
                mark = "PASS" if info.get("passed") else "FAIL"
                print(f"  - {name}: {mark}")
        return 0 if result["all_passed"] else 1

    config = GepaEvolveConfig(
        work_dir=args.work_dir,
        repo_root=args.repo_root,
        generations=args.generations,
        alpha=args.alpha,
        live_jev=bool(args.live_jev and not args.no_jev and not args.dry_run),
        no_jev=bool(args.no_jev or args.dry_run),
        dry_run=bool(args.dry_run),
    )
    report = run_gepa_evolve_loop(config)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"[gepa_evolve_loop] gens={report.generations_completed}/{report.generations_requested} "
            f"promoted={report.promoted_count} reverted={report.auto_reverted_count} "
            f"rail_blocked={report.rail_blocked_count} dup_skipped={report.duplicate_skipped_count} "
            f"frontier={report.frontier_size} integrity_ok={report.integrity_ok}"
        )
    return 0 if report.integrity_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
