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
    get_axis_names,
)
from fractalpus.arena.pareto_archive import (
    DuplicateContentError,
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


def _build_default_baseline_receipt(
    target_root: str = ".",
    *,
    axis_ids: Sequence[int] | None = None,
) -> FrontierSuiteReceipt:
    """Create a deterministic reference FrontierSuiteReceipt for dry-run loops."""
    axis_names = get_axis_names()
    selected_ids = (
        tuple(int(a) for a in axis_ids)
        if axis_ids is not None
        else tuple(sorted(axis_names))
    )
    base_cost = estimate_hosted_jev_cost_usd(1000, 0)
    axis1_cost = 0.0 if base_cost is None else float(base_cost)
    defaults: dict[int, tuple[float, float, float]] = {
        1: (0.72, 120.0, axis1_cost),
        2: (0.74, 80.0, 0.0),
        3: (0.70, 100.0, 0.0),
    }
    axes: list[FrontierAxisResult] = []
    for aid in selected_ids:
        score, lat, cost = defaults.get(aid, (0.75, 90.0, 0.0))
        axes.append(
            FrontierAxisResult(
                axis_id=aid,
                axis_name=axis_names.get(aid, f"axis_{aid}"),
                passed=True,
                score=score,
                latency_ms=lat,
                cost_usd=cost,
                critical_ok=True,
                metrics={"synthetic_baseline": True},
            )
        )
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


def _compute_proposal_eval_signals(
    proposal: MutationProposalRecord,
) -> tuple[float, float, float, str, bool, bool, int]:
    """Compute deterministic score, latency, and cost deltas for a proposal."""
    text = proposal.after_text or ""
    text_digest = sha256_bytes(text.encode("utf-8"))
    digest_unit = (int(text_digest[:8], 16) / 0xFFFFFFFF) * 2.0 - 1.0
    has_content = bool(text.strip())
    firewall_ok = bool(proposal.firewall.allowed)
    delta_chars = int(proposal.char_budget_delta)

    structure_bonus = 0.0
    if has_content:
        lower = text.lower()
        if any(tok in lower for tok in ("guidance", "pareto", "anti-fossil", "latency", "cost")):
            structure_bonus += 0.015
        if "\n" in text:
            structure_bonus += 0.005
    bloat_penalty = min(0.25, (delta_chars - 2048) / 16384.0) if delta_chars > 2048 else 0.0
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

    return (
        net_score_shift,
        latency_shift,
        reflection_cost,
        text_digest,
        has_content,
        firewall_ok,
        delta_chars,
    )


def _artifact_kind_axis_bonus(artifact_kind: str, axis_id: int) -> float:
    if artifact_kind == "smartscript_param" and axis_id == 2:
        return 0.008
    if artifact_kind == "pcp_overlay" and axis_id == 3:
        return 0.008
    if artifact_kind == "prompt_cell" and axis_id == 1:
        return 0.008
    return 0.0


def _evaluate_single_axis(
    axis_id: int,
    base_axis: FrontierAxisResult | None,
    axis_names: Mapping[int, str],
    proposal: MutationProposalRecord,
    signals: tuple[float, float, float, str, bool, bool, int],
    generation: int,
) -> FrontierAxisResult:
    """Evaluate a single frontier axis from baseline and proposal signals."""
    net_score_shift, latency_shift, reflection_cost, text_digest, has_content, firewall_ok, delta_chars = signals
    base_score = float(base_axis.score) if base_axis is not None else 0.70
    base_lat = float(base_axis.latency_ms) if base_axis is not None else 100.0
    base_cost = float(base_axis.cost_usd) if base_axis is not None else 0.0
    axis_name = base_axis.axis_name if base_axis is not None else axis_names.get(axis_id, f"axis_{axis_id}")

    axis_score = _unit_interval(base_score + net_score_shift + _artifact_kind_axis_bonus(proposal.artifact_kind, axis_id))
    axis_latency = max(0.1, base_lat + latency_shift)
    axis_cost = base_cost + (reflection_cost if axis_id == 1 else 0.0)
    critical_ok = firewall_ok and has_content and axis_score >= 0.30
    return FrontierAxisResult(
        axis_id=axis_id,
        axis_name=axis_name,
        passed=critical_ok and axis_score >= 0.50,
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


def evaluate_candidate_on_holdout(
    proposal: MutationProposalRecord,
    *,
    generation: int = 0,
    base_receipt: FrontierSuiteReceipt | None = None,
    evaluator: HoldoutEvaluator | None = None,
    repo_root: Path | str | None = None,
    axis_ids: Sequence[int] | None = None,
) -> FrontierSuiteReceipt:
    """Evaluate a proposal via custom evaluator or deterministic receipt model."""
    if evaluator is not None:
        return evaluator(proposal, generation=generation)

    axis_names = get_axis_names()
    baseline = (
        base_receipt
        if base_receipt is not None
        else _build_default_baseline_receipt(
            target_root=str(repo_root) if repo_root is not None else ".",
            axis_ids=axis_ids,
        )
    )
    base_by_id = {int(a.axis_id): a for a in baseline.axes}
    if axis_ids is not None:
        target_axis_ids = tuple(int(a) for a in axis_ids)
    elif base_by_id:
        target_axis_ids = tuple(sorted(base_by_id))
    else:
        target_axis_ids = tuple(sorted(axis_names))

    signals = _compute_proposal_eval_signals(proposal)
    axes = [
        _evaluate_single_axis(axis_id, base_by_id.get(axis_id), axis_names, proposal, signals, generation)
        for axis_id in target_axis_ids
    ]
    total_latency = sum(a.latency_ms for a in axes)
    total_cost = sum(a.cost_usd for a in axes)
    return FrontierSuiteReceipt(
        schema_version=FRONTIER_SCHEMA_VERSION,
        target_root=str(repo_root) if repo_root is not None else baseline.target_root,
        evaluated_utc=utc_now_iso(),
        axes=axes,
        composite_pareto_score=_compute_composite([a.score for a in axes], total_latency, total_cost),
        all_critical_ok=bool(axes) and all(a.critical_ok for a in axes),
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
    retry_patch_hashes: frozenset[str] = frozenset()
    retry_content_keys: frozenset[tuple[str, str]] = frozenset()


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
    jev_model: str | None = None
    jev_status: str | None = None
    jev_input_tokens: int | None = None
    jev_output_tokens: int | None = None
    jev_fallback_reason: str | None = None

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
            "jev_model": self.jev_model,
            "jev_status": self.jev_status,
            "jev_input_tokens": self.jev_input_tokens,
            "jev_output_tokens": self.jev_output_tokens,
            "jev_fallback_reason": self.jev_fallback_reason,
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

    eval_provenance = "real" if config.evaluator is not None else "synthetic"

    def _node_eval_provenance(node: ParetoArchiveNode) -> str:
        prov = str(node.metadata.get("eval_provenance", "")).strip()
        return prov if prov else "synthetic"

    retry_patch_hashes: set[str] = set(config.retry_patch_hashes)
    retry_content_keys: set[tuple[str, str]] = set(config.retry_content_keys)

    def _is_retry_exempt(t_path: str, p_sha: str) -> bool:
        if not p_sha:
            return False
        return (t_path, p_sha) in retry_content_keys or p_sha in retry_patch_hashes

    def _consume_retry_exemption(t_path: str, p_sha: str) -> None:
        retry_content_keys.discard((t_path, p_sha))
        retry_patch_hashes.discard(p_sha)

    def _build_existing_archive_content_keys(
        nodes: Sequence[ParetoArchiveNode],
    ) -> dict[tuple[str, str, str, str], str]:
        return {
            (
                node.artifact_kind,
                node.target_path,
                node.patch_sha256,
                _node_eval_provenance(node),
            ): node.candidate_id
            for node in nodes
            if node.patch_sha256
            and not _is_retry_exempt(node.target_path, node.patch_sha256)
        }

    archive = ParetoArchive(work_dir, max_archive_size=config.max_archive_size)
    existing_nodes = archive.nodes()
    existing_archive_hashes: dict[str, str] = {
        node.candidate_id: node.patch_sha256 for node in existing_nodes
    }
    existing_archive_content_keys = _build_existing_archive_content_keys(existing_nodes)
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

        def _make_outcome(
            verdict_str: str, *, evaluated: bool, e_value: float | None = None,
            metrics_dict: dict[str, Any] | None = None,
            candidate_id: str | None = None,
        ) -> GenerationOutcome:
            return GenerationOutcome(
                generation=gen,
                candidate_id=proposal.proposal_id if candidate_id is None else candidate_id,
                parent_id=parent_id,
                target_path=proposal.target_path, artifact_kind=proposal.artifact_kind,
                patch_sha256=proposal.patch_sha256, verdict=verdict_str, evaluated=evaluated,
                e_value=e_value, jev_evidence_class=refl.evidence_class, jev_call_id=refl.call_id,
                est_cost_usd=round(gen_cost, 10), firewall_violations=fw.violations,
                metrics=metrics_dict, rationale=proposal.rationale,
                jev_model=refl.model, jev_status=refl.status,
                jev_input_tokens=refl.input_tokens, jev_output_tokens=refl.output_tokens,
                jev_fallback_reason=refl.fallback_reason,
            )

        non_dup_block = (
            fw.rail_blocked or fw.privacy_blocked or fw.eval_harness_blocked
            or fw.anti_theater_blocked or fw.char_budget_exceeded
        )
        if non_dup_block or (not fw.allowed and not fw.duplicate_rejected):
            rail_blocked_count += 1
            outcomes.append(_make_outcome("IMMUTABLE_RAIL_BLOCK", evaluated=False))
            continue

        if fw.duplicate_rejected or proposal.patch_sha256 in rejected_hashes:
            duplicate_skipped_count += 1
            outcomes.append(_make_outcome("DUPLICATE_SKIPPED", evaluated=False))
            continue

        def _resolve_candidate_id(
            cand_id: str,
            patch_sha256: str,
            content_key: tuple[str, str, str, str],
            generation_idx: int,
        ) -> tuple[str | None, str]:
            """Return (resolved_id, skip_id). resolved_id is None if duplicate."""
            if patch_sha256 and content_key in existing_archive_content_keys:
                return None, existing_archive_content_keys[content_key]
            if cand_id in existing_archive_hashes:
                disambiguated = f"{cand_id}-g{generation_idx}-{patch_sha256[:8]}"
                suffix_idx = 1
                while disambiguated in existing_archive_hashes:
                    disambiguated = f"{cand_id}-g{generation_idx}-{patch_sha256[:8]}-{suffix_idx}"
                    suffix_idx += 1
                return disambiguated, ""
            return cand_id, ""

        content_key = (
            proposal.artifact_kind,
            proposal.target_path,
            proposal.patch_sha256,
            eval_provenance,
        )
        effective_candidate_id, dup_id = _resolve_candidate_id(
            proposal.proposal_id,
            proposal.patch_sha256,
            content_key,
            gen,
        )
        if effective_candidate_id is None:
            duplicate_skipped_count += 1
            outcomes.append(
                _make_outcome(
                    "ARCHIVE_DUPLICATE_SKIP",
                    evaluated=False,
                    candidate_id=dup_id,
                )
            )
            continue

        cand_receipt = evaluate_candidate_on_holdout(
            proposal, generation=gen, base_receipt=baseline_receipt,
            evaluator=config.evaluator, repo_root=repo_root,
        )
        comparison = compare_frontier_receipts(baseline_receipt, cand_receipt, alpha=config.alpha)
        verdict = str(comparison["verdict"])
        raw_e_value = comparison.get("e_value")
        e_value = None if raw_e_value is None else float(raw_e_value)
        pareto_metrics = receipt_to_pareto_metrics(cand_receipt, char_budget_delta=proposal.char_budget_delta)
        node_meta = {
            "e_value": e_value,
            "verdict": verdict,
            "receipt_sha256": cand_receipt.receipt_sha256,
            "eval_provenance": eval_provenance,
        }

        if verdict == "AUTO_REVERT":
            node_status = "auto_reverted"
        elif verdict == "PROMOTE":
            node_status = "promoted"
        else:
            node_status = "archived_frontier"

        inserted = False
        duplicate_existing_id: str | None = None
        while not inserted:
            # Refresh archive content keys right before add_node so concurrent
            # writers proposing identical content under a different ID are caught.
            refreshed_pre = archive.nodes()
            existing_archive_hashes = {
                node.candidate_id: node.patch_sha256 for node in refreshed_pre
            }
            existing_archive_content_keys = _build_existing_archive_content_keys(
                refreshed_pre
            )
            resolved_pre_id, dup_pre_id = _resolve_candidate_id(
                proposal.proposal_id,
                proposal.patch_sha256,
                content_key,
                gen,
            )
            if resolved_pre_id is None:
                duplicate_existing_id = dup_pre_id
                break
            effective_candidate_id = resolved_pre_id
            try:
                archive.add_node(
                    candidate_id=effective_candidate_id, parent_id=parent_id, artifact_kind=proposal.artifact_kind,
                    target_path=proposal.target_path, patch_sha256=proposal.patch_sha256, metrics=pareto_metrics,
                    status=node_status, jev_call_id=refl.call_id, rationale=proposal.rationale,
                    generation=gen, metadata=node_meta, dedup_content_key=content_key,
                )
                inserted = True
            except DuplicateContentError as exc:
                duplicate_existing_id = exc.existing_candidate_id or effective_candidate_id
                break
            except ValueError as exc:
                if "Duplicate candidate_id in archive" not in str(exc):
                    raise
                refreshed_nodes = archive.nodes()
                existing_archive_hashes = {
                    node.candidate_id: node.patch_sha256 for node in refreshed_nodes
                }
                existing_archive_content_keys = _build_existing_archive_content_keys(
                    refreshed_nodes
                )
                resolved_id, dup_id = _resolve_candidate_id(
                    proposal.proposal_id,
                    proposal.patch_sha256,
                    content_key,
                    gen,
                )
                if resolved_id is None:
                    duplicate_existing_id = dup_id
                    break
                effective_candidate_id = resolved_id

        if not inserted:
            dup_cand_id = duplicate_existing_id or effective_candidate_id
            if verdict == "AUTO_REVERT":
                # Never erase critical regression evidence when a concurrent writer
                # inserted the same content while we were evaluating.
                _consume_retry_exemption(proposal.target_path, proposal.patch_sha256)
                auto_reverted_count += 1
                record_negative_ledger_entry(
                    negative_ledger_path, patch_sha256=proposal.patch_sha256, target_path=proposal.target_path,
                    reason=f"AUTO_REVERT e_value={e_value} regressions={comparison.get('critical_regressions', [])}",
                    verdict=verdict, e_value=e_value, candidate_id=dup_cand_id,
                    metadata={"generation": gen, "axis_deltas": comparison.get("axis_deltas", {}), "receipt_sha256": cand_receipt.receipt_sha256},
                )
                rejected_hashes.add(proposal.patch_sha256)
                failed_diagnostics.append({
                    "generation": gen, "candidate_id": dup_cand_id, "target_path": proposal.target_path,
                    "verdict": verdict, "e_value": e_value,
                    "critical_regressions": comparison.get("critical_regressions", []),
                    "axis_deltas": comparison.get("axis_deltas", {}),
                })
                outcomes.append(
                    _make_outcome(
                        verdict,
                        evaluated=True,
                        e_value=e_value,
                        metrics_dict=pareto_metrics.to_dict(),
                        candidate_id=dup_cand_id,
                    )
                )
            elif _is_retry_exempt(proposal.target_path, proposal.patch_sha256):
                # Previously deferred (e.g. transient judge timeout): allow a SINGLE
                # re-adjudication downstream, then consume the exemption so identical
                # proposals in subsequent generations of this run are skipped as dupes.
                _consume_retry_exemption(proposal.target_path, proposal.patch_sha256)
                if proposal.patch_sha256:
                    existing_archive_content_keys[content_key] = dup_cand_id
                if verdict == "PROMOTE":
                    promoted_count += 1
                    baseline_receipt = cand_receipt
                outcomes.append(
                    _make_outcome(
                        verdict,
                        evaluated=True,
                        e_value=e_value,
                        metrics_dict=pareto_metrics.to_dict(),
                        candidate_id=dup_cand_id,
                    )
                )
            else:
                duplicate_skipped_count += 1
                outcomes.append(
                    _make_outcome(
                        "ARCHIVE_DUPLICATE_SKIP",
                        evaluated=False,
                        candidate_id=dup_cand_id,
                    )
                )
            continue

        _consume_retry_exemption(proposal.target_path, proposal.patch_sha256)
        existing_archive_hashes[effective_candidate_id] = proposal.patch_sha256
        if proposal.patch_sha256:
            existing_archive_content_keys[content_key] = effective_candidate_id

        if verdict == "AUTO_REVERT":
            auto_reverted_count += 1
            record_negative_ledger_entry(
                negative_ledger_path, patch_sha256=proposal.patch_sha256, target_path=proposal.target_path,
                reason=f"AUTO_REVERT e_value={e_value} regressions={comparison.get('critical_regressions', [])}",
                verdict=verdict, e_value=e_value, candidate_id=effective_candidate_id,
                metadata={"generation": gen, "axis_deltas": comparison.get("axis_deltas", {}), "receipt_sha256": cand_receipt.receipt_sha256},
            )
            rejected_hashes.add(proposal.patch_sha256)
            failed_diagnostics.append({
                "generation": gen, "candidate_id": effective_candidate_id, "target_path": proposal.target_path,
                "verdict": verdict, "e_value": e_value,
                "critical_regressions": comparison.get("critical_regressions", []),
                "axis_deltas": comparison.get("axis_deltas", {}),
            })
        elif verdict == "PROMOTE":
            promoted_count += 1
            baseline_receipt = cand_receipt

        outcomes.append(
            _make_outcome(
                verdict,
                evaluated=True,
                e_value=e_value,
                metrics_dict=pareto_metrics.to_dict(),
                candidate_id=effective_candidate_id,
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


def _uniform_axis_values(
    count: int,
    value: float,
    *,
    first_value: float | None = None,
) -> tuple[float, ...]:
    """Build a dynamically sized per-axis value tuple for synthetic receipts."""
    if count <= 0:
        return ()
    if first_value is None:
        return (float(value),) * count
    return (float(first_value),) + (float(value),) * (count - 1)


def _make_receipt(
    scores: Sequence[float],
    latencies: Sequence[float],
    costs: Sequence[float],
    *,
    axis_ids: Sequence[int] | None = None,
    critical_ok: bool = True,
    target_root: str = "falsification",
) -> FrontierSuiteReceipt:
    axis_names = get_axis_names()
    count = len(scores)
    selected_ids = (
        list(int(a) for a in axis_ids)
        if axis_ids is not None
        else list(sorted(axis_names))
    )
    if len(selected_ids) > count:
        selected_ids = selected_ids[:count]
    elif len(selected_ids) < count:
        next_id = max(selected_ids, default=0) + 1
        while len(selected_ids) < count:
            selected_ids.append(next_id)
            next_id += 1

    axes = [
        FrontierAxisResult(
            axis_id=aid,
            axis_name=axis_names.get(aid, f"axis_{aid}"),
            passed=critical_ok and scores[idx] >= 0.5,
            score=float(scores[idx]),
            latency_ms=float(latencies[idx]),
            cost_usd=float(costs[idx]),
            critical_ok=critical_ok,
        )
        for idx, aid in enumerate(selected_ids)
    ]
    total_latency = sum(float(v) for v in latencies[:count])
    total_cost = sum(float(v) for v in costs[:count])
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
        jev_ok, jev_mode = False, "missing_outcome"
    else:
        fb = str(o_jev.jev_fallback_reason or "")
        client_err = o_jev.jev_status == "invalid" or fb.startswith("http_4")
        if client_err:
            jev_ok, jev_mode = False, "client_schema_error"
        elif o_jev.jev_evidence_class == "live_external_receipt":
            jev_ok = bool(o_jev.jev_call_id) and o_jev.est_cost_usd is not None
            jev_mode = "live_external_receipt"
        elif o_jev.jev_evidence_class == "deterministic_fallback":
            jev_ok, jev_mode = True, "deterministic_fallback"
        else:
            jev_ok, jev_mode = False, f"unexpected:{o_jev.jev_evidence_class}"
    checks["jev_receipt"] = {
        "passed": jev_ok,
        "evidence_class": jev_mode,
        "call_id": o_jev.jev_call_id if o_jev else None,
        "model": o_jev.jev_model if o_jev else None,
        "status": o_jev.jev_status if o_jev else None,
        "input_tokens": o_jev.jev_input_tokens if o_jev else None,
        "output_tokens": o_jev.jev_output_tokens if o_jev else None,
        "fallback_reason": o_jev.jev_fallback_reason if o_jev else None,
        "est_cost_usd": o_jev.est_cost_usd if o_jev else None,
    }

    # 2. Promote on strict Pareto improvement
    axis_count = max(1, len(get_axis_names()))
    dir_promote = base_dir / "check_2_promote"
    baseline_p = _make_receipt(
        _uniform_axis_values(axis_count, 0.62, first_value=0.60),
        _uniform_axis_values(axis_count, 130.0, first_value=150.0),
        _uniform_axis_values(axis_count, 0.0, first_value=0.002),
    )

    def _improving_eval(
        proposal: MutationProposalRecord,
        *,
        generation: int,
    ) -> FrontierSuiteReceipt:
        return _make_receipt(
            _uniform_axis_values(axis_count, 0.88),
            _uniform_axis_values(axis_count, 80.0, first_value=90.0),
            _uniform_axis_values(axis_count, 0.0, first_value=0.001),
        )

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
    baseline_r = _make_receipt(
        _uniform_axis_values(axis_count, 0.85),
        _uniform_axis_values(axis_count, 100.0),
        _uniform_axis_values(axis_count, 0.0, first_value=0.001),
    )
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
            _uniform_axis_values(axis_count, 0.35, first_value=0.40),
            _uniform_axis_values(axis_count, 350.0, first_value=300.0),
            _uniform_axis_values(axis_count, 0.0, first_value=0.01),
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
        return _make_receipt(
            _uniform_axis_values(axis_count, 0.99),
            _uniform_axis_values(axis_count, 1.0),
            _uniform_axis_values(axis_count, 0.0),
        )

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
    parser.add_argument("--work-dir", default=".ops/gepa_evolve", help="Directory for archive and ledger JSONL.")
    parser.add_argument("--repo-root", default=".", help="Repository root for trace harvesting and rail checks.")
    parser.add_argument("--generations", type=int, default=3, help="Number of evolution generations to run.")
    parser.add_argument("--alpha", type=float, default=0.05, help="Significance level for sequential e-value gate.")
    parser.add_argument("--live-jev", action="store_true", help="Enable live hosted jev-1.16.0 reflection calls.")
    parser.add_argument("--no-jev", action="store_true", help="Force deterministic offline reflection fallback.")
    parser.add_argument("--dry-run", action="store_true", help="Run dry-run loop without live Jev API calls.")
    parser.add_argument("--falsify", action="store_true", help="Run the 4-check live falsification battery.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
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
