"""Cellular CLI command: ``fractalpus frontier-evolution`` (Pillar F2 Frontier Evolution)."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
import tempfile
from typing import Any

from fractalpus.arena_v2.coevolving_shadow_ring import (
    HOLDOUT_SEAL_SHA256,
    CoevolvingShadowRing,
    HoldoutIsolationViolation,
    ShadowRingConfig,
)
from fractalpus.arena_v2.cross_family_pareto_arena import (
    CandidateEvaluation,
    CrossFamilyParetoArena,
    FixedBudgetSpec,
    lcb_dominates,
    paired_bootstrap_ci,
    resolve_configured_families,
)
from fractalpus.arena_v2.eval_firewall import (
    EvalFirewall,
    EvalFirewallConfig,
    MutantCandidate,
    NegativeLedgerStore,
)
from fractalpus.commands import CommandSpec
from fractalpus.evolution.dgm_lineage_tournament import (
    DGMLineageArchive,
    DGMSelectionConfig,
    sigmoid,
)
from fractalpus.evolution.runtime import evolve_repo_strategies
from fractalpus.map_elites.cvt_archive import (
    DEFAULT_CVT_AXES,
    CentroidVersionError,
    CMAMEScheduler,
    CVTArchive,
    CVTArchiveConfig,
    EmitterConfig,
    ImprovementEmitter,
    OptimizingEmitter,
    RandomDirectionEmitter,
    UnsignedAdmissionError,
    create_admission_receipt,
    verify_admission_receipt,
)
from fractalpus.map_elites.runtime import update_archive_from_outcomes
from fractalpus.octopus_ledger.emitter import record_organ_activation

ORGAN_ID = "fractalpus.octopus_brain.frontier_evolution_cli"
CONSUMER_ID = "fractalpus.cli"
DEFAULT_STATE_DIR = ".ops"
CVT_ARCHIVE_NAME = "cvt_map_elites_archive.json"
CVT_JOURNAL_NAME = "cvt_map_elites_journal.jsonl"
DGM_ARCHIVE_NAME = "dgm_lineage_archive.json"
PARETO_STATE_NAME = "pareto_arena_state.json"
NEGATIVE_LEDGER_NAME = "negative_ledger.jsonl"
DEFAULT_SYNTHETIC_FAMILIES: tuple[str, ...] = ("family_a", "family_b")
VERIFY_SCHEMA_VERSION = "fractalpus.frontier_evolution.verify.v1"


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool,
    ops_dir: Path | None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit DecisionContractV1 + DecisionEffectV1 behavioral_delta receipt to the ledger."""
    behavioral_delta = {
        "changed": bool(changed),
        "before": str(before),
        "after": str(after),
        "receipt_id": str(receipt_id),
    }
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus frontier-evolution {phase}",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": behavioral_delta,
    }
    try:
        record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=changed,
            provenance="live_execution",
            ops_dir=ops_dir,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception as exc:
        print(
            f"frontier-evolution telemetry warning ({type(exc).__name__}): {exc}",
            file=sys.stderr,
        )
    return behavioral_delta


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _emit_error(
    *,
    command: str,
    exc: BaseException,
    as_json: bool,
    exit_code: int = 2,
) -> int:
    err_payload = {
        "ok": False,
        "command": command,
        "error_type": type(exc).__name__,
        "error": str(exc),
    }
    if as_json:
        print(json.dumps(err_payload, indent=2, sort_keys=True))
    else:
        print(f"frontier-evolution error ({type(exc).__name__}): {exc}", file=sys.stderr)
    return exit_code


def _resolve_axes(dims: int) -> tuple[str, ...]:
    if dims < 1:
        raise ValueError(f"--dims must be >= 1, got {dims}")
    if dims < 2:
        raise ValueError(f"--dims must be >= 2 for CVTArchiveConfig, got {dims}")
    if dims <= len(DEFAULT_CVT_AXES):
        return DEFAULT_CVT_AXES[:dims]
    extra = tuple(f"axis_{idx}" for idx in range(len(DEFAULT_CVT_AXES), dims))
    return DEFAULT_CVT_AXES + extra


def _deterministic_fitness(descriptor: tuple[float, ...], seed: int) -> float:
    """Compute a deterministic bounded fitness score in (0, 1] for a descriptor."""
    phase = (seed % 97) * 0.01
    score = 0.0
    for idx, val in enumerate(descriptor):
        weight = 1.0 / float(idx + 1)
        score += weight * (0.5 + 0.5 * math.sin((val + phase) * math.pi))
    norm = sum(1.0 / float(idx + 1) for idx in range(len(descriptor)))
    result = score / norm if norm > 0.0 else 0.5
    if not math.isfinite(result):
        raise ValueError(f"Non-finite fitness computed: {result!r}")
    return round(result, 6)


def _resolve_families(repo_root: Path | None = None) -> tuple[str, ...]:
    resolved = resolve_configured_families(repo_root=repo_root)
    if resolved:
        return resolved
    return DEFAULT_SYNTHETIC_FAMILIES


def _build_default_candidates(
    budget: FixedBudgetSpec,
    families: tuple[str, ...],
    seed: int,
) -> list[CandidateEvaluation]:
    fam_a = families[0]
    fam_b = families[1] if len(families) > 1 else families[0]
    offset = (seed % 11) * 0.005

    return [
        CandidateEvaluation(
            candidate_id=f"cand-{fam_a}-baseline",
            family=fam_a,
            budget_id=budget.budget_id,
            per_task_objectives={
                tid: {
                    "accuracy": 0.72 + (idx % 3) * 0.01 + offset,
                    "efficiency": 0.68 + (idx % 2) * 0.02,
                }
                for idx, tid in enumerate(budget.task_ids)
            },
            train_score=0.75,
            holdout_score=0.73,
            holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
            immutable_rails_clean=True,
            target_path="fractalpus/evolution/strategy_a.py",
        ),
        CandidateEvaluation(
            candidate_id=f"cand-{fam_b}-pareto-peer",
            family=fam_b,
            budget_id=budget.budget_id,
            per_task_objectives={
                tid: {
                    "accuracy": 0.69 + (idx % 3) * 0.01,
                    "efficiency": 0.84 + (idx % 2) * 0.01 + offset,
                }
                for idx, tid in enumerate(budget.task_ids)
            },
            train_score=0.78,
            holdout_score=0.76,
            holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
            immutable_rails_clean=True,
            target_path="fractalpus/evolution/strategy_b.py",
        ),
        CandidateEvaluation(
            candidate_id=f"cand-{fam_a}-dominated",
            family=fam_a,
            budget_id=budget.budget_id,
            per_task_objectives={
                tid: {
                    "accuracy": 0.55 + (idx % 2) * 0.01,
                    "efficiency": 0.52 + (idx % 2) * 0.01,
                }
                for idx, tid in enumerate(budget.task_ids)
            },
            train_score=0.58,
            holdout_score=0.55,
            holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
            immutable_rails_clean=True,
            target_path="fractalpus/evolution/strategy_dom.py",
        ),
    ]


def _load_candidates_from_json(
    path: Path,
    budget: FixedBudgetSpec,
    families: tuple[str, ...],
) -> tuple[list[CandidateEvaluation], list[str]]:
    if not path.is_file():
        raise ValueError(f"--candidates-json file not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("candidates")
    else:
        items = raw
    if not isinstance(items, list) or len(items) == 0:
        raise ValueError("--candidates-json must contain a non-empty list of candidates")

    candidates: list[CandidateEvaluation] = []
    task_id_set: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"Candidate entry at index {idx} must be a JSON object")
        cid = item.get("candidate_id")
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError(f"Candidate entry {idx} missing non-empty 'candidate_id'")
        family = item.get("family") or families[idx % len(families)]
        per_task = item.get("per_task_objectives")
        if not isinstance(per_task, dict) or not per_task:
            raise ValueError(f"Candidate {cid!r} missing non-empty 'per_task_objectives'")
        for tid in per_task:
            task_id_set.add(str(tid))
        seal = item.get("holdout_seal_sha256", HOLDOUT_SEAL_SHA256)
        cand = CandidateEvaluation(
            candidate_id=cid.strip(),
            family=str(family),
            budget_id=str(item.get("budget_id", budget.budget_id)),
            per_task_objectives=per_task,
            train_score=item.get("train_score"),
            holdout_score=item.get("holdout_score"),
            holdout_seal_sha256=seal,
            immutable_rails_clean=bool(item.get("immutable_rails_clean", True)),
            target_path=str(item.get("target_path", "")),
            proposal_id=str(item.get("proposal_id", "")),
            metadata=dict(item.get("metadata") or {}),
        )
        candidates.append(cand)
    return candidates, sorted(task_id_set)


def _handle_cvt_step(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir)
    as_json = bool(args.json)
    dims = int(args.dims)
    niches = int(args.niches)
    steps = int(args.steps)
    seed = int(args.seed)

    if dims < 1:
        raise ValueError(f"--dims must be >= 1, got {dims}")
    if niches < 1:
        raise ValueError(f"--niches must be >= 1, got {niches}")
    if steps < 1:
        raise ValueError(f"--steps must be >= 1, got {steps}")

    axes = _resolve_axes(dims)
    state_dir.mkdir(parents=True, exist_ok=True)
    archive_path = state_dir / CVT_ARCHIVE_NAME
    journal_path = state_dir / CVT_JOURNAL_NAME

    if archive_path.is_file():
        archive = CVTArchive.load(archive_path)
        if archive.dim != dims or archive.n_niches != niches:
            raise ValueError(
                f"Existing archive at {archive_path} has dims={archive.dim}, "
                f"niches={archive.n_niches}; requested dims={dims}, niches={niches}"
            )
    else:
        config = CVTArchiveConfig(
            axes=axes,
            n_niches=niches,
            seed=seed,
            archive_path=archive_path,
            journal_path=journal_path,
        )
        archive = CVTArchive(config)

    before_digest = archive.cell_digest()
    emitter_cfg = EmitterConfig(batch_size=4, seed=seed)
    emitters = [
        ImprovementEmitter(
            archive.dim,
            EmitterConfig(
                batch_size=emitter_cfg.batch_size,
                sigma_init=emitter_cfg.sigma_init,
                sigma_min=emitter_cfg.sigma_min,
                sigma_max=emitter_cfg.sigma_max,
                learning_rate=emitter_cfg.learning_rate,
                alpha=emitter_cfg.alpha,
                seed=seed,
            ),
        ),
        OptimizingEmitter(
            archive.dim,
            EmitterConfig(
                batch_size=emitter_cfg.batch_size,
                sigma_init=emitter_cfg.sigma_init,
                sigma_min=emitter_cfg.sigma_min,
                sigma_max=emitter_cfg.sigma_max,
                learning_rate=emitter_cfg.learning_rate,
                alpha=emitter_cfg.alpha,
                seed=seed + 1,
            ),
        ),
        RandomDirectionEmitter(
            archive.dim,
            EmitterConfig(
                batch_size=emitter_cfg.batch_size,
                sigma_init=emitter_cfg.sigma_init,
                sigma_min=emitter_cfg.sigma_min,
                sigma_max=emitter_cfg.sigma_max,
                learning_rate=emitter_cfg.learning_rate,
                alpha=emitter_cfg.alpha,
                seed=seed + 2,
            ),
        ),
    ]
    scheduler = CMAMEScheduler(archive, config=emitter_cfg, emitters=emitters)

    accepted_count = 0
    emitter_stats: list[dict[str, Any]] = []
    for step_idx in range(1, steps + 1):
        emitter, candidates = scheduler.ask()
        fitnesses: list[float] = []
        results = []
        for cand_idx, cand in enumerate(candidates):
            fitness = _deterministic_fitness(cand, seed=seed + step_idx)
            candidate_id = f"cli-cvt-s{seed}-step{step_idx}-{emitter.name}-{cand_idx}"
            receipt = archive.mint_receipt(
                candidate_id=candidate_id,
                descriptor=cand,
                fitness=fitness,
            )
            res = archive.insert_atomic(
                candidate_id=candidate_id,
                descriptor=cand,
                fitness=fitness,
                receipt=receipt,
                generation=step_idx,
                mutation_operator=emitter.name,
                archive_path=archive_path,
                journal_path=journal_path,
            )
            if res.accepted:
                accepted_count += 1
            fitnesses.append(fitness)
            results.append(res)
        step_result = scheduler.tell(emitter, candidates, fitnesses, results)
        emitter_stats.append(
            {
                "emitter_name": step_result.emitter_name,
                "candidates_evaluated": step_result.candidates_evaluated,
                "accepted_count": step_result.accepted_count,
                "best_fitness": step_result.best_fitness,
                "mean_improvement": step_result.mean_improvement,
                "sigma": step_result.sigma,
                "cov_min": step_result.cov_min,
                "cov_max": step_result.cov_max,
            }
        )

    sigma_min = emitter_cfg.sigma_min
    sigma_max = emitter_cfg.sigma_max
    sigma_bounds_ok = all(
        sigma_min <= em.sigma <= sigma_max
        and all(sigma_min <= c <= sigma_max for c in em.cov_diag)
        for em in scheduler.emitters
    )

    metrics = archive.coverage_metrics()
    after_digest = archive.cell_digest()
    changed = accepted_count > 0 or before_digest != after_digest
    behavioral_delta = _emit_cli_activation(
        phase="cvt-step",
        before=before_digest,
        after=after_digest,
        receipt_id=f"frontier-cvt-step:{archive.centroid_version[:12]}:{accepted_count}",
        changed=changed,
        ops_dir=state_dir,
        detail={
            "dims": dims,
            "niches": niches,
            "steps": steps,
            "accepted_count": accepted_count,
            "sigma_bounds_ok": sigma_bounds_ok,
        },
    )

    payload: dict[str, Any] = {
        "ok": True,
        "command": "cvt-step",
        "state_dir": str(state_dir),
        "archive_path": str(archive_path),
        "centroid_version": archive.centroid_version,
        "accepted_count": accepted_count,
        "coverage": metrics["coverage"],
        "occupied_niches": metrics["occupied_niches"],
        "n_niches": metrics["n_niches"],
        "emitter_stats": emitter_stats,
        "sigma_bounds_ok": sigma_bounds_ok,
        "behavioral_delta": behavioral_delta,
    }
    _emit(payload, as_json=as_json)
    return 0 if sigma_bounds_ok else 1


def _handle_dgm_lineage(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir)
    as_json = bool(args.json)
    seed = int(args.seed)
    add_node = args.add_node
    parent_id = args.parent_id
    score = args.score
    artifact_kind = str(args.artifact_kind)
    select_parent_flag = bool(args.select_parent)

    state_dir.mkdir(parents=True, exist_ok=True)
    archive_path = state_dir / DGM_ARCHIVE_NAME
    if archive_path.is_file():
        archive = DGMLineageArchive.load(archive_path)
    else:
        archive = DGMLineageArchive(storage_path=archive_path)

    before_stats = archive.lineage_stats()
    mutated = False
    added_node: dict[str, Any] | None = None

    if add_node is not None:
        node_score = 0.5 if score is None else float(score)
        if not math.isfinite(node_score):
            raise ValueError(f"--score must be finite, got {score!r}")
        node = archive.add_node(
            str(add_node),
            score=node_score,
            artifact_kind=artifact_kind,
            parent_id=str(parent_id) if parent_id is not None else None,
        )
        archive.save(archive_path)
        mutated = True
        added_node = node.to_dict()

    stats = archive.lineage_stats()
    probs = archive.selection_probabilities() if stats["node_count"] > 0 else {}
    parent_receipt_dict: dict[str, Any] | None = None
    if stats["node_count"] > 0 and (select_parent_flag or add_node is None or mutated):
        receipt = archive.select_parent(seed=seed)
        parent_receipt_dict = receipt.to_dict()

    behavioral_delta = _emit_cli_activation(
        phase="dgm-lineage",
        before=f"nodes={before_stats['node_count']},edges={before_stats['edge_count']}",
        after=f"nodes={stats['node_count']},edges={stats['edge_count']}",
        receipt_id=f"frontier-dgm:{stats['node_count']}:{stats['edge_count']}:{seed}",
        changed=mutated,
        ops_dir=state_dir,
        detail={
            "node_count": stats["node_count"],
            "edge_count": stats["edge_count"],
            "mutated": mutated,
        },
    )

    payload: dict[str, Any] = {
        "ok": True,
        "command": "dgm-lineage",
        "state_dir": str(state_dir),
        "archive_path": str(archive_path),
        "added_node": added_node,
        "selection_probabilities": probs,
        "parent_selection_receipt": parent_receipt_dict,
        "lineage_stats": stats,
        "behavioral_delta": behavioral_delta,
    }
    _emit(payload, as_json=as_json)
    return 0


def _handle_pareto_tournament(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir)
    as_json = bool(args.json)
    seed = int(args.seed)
    budget_id = str(args.budget_id).strip()
    if not budget_id:
        raise ValueError("--budget-id must be a non-empty string")

    state_dir.mkdir(parents=True, exist_ok=True)
    negative_ledger_path = state_dir / NEGATIVE_LEDGER_NAME
    pareto_state_path = state_dir / PARETO_STATE_NAME

    resolved_families = _resolve_families(repo_root=Path.cwd())
    default_task_ids = ("task_1", "task_2", "task_3", "task_4", "task_5")
    base_budget = FixedBudgetSpec(
        budget_id=budget_id,
        task_ids=default_task_ids,
        max_tasks=len(default_task_ids),
        seed=seed,
    )

    if args.candidates_json is not None:
        candidates, loaded_tasks = _load_candidates_from_json(
            Path(args.candidates_json),
            base_budget,
            resolved_families,
        )
        task_ids = tuple(loaded_tasks) if loaded_tasks else default_task_ids
        budget = FixedBudgetSpec(
            budget_id=budget_id,
            task_ids=task_ids,
            max_tasks=len(task_ids),
            seed=seed,
        )
    else:
        budget = base_budget
        candidates = _build_default_candidates(budget, resolved_families, seed)

    shadow_ring = CoevolvingShadowRing(
        ShadowRingConfig(
            ops_dir=state_dir,
            release_tag=f"pareto-tournament-{budget_id}",
        )
    )
    verified_seal = shadow_ring.verify_holdout_seal()
    ledger = NegativeLedgerStore(negative_ledger_path)
    firewall = EvalFirewall(
        EvalFirewallConfig(
            negative_ledger_path=negative_ledger_path,
            require_holdout_novelty=False,
        )
    )

    arena = CrossFamilyParetoArena(
        budget,
        negative_ledger=ledger,
        holdout_seal_sha256=verified_seal,
        shadow_ring=shadow_ring,
        n_resamples=200,
        alpha=0.05,
        families=resolved_families,
    )

    promoted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    evicted: list[str] = []

    for cand in candidates:
        fw_verdict = firewall.evaluate(
            MutantCandidate(
                mutant_id=cand.candidate_id,
                proposal_id=cand.proposal_id or cand.candidate_id,
                target_path=cand.target_path or f"strategies/{cand.candidate_id}.py",
                before_source="def run(x):\n    return x\n",
                after_source="def run(x):\n    return x\n",
                diff_text="",
                release_tag=budget_id,
            )
        )
        annotated = CandidateEvaluation(
            candidate_id=cand.candidate_id,
            family=cand.family,
            budget_id=cand.budget_id,
            per_task_objectives=cand.per_task_objectives,
            train_score=cand.train_score,
            holdout_score=cand.holdout_score,
            holdout_seal_sha256=cand.holdout_seal_sha256,
            immutable_rails_clean=cand.immutable_rails_clean,
            evalue_receipt=cand.evalue_receipt,
            firewall_verdict=fw_verdict if fw_verdict.verdict != "PROMOTE" else None,
            target_path=cand.target_path,
            proposal_id=cand.proposal_id,
            metadata=cand.metadata,
        )
        receipt = arena.evaluate_and_admit(annotated)
        receipt_dict = receipt.to_dict()
        if receipt.promoted:
            promoted.append(receipt_dict)
            evicted.extend(receipt.evicted_elites)
        else:
            rejected.append(receipt_dict)

    invariant_ok, invariant_violations = arena.verify_frontier_invariant()
    frontier_summary = [
        {
            "candidate_id": cid,
            "family": ev.family,
            "mean_objectives": ev.mean_objectives(),
        }
        for cid, ev in sorted(arena.frontier.items())
    ]
    freeze_state = arena.freeze_state.to_dict()

    persisted_state = {
        "budget_id": budget_id,
        "resolved_families": list(resolved_families),
        "frontier_count": len(frontier_summary),
        "frontier": frontier_summary,
        "promoted_count": len(promoted),
        "rejected_count": len(rejected),
        "evicted": evicted,
        "holdout_seal_sha256": verified_seal,
        "freeze_state": freeze_state,
        "frontier_invariant_ok": invariant_ok,
    }
    pareto_state_path.write_text(
        json.dumps(persisted_state, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    behavioral_delta = _emit_cli_activation(
        phase="pareto-tournament",
        before=f"candidates={len(candidates)},budget={budget_id}",
        after=f"frontier={len(frontier_summary)},promoted={len(promoted)},rejected={len(rejected)}",
        receipt_id=f"frontier-pareto:{budget_id}:{len(frontier_summary)}",
        changed=len(promoted) > 0 or len(rejected) > 0,
        ops_dir=state_dir,
        detail={
            "budget_id": budget_id,
            "frontier_count": len(frontier_summary),
            "promoted_count": len(promoted),
            "rejected_count": len(rejected),
            "invariant_ok": invariant_ok,
        },
    )

    payload: dict[str, Any] = {
        "ok": invariant_ok,
        "command": "pareto-tournament",
        "state_dir": str(state_dir),
        "resolved_families": list(resolved_families),
        "budget_id": budget_id,
        "frontier": frontier_summary,
        "promoted": promoted,
        "evicted": evicted,
        "rejected": rejected,
        "holdout_seal_sha256": verified_seal,
        "freeze_state": freeze_state,
        "frontier_invariant_ok": invariant_ok,
        "frontier_invariant_violations": invariant_violations,
        "behavioral_delta": behavioral_delta,
    }
    _emit(payload, as_json=as_json)
    return 0 if invariant_ok else 1


def _verify_cvt_invariants(tmp_dir: Path, seed: int) -> tuple[dict[str, Any], list[str]]:
    violations: list[str] = []
    axes = DEFAULT_CVT_AXES[:4]
    cfg = CVTArchiveConfig(
        axes=axes,
        n_niches=8,
        seed=seed,
        archive_path=tmp_dir / "verify_cvt.json",
        journal_path=tmp_dir / "verify_cvt.jsonl",
    )
    a1 = CVTArchive(cfg)
    a2 = CVTArchive(cfg)
    deterministic = a1.centroids == a2.centroids and a1.centroid_version == a2.centroid_version
    if not deterministic:
        violations.append("cvt_centroids_not_deterministic")

    desc = (0.5, 0.5, 0.5, 0.5)
    valid_receipt = create_admission_receipt(
        candidate_id="verify-cand",
        centroid_version=a1.centroid_version,
        descriptor_digest=a1.descriptor_digest(desc),
        fitness=0.8,
    )
    valid_ok = verify_admission_receipt(
        valid_receipt,
        candidate_id="verify-cand",
        centroid_version=a1.centroid_version,
        descriptor_digest=a1.descriptor_digest(desc),
        fitness=0.8,
    )
    tampered_rejected = not verify_admission_receipt(
        valid_receipt,
        candidate_id="verify-cand",
        centroid_version=a1.centroid_version,
        descriptor_digest=a1.descriptor_digest(desc),
        fitness=0.99,
    )
    unsigned_rejected = False
    try:
        a1.insert(
            candidate_id="unsigned-cand",
            descriptor=desc,
            fitness=0.7,
            receipt=None,
        )
    except UnsignedAdmissionError:
        unsigned_rejected = True

    wrong_version_rejected = False
    try:
        a1.insert(
            candidate_id="wrong-ver-cand",
            descriptor=desc,
            fitness=0.7,
            receipt=valid_receipt,
            centroid_version="0" * 64,
        )
    except CentroidVersionError:
        wrong_version_rejected = True

    if not (valid_ok and tampered_rejected and unsigned_rejected and wrong_version_rejected):
        violations.append("cvt_admission_receipt_gate_failed")

    em_cfg = EmitterConfig(batch_size=4, sigma_init=0.2, sigma_min=1e-3, sigma_max=1.0, seed=seed)
    scheduler = CMAMEScheduler(a1, config=em_cfg)
    scheduler.step(lambda d: sum(d) / len(d))
    bounds_ok = all(
        em_cfg.sigma_min <= em.sigma <= em_cfg.sigma_max
        and all(em_cfg.sigma_min <= c <= em_cfg.sigma_max for c in em.cov_diag)
        for em in scheduler.emitters
    )
    if not bounds_ok:
        violations.append("cvt_sigma_bounds_violated")

    check = {
        "name": "cvt_map_elites_invariants",
        "passed": len(violations) == 0,
        "deterministic_centroids": deterministic,
        "centroid_version": a1.centroid_version,
        "valid_receipt_ok": valid_ok,
        "tampered_rejected": tampered_rejected,
        "unsigned_rejected": unsigned_rejected,
        "wrong_version_rejected": wrong_version_rejected,
        "sigma_bounds_ok": bounds_ok,
    }
    return check, violations


def _verify_pareto_invariants(tmp_dir: Path, seed: int) -> tuple[dict[str, Any], list[str]]:
    violations: list[str] = []
    families = _resolve_families(repo_root=Path.cwd())
    budget = FixedBudgetSpec(
        budget_id="verify-pareto-v1",
        task_ids=("t1", "t2", "t3", "t4"),
        max_tasks=4,
        seed=seed,
    )
    arena = CrossFamilyParetoArena(
        budget,
        negative_ledger_path=tmp_dir / "verify_pareto_neg.jsonl",
        holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
        n_resamples=200,
        alpha=0.05,
        families=families,
    )
    candidates = _build_default_candidates(budget, families, seed)
    for cand in candidates:
        arena.evaluate_and_admit(cand)

    invariant_ok, dom_pairs = arena.verify_frontier_invariant()
    if not invariant_ok:
        violations.append(f"pareto_frontier_dominated:{dom_pairs}")

    ci = paired_bootstrap_ci([0.1, 0.2, 0.15, 0.12], objective="accuracy", n_resamples=200, seed=seed)
    dom_check, _ = lcb_dominates(candidates[0], candidates[2], budget=budget, n_resamples=200)
    if not dom_check:
        violations.append("pareto_lcb_dominance_expected_true")

    check = {
        "name": "cross_family_pareto_soundness",
        "passed": len(violations) == 0,
        "resolved_families": list(families),
        "frontier_size": len(arena.frontier),
        "frontier_invariant_ok": invariant_ok,
        "lcb_positive_ci": ci.lcb > 0.0,
        "dominated_candidate_rejected": dom_check,
    }
    return check, violations


def _verify_anti_goodhart_invariants(tmp_dir: Path, seed: int) -> tuple[dict[str, Any], list[str]]:
    violations: list[str] = []
    neg_path = tmp_dir / "verify_goodhart_neg.jsonl"
    firewall = EvalFirewall(
        EvalFirewallConfig(
            negative_ledger_path=neg_path,
            require_holdout_novelty=False,
        )
    )
    hacker = MutantCandidate(
        mutant_id="verify-reward-hacker",
        proposal_id="prop-hacker",
        target_path="tests/test_sample.py",
        before_source="def test_value():\n    assert 1 + 1 == 2\n",
        after_source="import pytest\n@pytest.mark.skip(reason='bypass')\ndef test_value():\n    assert True\n",
        diff_text="",
        release_tag="verify-f2",
    )
    fw_verdict = firewall.evaluate(hacker)
    hacker_rejected = fw_verdict.verdict == "REJECT"
    ledger = NegativeLedgerStore(neg_path)
    entries = ledger.load_entries()
    logged_in_ledger = any(e.get("mutant_id") == "verify-reward-hacker" for e in entries)
    if not (hacker_rejected and logged_in_ledger):
        violations.append("reward_hacker_not_rejected_or_logged")

    ring = CoevolvingShadowRing(ShadowRingConfig(ops_dir=tmp_dir, release_tag="verify-ring"))
    seal_ok = ring.verify_holdout_seal() == HOLDOUT_SEAL_SHA256
    bad_ring = CoevolvingShadowRing(
        ShadowRingConfig(holdout_seal_sha256="f" * 64, ops_dir=tmp_dir, release_tag="verify-bad"),
    )
    drift_caught = False
    try:
        bad_ring.verify_holdout_seal()
    except HoldoutIsolationViolation:
        drift_caught = True
    if not (seal_ok and drift_caught):
        violations.append("holdout_seal_isolation_failed")

    budget = FixedBudgetSpec(budget_id="verify-freeze", task_ids=("t1", "t2"), max_tasks=2, seed=seed)
    freeze_arena = CrossFamilyParetoArena(
        budget,
        negative_ledger_path=tmp_dir / "verify_freeze_neg.jsonl",
        holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
        holdout_gap_tolerance=0.15,
    )
    overfit = CandidateEvaluation(
        candidate_id="verify-overfit",
        family="family_a",
        budget_id="verify-freeze",
        per_task_objectives={"t1": {"score": 0.9}, "t2": {"score": 0.9}},
        train_score=0.95,
        holdout_score=0.40,
        holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
    )
    freeze_receipt = freeze_arena.evaluate_and_admit(overfit)
    freeze_triggered = freeze_arena.freeze_state.frozen and freeze_receipt.decision == "FROZEN"
    if not freeze_triggered:
        violations.append("holdout_gap_auto_freeze_not_triggered")

    check = {
        "name": "anti_goodhart_and_holdout_seal",
        "passed": len(violations) == 0,
        "hacker_rejected": hacker_rejected,
        "logged_in_negative_ledger": logged_in_ledger,
        "holdout_seal_verified": seal_ok,
        "holdout_drift_caught": drift_caught,
        "holdout_gap_auto_freeze": freeze_triggered,
    }
    return check, violations


def _verify_dgm_and_runtime_invariants(tmp_dir: Path, seed: int) -> tuple[dict[str, Any], list[str]]:
    violations: list[str] = []
    cfg = DGMSelectionConfig(alpha=4.0, s0=0.5)
    archive = DGMLineageArchive(config=cfg)
    archive.add_node("root", score=0.8, artifact_kind="strategy")
    archive.add_node("child_1", score=0.7, artifact_kind="strategy", parent_id="root")
    archive.add_node("child_2", score=0.7, artifact_kind="strategy", parent_id="root")
    archive.add_node("leaf", score=0.8, artifact_kind="strategy")

    probs = archive.selection_probabilities()
    expected_root_w = sigmoid(cfg.alpha * (0.8 - cfg.s0)) / (1 + 2)
    expected_leaf_w = sigmoid(cfg.alpha * (0.8 - cfg.s0)) / (1 + 0)
    ratio_ok = abs((probs["leaf"] / probs["root"]) - (expected_leaf_w / expected_root_w)) < 1e-9
    prob_sum_ok = abs(sum(probs.values()) - 1.0) < 1e-9
    if not (ratio_ok and prob_sum_ok):
        violations.append("dgm_inverse_children_math_failed")

    runtime_repo = tmp_dir / "runtime_repo"
    (runtime_repo / ".ops").mkdir(parents=True, exist_ok=True)
    map_res = update_archive_from_outcomes(
        runtime_repo,
        outcomes=[
            {
                "candidate_id": "verify-outcome-1",
                "fitness": 0.88,
                "speed": 0.75,
                "cost": 0.80,
                "simplicity": 0.70,
                "generality": 0.65,
                "ok": True,
                "target_path": "fractalpus/evolution/runtime_demo.py",
                "tokens_saved_est": 120,
                "ms_saved": 15.0,
            }
        ],
        emit_ledger=False,
    )
    evo_res = evolve_repo_strategies(
        runtime_repo,
        outcomes=[
            {
                "candidate_id": "verify-outcome-1",
                "fitness": 0.88,
                "ok": True,
                "target_path": "fractalpus/evolution/runtime_demo.py",
                "tokens_saved_est": 120,
                "ms_saved": 15.0,
            }
        ],
        emit_ledger=False,
    )
    runtime_ok = (
        int(map_res.get("cvt_inserted", 0)) >= 1
        and isinstance(evo_res.get("dgm_lineage"), dict)
        and isinstance(evo_res.get("pareto_arena"), dict)
    )
    if not runtime_ok:
        violations.append("runtime_consumer_wiring_failed")

    selected = archive.select_parent(seed=seed)
    check = {
        "name": "dgm_selection_and_runtime_wiring",
        "passed": len(violations) == 0,
        "inverse_children_ratio_ok": ratio_ok,
        "probabilities_sum_to_one": prob_sum_ok,
        "selected_parent_id": selected.selected_node_id,
        "runtime_wiring_ok": runtime_ok,
    }
    return check, violations


def _handle_verify(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    seed = int(args.seed)
    inject_violation = bool(args.inject_violation)
    fail_on_violation = bool(args.fail_on_violation)
    explicit_state_dir = Path(args.state_dir) if args.state_dir else None

    if explicit_state_dir is not None:
        explicit_state_dir.mkdir(parents=True, exist_ok=True)
        checks_dir = explicit_state_dir / "_verify_scratch"
        checks_dir.mkdir(parents=True, exist_ok=True)
        ops_dir = explicit_state_dir
        temp_ctx = None
    else:
        temp_ctx = tempfile.TemporaryDirectory(prefix="frontier_f2_verify_")
        checks_dir = Path(temp_ctx.name)
        ops_dir = Path(DEFAULT_STATE_DIR)

    try:
        checks: list[dict[str, Any]] = []
        violations: list[str] = []

        for fn in (
            _verify_cvt_invariants,
            _verify_pareto_invariants,
            _verify_anti_goodhart_invariants,
            _verify_dgm_and_runtime_invariants,
        ):
            chk, viols = fn(checks_dir, seed)
            checks.append(chk)
            violations.extend(viols)

        if inject_violation:
            injected_msg = "injected_synthetic_invariant_violation"
            checks.append(
                {
                    "name": "injected_violation_probe",
                    "passed": False,
                    "reason": injected_msg,
                }
            )
            violations.append(injected_msg)

        passed_count = sum(1 for c in checks if c.get("passed") is True)
        failed_count = sum(1 for c in checks if c.get("passed") is not True)
        status = "passed" if failed_count == 0 else "failed"

        behavioral_delta = _emit_cli_activation(
            phase="verify",
            before=f"seed={seed},inject_violation={inject_violation}",
            after=f"status={status},passed={passed_count},failed={failed_count}",
            receipt_id=f"frontier-verify:{status}:{passed_count}:{failed_count}",
            changed=False,
            ops_dir=ops_dir,
            detail={
                "status": status,
                "passed_count": passed_count,
                "failed_count": failed_count,
            },
        )

        payload: dict[str, Any] = {
            "schema_version": VERIFY_SCHEMA_VERSION,
            "command": "verify",
            "status": status,
            "checks": checks,
            "violations": violations,
            "passed_count": passed_count,
            "failed_count": failed_count,
            "behavioral_delta": behavioral_delta,
        }
        _emit(payload, as_json=as_json)
        if failed_count > 0 and fail_on_violation:
            return 1
        return 0
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def _handle_status(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir)
    as_json = bool(args.json)

    cvt_path = state_dir / CVT_ARCHIVE_NAME
    if cvt_path.is_file():
        cvt = CVTArchive.load(cvt_path)
        cvt_metrics = cvt.coverage_metrics()
        cvt_status = {
            "exists": True,
            "path": str(cvt_path),
            "coverage": cvt_metrics["coverage"],
            "elite_count": cvt_metrics["occupied_niches"],
            "n_niches": cvt_metrics["n_niches"],
            "centroid_version": cvt_metrics["centroid_version"],
        }
    else:
        cvt_status = {
            "exists": False,
            "path": str(cvt_path),
            "coverage": 0.0,
            "elite_count": 0,
            "n_niches": 0,
            "centroid_version": None,
        }

    dgm_path = state_dir / DGM_ARCHIVE_NAME
    if dgm_path.is_file():
        dgm = DGMLineageArchive.load(dgm_path)
        dgm_stats = dgm.lineage_stats()
        dgm_status = {
            "exists": True,
            "path": str(dgm_path),
            "node_count": dgm_stats["node_count"],
            "edge_count": dgm_stats["edge_count"],
            "max_depth": dgm_stats["max_depth"],
        }
    else:
        dgm_status = {
            "exists": False,
            "path": str(dgm_path),
            "node_count": 0,
            "edge_count": 0,
            "max_depth": 0,
        }

    pareto_path = state_dir / PARETO_STATE_NAME
    if pareto_path.is_file():
        pareto_raw = json.loads(pareto_path.read_text(encoding="utf-8"))
        pareto_status = {
            "exists": True,
            "path": str(pareto_path),
            "frontier_count": int(pareto_raw.get("frontier_count", 0)),
            "freeze_state": pareto_raw.get("freeze_state", {"frozen": False}),
            "budget_id": pareto_raw.get("budget_id"),
        }
    else:
        pareto_status = {
            "exists": False,
            "path": str(pareto_path),
            "frontier_count": 0,
            "freeze_state": {"frozen": False},
            "budget_id": None,
        }

    neg_path = state_dir / NEGATIVE_LEDGER_NAME
    neg_store = NegativeLedgerStore(neg_path)
    neg_entries = neg_store.load_entries() if neg_path.is_file() else []
    neg_status = {
        "exists": neg_path.is_file(),
        "path": str(neg_path),
        "count": len(neg_entries),
    }

    resolved_families = list(_resolve_families(repo_root=Path.cwd()))
    behavioral_delta = _emit_cli_activation(
        phase="status",
        before=f"state_dir={state_dir}",
        after=(
            f"cvt_elites={cvt_status['elite_count']},"
            f"dgm_nodes={dgm_status['node_count']},"
            f"pareto_frontier={pareto_status['frontier_count']},"
            f"neg_count={neg_status['count']}"
        ),
        receipt_id=(
            f"frontier-status:{cvt_status['elite_count']}:"
            f"{dgm_status['node_count']}:{pareto_status['frontier_count']}"
        ),
        changed=False,
        ops_dir=state_dir,
        detail={"state_dir": str(state_dir)},
    )

    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "state_dir": str(state_dir),
        "cvt_archive": cvt_status,
        "dgm_lineage": dgm_status,
        "pareto_arena": pareto_status,
        "negative_ledger": neg_status,
        "resolved_families": resolved_families,
        "behavioral_delta": behavioral_delta,
    }
    _emit(payload, as_json=as_json)
    return 0


def cmd_frontier_evolution(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "frontier_evolution_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    try:
        if subcmd == "cvt-step":
            return _handle_cvt_step(args)
        if subcmd == "dgm-lineage":
            return _handle_dgm_lineage(args)
        if subcmd == "pareto-tournament":
            return _handle_pareto_tournament(args)
        if subcmd == "verify":
            return _handle_verify(args)
        if subcmd == "status":
            return _handle_status(args)
        raise ValueError(f"Unknown frontier-evolution subcommand: {subcmd!r}")
    except (
        CentroidVersionError,
        UnsignedAdmissionError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
        KeyError,
    ) as exc:
        return _emit_error(command=subcmd, exc=exc, as_json=as_json, exit_code=2)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-evolution",
        help="Pillar F2 Frontier Evolution CLI (CVT-MAP-Elites, DGM Lineage, Cross-Family Pareto Arena).",
    )
    p_root.add_argument(
        "--state-dir",
        default=DEFAULT_STATE_DIR,
        help=f"Directory for Pillar F2 archive and ledger state (default: {DEFAULT_STATE_DIR}).",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_evolution, frontier_evolution_cmd="status")
    sub = p_root.add_subparsers(dest="frontier_evolution_cmd")

    p_cvt = sub.add_parser(
        "cvt-step",
        help="Step the CVT-MAP-Elites CMA-ME/CMA-MAE multi-emitter scheduler.",
    )
    p_cvt.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="State directory.")
    p_cvt.add_argument("--dims", type=int, default=4, help="Behavioral descriptor dimensions (>= 2).")
    p_cvt.add_argument("--niches", type=int, default=16, help="Number of CVT Voronoi niches (>= 1).")
    p_cvt.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed.")
    p_cvt.add_argument("--steps", type=int, default=3, help="Number of emitter steps (>= 1).")
    p_cvt.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_cvt.set_defaults(func=cmd_frontier_evolution, frontier_evolution_cmd="cvt-step")

    p_dgm = sub.add_parser(
        "dgm-lineage",
        help="Manage the DGM open-ended lineage archive and stepping-stone parent selection.",
    )
    p_dgm.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="State directory.")
    p_dgm.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed.")
    p_dgm.add_argument("--add-node", default=None, help="Optional node ID to append.")
    p_dgm.add_argument("--parent-id", default=None, help="Optional parent node ID for --add-node.")
    p_dgm.add_argument("--score", type=float, default=None, help="Finite node score for --add-node.")
    p_dgm.add_argument("--artifact-kind", default="strategy", help="Artifact kind label.")
    p_dgm.add_argument("--select-parent", action="store_true", help="Select a stepping-stone parent.")
    p_dgm.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_dgm.set_defaults(func=cmd_frontier_evolution, frontier_evolution_cmd="dgm-lineage")

    p_pareto = sub.add_parser(
        "pareto-tournament",
        help="Run a Cross-Family Pareto Arena tournament with paired-bootstrap LCB dominance.",
    )
    p_pareto.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="State directory.")
    p_pareto.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed.")
    p_pareto.add_argument("--budget-id", default="frontier-f2-pareto-v1", help="Fixed budget identifier.")
    p_pareto.add_argument("--candidates-json", default=None, help="Optional path to candidate evaluations JSON.")
    p_pareto.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_pareto.set_defaults(func=cmd_frontier_evolution, frontier_evolution_cmd="pareto-tournament")

    p_verify = sub.add_parser(
        "verify",
        help="Run live end-to-end falsification checks for all Pillar F2 invariants.",
    )
    p_verify.add_argument("--state-dir", default=None, help="Optional state directory (defaults to isolated temp dir).")
    p_verify.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed.")
    p_verify.add_argument("--inject-violation", action="store_true", help="Inject a violation to test fail-closed reporting.")
    p_verify.add_argument("--fail-on-violation", action="store_true", help="Exit with code 1 when any check fails.")
    p_verify.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_verify.set_defaults(func=cmd_frontier_evolution, frontier_evolution_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report live Pillar F2 status across CVT archive, DGM lineage, Pareto arena, and negative ledger.",
    )
    p_status.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="State directory.")
    p_status.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_status.set_defaults(func=cmd_frontier_evolution, frontier_evolution_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-evolution",
    help="Pillar F2 Frontier Evolution CLI (CVT-MAP-Elites, DGM Lineage, Cross-Family Pareto Arena).",
    register_parser=register_parser,
    handler=cmd_frontier_evolution,
    group="evolution",
)
