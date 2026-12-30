"""Unified Eval, Onboarding, Release Intelligence, and Live-Probes Pipeline.

Rev 49 ``Octopus-4`` Lane C (``#2409``, ``#2436``): connects Fractalpus's
evaluation, transfer-gate, polyglot onboarding, release-train intelligence,
and live-probe / dogfood organs into 5 callable, JSON-safe, ledger-emitting
pipelines with fail-closed ``outcome_labels`` tagging.

Pure Python 3.10+ stdlib + internal ``fractalpus.*`` modules only.
All default invocations are strictly non-destructive / dry-run safe.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
from enum import Enum
import hashlib
import json
from pathlib import Path
import tempfile
import uuid
from typing import Any

from fractalpus.octopus_mesh.ledger import emit_organ_receipt, work_allowed
from fractalpus.outcome_labels import (
    OutcomeLabel,
    reduce_outcome_labels,
)

__all__ = (
    "arm_eval_release_pipeline_session_start",
    "run_arena_eval",
    "run_live_probes_pipeline",
    "run_polyglot_onboard",
    "run_promotion_eval_release_pipeline",
    "run_release_intelligence",
    "run_transfer_gate",
)

_EVAL_RELEASE_ORGAN_ID = "fractalpus.octopus_mesh.eval_release_pipeline"
_EVAL_RELEASE_CONSUMER_ID = "session_start.eval_release_consumer"
_EVAL_RELEASE_ACTIVATION = "session_start:eval_release_pipeline.session_start.arm"
_CANONICAL_PROVENANCES = ("live_execution", "dry_run", "synthetic_test")
_RESERVED_GATE_KEYS = frozenset(
    {
        "capability_id",
        "organ_id",
        "producer_id",
        "decision_contract",
        "decision_effect",
        "claimed_state",
        "decision_state",
        "operational_state",
        "decision_effect_state",
        "self_certified",
        "certified_by_producer",
        "producer_self_certified",
        "producer_only",
        "certified_by",
        "identified_consumer",
        "consumer_id",
        "consumer",
        "consumed_by",
        "behavioral_delta",
        "behavioral_delta_receipt",
        "downstream_receipt",
        "error_type",
        "crashed",
        "crash_count",
        "crashes",
    }
)


def _canonicalize_provenance(provenance: Any) -> str:
    """Normalize provenance into canonical string: live_execution | dry_run | synthetic_test."""
    if provenance is None:
        return "live_execution"
    if isinstance(provenance, str):
        cand = provenance.strip()
        if cand in _CANONICAL_PROVENANCES:
            return cand
        return "synthetic_test"
    if isinstance(provenance, Mapping):
        if provenance.get("synthetic_test") or provenance.get("fixture"):
            return "synthetic_test"
        if provenance.get("dry_run"):
            return "dry_run"
        src = provenance.get("source")
        if isinstance(src, str) and src.strip() in _CANONICAL_PROVENANCES:
            return src.strip()
        return "live_execution"
    return "synthetic_test"


def _emit_mesh_decision_effect(
    organ_id: str,
    *,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    phase: str = "session_start",
    effective: bool = True,
    crashed: bool = False,
    provenance: Any = "live_execution",
    latency_ms: float = 0.0,
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    ops_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    detail: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fail-open 2-event DecisionContractV1/DecisionEffectV1 telemetry helper."""
    if consumer_id == organ_id:
        return None
    try:
        from fractalpus.octopus_ledger import emitter as _ledger_emitter

        canonical_prov = _canonicalize_provenance(provenance)
        eff_ops_dir = (
            Path(ops_dir)
            if ops_dir is not None
            else (Path(repo_root) / ".ops" if repo_root is not None else None)
        )
        eff_ok = bool(effective and not crashed)
        clean_detail = (
            {
                str(k): _to_json_safe(v)
                for k, v in detail.items()
                if str(k) not in _RESERVED_GATE_KEYS
            }
            if isinstance(detail, Mapping)
            else {}
        )
        emit_fn = getattr(_ledger_emitter, "emit_decision_effect", None)
        if callable(emit_fn):
            return emit_fn(
                organ_id,
                consumer_id=consumer_id,
                activation_mechanism=activation_mechanism,
                before=before,
                after=after,
                receipt_id=receipt_id,
                phase=phase,
                effective=eff_ok,
                crashed=crashed,
                provenance=canonical_prov,
                latency_ms=latency_ms,
                tokens_saved_est=tokens_saved_est,
                cost_usd_saved=cost_usd_saved,
                ops_dir=eff_ops_dir,
                repo_root=repo_root,
                execution_id=execution_id,
                detail=clean_detail,
            )
        rec_fn = getattr(_ledger_emitter, "record_organ_activation", None)
        if callable(rec_fn):
            decision_contract = {
                "schema_version": "DecisionContractV1",
                "producer_id": organ_id,
                "identified_consumer": consumer_id,
                "activation_mechanism": activation_mechanism,
                "default_on": True,
            }
            decision_effect = {
                "schema_version": "DecisionEffectV1",
                "producer_id": organ_id,
                "claimed_state": "EFFECTIVE" if eff_ok else "INVOKED",
                "provenance": canonical_prov,
                "crash_count": 1 if crashed else 0,
                "behavioral_delta": {
                    "changed": eff_ok,
                    "before": str(before),
                    "after": str(after),
                    "receipt_id": str(receipt_id),
                },
            }
            return rec_fn(
                organ_id,
                phase=phase,
                invoked=True,
                effective=eff_ok,
                latency_ms=latency_ms,
                tokens_saved_est=tokens_saved_est,
                cost_usd_saved=cost_usd_saved,
                detail=clean_detail,
                ops_dir=eff_ops_dir,
                execution_id=execution_id,
                provenance=canonical_prov,
                decision_contract=decision_contract,
                decision_effect=decision_effect,
            )
    except Exception:
        return None
    return None


def _spec_provenance(spec: Mapping[str, Any] | None) -> str:
    if not isinstance(spec, Mapping):
        return "live_execution"
    if spec.get("dry_run"):
        return "dry_run"
    if spec.get("fixture") or spec.get("synthetic_test"):
        return "synthetic_test"
    if spec.get("provenance") is not None:
        return _canonicalize_provenance(spec.get("provenance"))
    return "live_execution"


def arm_eval_release_pipeline_session_start(
    repo_root: str | Path | None = None,
    *,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Default-ON session-start arming check for the unified eval/release pipelines."""
    execution_id = _new_execution_id("eval_release_arm")
    pipelines = {
        "run_arena_eval": callable(run_arena_eval),
        "run_promotion_eval_release_pipeline": callable(run_promotion_eval_release_pipeline),
        "run_transfer_gate": callable(run_transfer_gate),
        "run_polyglot_onboard": callable(run_polyglot_onboard),
        "run_release_intelligence": callable(run_release_intelligence),
        "run_live_probes_pipeline": callable(run_live_probes_pipeline),
    }
    ready = all(pipelines.values())
    ready_count = sum(1 for ok in pipelines.values() if ok)
    resolved_root = Path(repo_root).expanduser().resolve() if repo_root is not None else None
    receipt = _emit_mesh_decision_effect(
        _EVAL_RELEASE_ORGAN_ID,
        consumer_id=_EVAL_RELEASE_CONSUMER_ID,
        activation_mechanism=_EVAL_RELEASE_ACTIVATION,
        before="unarmed:eval_release_pipeline",
        after=f"armed:eval_release_pipeline:{ready_count}/{len(pipelines)}",
        receipt_id=execution_id,
        phase="session_start",
        effective=ready,
        crashed=False,
        provenance="live_execution",
        ops_dir=ops_dir,
        repo_root=resolved_root,
        execution_id=execution_id,
        detail={
            "pipeline_count": len(pipelines),
            "ready_count": ready_count,
            "pipelines": pipelines,
        },
    )
    return _to_json_safe(
        {
            "ok": ready,
            "armed": ready,
            "organ_id": _EVAL_RELEASE_ORGAN_ID,
            "consumer_id": _EVAL_RELEASE_CONSUMER_ID,
            "activation_mechanism": _EVAL_RELEASE_ACTIVATION,
            "phase": "session_start",
            "pipelines": pipelines,
            "ready_count": ready_count,
            "receipt_id": execution_id,
            "execution_id": execution_id,
            "ledger_receipt": receipt,
        }
    )


def _new_execution_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _resolve_repo_root(repo_root: str | Path | None) -> Path:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    return Path.cwd().resolve()


def _to_json_safe(value: Any) -> Any:
    """Recursively convert arbitrary Python objects into JSON-serializable values."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return _to_json_safe(value.value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            return _to_json_safe(value.to_dict())
        except TypeError:
            pass
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _to_json_safe(dataclasses.asdict(value))
    if isinstance(value, Mapping):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        items = [_to_json_safe(v) for v in value]
        return sorted(items, key=lambda x: json.dumps(x, sort_keys=True, default=str))
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_to_json_safe(v) for v in value]
    return str(value)


def _emit_organ_lifecycle(
    ledger_root: Path,
    *,
    pipeline_exec_id: str,
    capability_id: str,
    outcome_label: OutcomeLabel,
    effective: bool = False,
    provenance: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Keep every pipeline stage on the same evidence-gated mesh ledger."""
    receipt = emit_organ_receipt(
        ledger_root,
        capability_id=capability_id,
        execution_id=f"{pipeline_exec_id}:{capability_id}",
        outcome_label=outcome_label.value,
        effective=effective,
        evidence=provenance,
        detail={"pipeline_exec_id": pipeline_exec_id},
    )
    return receipt["events"]


def _work_dir(root: Path, raw: str | Path) -> Path:
    path = (root / Path(raw).expanduser()).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Working directory must be inside repo_root")
    return path


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Arena Eval Pipeline
# ---------------------------------------------------------------------------


def run_arena_eval(
    eval_spec: dict[str, Any],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run integrated arena, arena_v2, research_swarm evaluation.

    Exercises ``fractalpus.arena_v2`` promotion gates (``evalue_gate_v2``,
    ``eval_firewall``, ``signed_leaderboard``) plus the live shadow-ring,
    cross-family Pareto frontier, and anytime-valid BAI router organs
    (``coevolving_shadow_ring``, ``cross_family_pareto_arena``,
    ``evalue_bai_router``).

    Uses isolated temporary storage unless ``eval_spec["state_dir"]`` is set,
    and avoids outbound network requests unless ``eval_spec["run_research_swarm"]``
    is explicitly ``True`` with ``urls``.
    """
    spec = dict(eval_spec or {})
    ledger_root = _resolve_repo_root(repo_root)
    can_credit = work_allowed(ledger_root, spec)
    execution_id = _new_execution_id("arena_eval")
    organs_invoked: list[str] = []
    ledger_events: list[dict[str, Any]] = []
    organ_labels: list[OutcomeLabel] = []

    state_dir_raw = spec.get("state_dir")
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if state_dir_raw and can_credit:
        work_dir = _work_dir(ledger_root, state_dir_raw)
        work_dir.mkdir(parents=True, exist_ok=True)
    else:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="fractalpus-arena-eval-")
        work_dir = Path(tmp_ctx.name)

    arena_result: dict[str, Any] = {}
    arena_v2_result: dict[str, Any] = {}
    arena_v2_ring_pareto_bai_result: dict[str, Any] = {}
    research_swarm_result: dict[str, Any] = {}

    try:
        # 1a. fractalpus.arena.* was retired in v5.5.0 (see archive/frontier-2026-12-28).
        arena_result = {
            "ok": False,
            "retired": True,
            "error": "fractalpus.arena was retired in v5.5.0",
        }
        lbl = OutcomeLabel.UNOBSERVED

        organs_invoked.append("arena")
        organ_labels.append(lbl)
        ledger_events.extend(
            _emit_organ_lifecycle(
                ledger_root,
                pipeline_exec_id=execution_id,
                capability_id="arena",
                outcome_label=lbl,
                effective=False,
                provenance=None,
            )
        )

        # 1b. fractalpus.arena_v2.{evalue_gate_v2, eval_firewall, signed_leaderboard}
        try:
            from fractalpus.arena_v2.eval_firewall import (
                EvalFirewall,
                EvalFirewallConfig,
                MutantCandidate,
            )
            from fractalpus.arena_v2.evalue_gate_v2 import (
                GateDecision,
                MultiMetricEValueGateV2,
                default_canonical_axes,
            )
            from fractalpus.arena_v2.signed_leaderboard import (
                ReleaseMetrics,
                SignedParetoLeaderboard,
            )

            axes = default_canonical_axes()
            alpha = float(spec.get("alpha", 0.05))
            gate = MultiMetricEValueGateV2(axes=axes, alpha=alpha)
            pairs = spec.get("paired_metrics") or []
            for base_m, cand_m in pairs:
                gate.update_pair(base_m, cand_m)
            evalue_verdict = gate.evaluate(
                critical_checks_ok=spec.get("critical_checks_ok", True) is True
                and arena_result["ok"]
            )
            gate_ok = evalue_verdict.decision is GateDecision.PROMOTE

            lb_path = work_dir / "pareto_leaderboard.jsonl"
            lb = SignedParetoLeaderboard(lb_path)
            # Only the firewall may append a promotion, and only when both
            # gates pass on supplied observations and measured release data.
            fw = EvalFirewall(
                EvalFirewallConfig(
                    negative_ledger_path=work_dir / "negative_ledger.jsonl",
                    leaderboard_path=lb_path if can_credit and gate_ok else None,
                    alpha=alpha,
                    require_holdout_novelty=False,
                )
            )
            cand_spec = spec.get("mutant_candidate")
            fw_verdict = None
            if cand_spec:
                metric_keys = (
                    "quality_score", "median_latency_ms", "cost_per_task_usd", "effective_parallelism",
                )
                metrics = None
                if any(key in spec for key in metric_keys):
                    metrics = ReleaseMetrics(**{key: float(spec[key]) for key in metric_keys})
                mutant = MutantCandidate(
                    mutant_id=cand_spec["mutant_id"],
                    proposal_id=cand_spec["proposal_id"],
                    target_path=cand_spec["target_path"],
                    before_source=cand_spec.get("before_source"),
                    after_source=cand_spec["after_source"],
                    diff_text=cand_spec.get("diff_text", ""),
                    release_tag=cand_spec["release_tag"],
                    commit_sha=spec.get("commit_sha", ""),
                    release_metrics=metrics,
                    paired_observations=pairs,
                )
                fw_verdict = fw.evaluate(mutant)

            chain_check = lb.verify_chain()
            chain_ok = chain_check.valid is True
            firewall_ok = fw_verdict is not None and fw_verdict.verdict == "PROMOTE"
            arena_v2_result = {
                "ok": chain_ok and gate_ok and firewall_ok,
                "evalue_gate_v2": _to_json_safe(evalue_verdict),
                "axes": [a.name if hasattr(a, "name") else str(a) for a in axes],
                "eval_firewall": _to_json_safe(fw_verdict),
                "signed_leaderboard": {
                    "chain_ok": chain_ok,
                    "chain_detail": _to_json_safe(chain_check),
                    "frontier_count": len(lb.compute_pareto_frontier()) if chain_ok else 0,
                },
            }
            lbl = OutcomeLabel.SOUND if arena_v2_result["ok"] else OutcomeLabel.UNSOUND
        except Exception as exc:
            arena_v2_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            lbl = OutcomeLabel.UNSOUND

        organs_invoked.append("arena_v2")
        organ_labels.append(lbl)
        ledger_events.extend(
            _emit_organ_lifecycle(
                ledger_root,
                pipeline_exec_id=execution_id,
                capability_id="arena_v2",
                outcome_label=lbl,
                effective=can_credit and lbl is OutcomeLabel.SOUND,
                provenance={
                    "pair_count": len(pairs),
                    "patch_sha256": fw_verdict.patch_sha256,
                    "gate_sha256": evalue_verdict.receipt_sha256,
                } if lbl is OutcomeLabel.SOUND else None,
            )
        )

        # 1c. fractalpus.arena_v2.{coevolving_shadow_ring, cross_family_pareto_arena, evalue_bai_router}
        try:
            from fractalpus.arena_v2.coevolving_shadow_ring import (
                HOLDOUT_SEAL_SHA256,
                CoevolvingShadowRing,
                ShadowRingConfig,
            )
            from fractalpus.arena_v2.cross_family_pareto_arena import (
                CandidateEvaluation,
                CrossFamilyParetoArena,
                FixedBudgetSpec,
            )
            from fractalpus.arena_v2.evalue_bai_router import (
                ArmSpec,
                EValueBAIRouter,
                run_bai_benchmark,
            )

            eff_ops_dir = ledger_root / ".ops" if can_credit else None

            # --- CoevolvingShadowRing ---
            shadow_cfg = ShadowRingConfig(
                saturation_threshold=float(spec.get("saturation_threshold", 0.85)),
                initial_difficulty=int(spec.get("initial_difficulty", 1)),
                release_tag=str(spec.get("release_tag", "eval-release-shadow-v1")),
                salt=str(spec.get("shadow_salt", execution_id)),
                holdout_seal_sha256=str(
                    spec.get("holdout_seal_sha256", HOLDOUT_SEAL_SHA256)
                ),
                ops_dir=eff_ops_dir,
            )
            shadow_ring = CoevolvingShadowRing(shadow_cfg)
            holdout_seal = shadow_ring.verify_holdout_seal()
            shadow_receipt = shadow_ring.run_round(
                solver_pass_rate=float(spec.get("solver_pass_rate", 0.5)),
                candidate_probes=tuple(spec.get("candidate_probes") or ()),
                synth_count=int(spec.get("shadow_synth_count", 0)),
                consumer_receipt=spec.get("shadow_consumer_receipt"),
            )
            shadow_ok = shadow_receipt.seal_verified and (
                shadow_receipt.holdout_seal_post_sha256 == holdout_seal
            )

            # --- CrossFamilyParetoArena ---
            pareto_budget_spec = spec.get("pareto_budget")
            if isinstance(pareto_budget_spec, FixedBudgetSpec):
                pareto_budget = pareto_budget_spec
            elif isinstance(pareto_budget_spec, Mapping):
                p_tasks = tuple(pareto_budget_spec.get("task_ids") or ("t1", "t2"))
                pareto_budget = FixedBudgetSpec(
                    budget_id=str(
                        pareto_budget_spec.get("budget_id", f"{execution_id}:pareto")
                    ),
                    task_ids=p_tasks,
                    max_tasks=int(
                        pareto_budget_spec.get("max_tasks", max(len(p_tasks), 1))
                    ),
                    seed=int(pareto_budget_spec.get("seed", 0)),
                )
            else:
                p_tasks = tuple(spec.get("pareto_task_ids") or ("t1", "t2"))
                pareto_budget = FixedBudgetSpec(
                    budget_id=f"{execution_id}:pareto",
                    task_ids=p_tasks,
                    max_tasks=max(len(p_tasks), 1),
                    seed=int(spec.get("pareto_seed", 0)),
                )

            pareto_arena = CrossFamilyParetoArena(
                pareto_budget,
                negative_ledger_path=work_dir / "pareto_negative_ledger.jsonl",
                holdout_seal_sha256=holdout_seal,
                shadow_ring=shadow_ring,
                holdout_gap_tolerance=float(spec.get("holdout_gap_tolerance", 0.15)),
                n_resamples=int(spec.get("pareto_n_resamples", 200)),
                alpha=float(spec.get("alpha", 0.05)),
                repo_root=ledger_root,
                require_evalue_gate=bool(spec.get("pareto_require_evalue_gate", False)),
            )
            raw_pareto_candidates = spec.get("pareto_candidates") or ()
            pareto_receipts: list[dict[str, Any]] = []
            for raw_cand in raw_pareto_candidates:
                if isinstance(raw_cand, CandidateEvaluation):
                    cand_eval = raw_cand
                elif isinstance(raw_cand, Mapping):
                    cand_eval = CandidateEvaluation(
                        candidate_id=str(raw_cand["candidate_id"]),
                        family=str(raw_cand["family"]),
                        budget_id=str(
                            raw_cand.get("budget_id", pareto_budget.budget_id)
                        ),
                        per_task_objectives=dict(raw_cand["per_task_objectives"]),
                        train_score=raw_cand.get("train_score"),
                        holdout_score=raw_cand.get("holdout_score"),
                        holdout_seal_sha256=raw_cand.get(
                            "holdout_seal_sha256", holdout_seal
                        ),
                        immutable_rails_clean=bool(
                            raw_cand.get("immutable_rails_clean", True)
                        ),
                        target_path=str(raw_cand.get("target_path", "")),
                        proposal_id=str(raw_cand.get("proposal_id", "")),
                        metadata=dict(raw_cand.get("metadata") or {}),
                    )
                else:
                    raise TypeError(
                        f"Unsupported pareto candidate entry: {type(raw_cand).__name__}"
                    )
                receipt = pareto_arena.evaluate_and_admit(cand_eval)
                pareto_receipts.append(_to_json_safe(receipt))

            frontier_invariant_ok, frontier_violations = (
                pareto_arena.verify_frontier_invariant()
            )
            pareto_ok = frontier_invariant_ok and not pareto_arena.freeze_state.frozen

            # --- EValueBAIRouter ---
            raw_bai_arms = spec.get("bai_arms")
            if raw_bai_arms:
                bai_arms = [
                    arm if isinstance(arm, ArmSpec) else ArmSpec.from_dict(arm)
                    for arm in raw_bai_arms
                ]
            else:
                bai_arms = [
                    ArmSpec(arm_id="baseline", kind="eval_candidate", unit_cost=1.0),
                    ArmSpec(arm_id="challenger", kind="eval_candidate", unit_cost=1.0),
                ]
            bai_router = EValueBAIRouter(
                bai_arms,
                delta=float(spec.get("bai_delta", 0.05)),
                enable_shift_monitor=bool(spec.get("bai_enable_shift_monitor", True)),
                ops_dir=eff_ops_dir,
            )
            bai_observations = spec.get("bai_observations") or ()
            bai_obs_receipts: list[dict[str, Any]] = []
            for obs in bai_observations:
                if isinstance(obs, Mapping):
                    obs_arm = str(obs["arm_id"])
                    obs_reward = float(obs["reward"])
                    obs_cost = obs.get("cost")
                    obs_lat = obs.get("latency_ms")
                else:
                    obs_arm, obs_reward = str(obs[0]), float(obs[1])
                    obs_cost = None
                    obs_lat = None
                bai_obs_receipts.append(
                    _to_json_safe(
                        bai_router.observe(
                            obs_arm,
                            obs_reward,
                            cost=obs_cost,
                            latency_ms=obs_lat,
                        )
                    )
                )
            bai_selection = bai_router.select()
            bai_status = bai_router.status()
            bai_benchmark = None
            if spec.get("bai_run_benchmark") is True:
                bai_benchmark = _to_json_safe(
                    run_bai_benchmark(
                        seed=int(spec.get("bai_seed", 42)),
                        num_runs=int(spec.get("bai_num_runs", 25)),
                        delta=float(spec.get("bai_delta", 0.05)),
                    )
                )
            bai_ok = bool(bai_selection.arm_id) and bool(bai_status.get("active_arms"))

            arena_v2_modules_ok = shadow_ok and pareto_ok and bai_ok
            arena_v2_ring_pareto_bai_result = {
                "ok": arena_v2_modules_ok,
                "coevolving_shadow_ring": {
                    "ok": shadow_ok,
                    "holdout_seal_sha256": holdout_seal,
                    "round_receipt": _to_json_safe(shadow_receipt),
                },
                "cross_family_pareto_arena": {
                    "ok": pareto_ok,
                    "budget": _to_json_safe(pareto_budget),
                    "frontier_size": len(pareto_arena.frontier),
                    "frontier_ids": sorted(pareto_arena.frontier.keys()),
                    "frontier_invariant_ok": frontier_invariant_ok,
                    "violations": _to_json_safe(frontier_violations),
                    "known_families": list(pareto_arena.known_families),
                    "freeze_state": _to_json_safe(pareto_arena.freeze_state),
                    "receipts": pareto_receipts,
                },
                "evalue_bai_router": {
                    "ok": bai_ok,
                    "selection": _to_json_safe(bai_selection),
                    "status": _to_json_safe(bai_status),
                    "observation_count": len(bai_obs_receipts),
                    "observations": bai_obs_receipts,
                    "benchmark": bai_benchmark,
                },
            }
            lbl = OutcomeLabel.SOUND if arena_v2_modules_ok else OutcomeLabel.UNSOUND
        except Exception as exc:
            arena_v2_ring_pareto_bai_result = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            lbl = OutcomeLabel.UNSOUND

        organs_invoked.append("arena_v2_shadow_pareto_bai")
        organ_labels.append(lbl)
        ledger_events.extend(
            _emit_organ_lifecycle(
                ledger_root,
                pipeline_exec_id=execution_id,
                capability_id="arena_v2_shadow_pareto_bai",
                outcome_label=lbl,
                effective=can_credit and lbl is OutcomeLabel.SOUND,
                provenance={
                    "holdout_seal_sha256": holdout_seal,
                    "frontier_size": len(pareto_arena.frontier),
                    "bai_selected_arm": bai_selection.arm_id,
                }
                if lbl is OutcomeLabel.SOUND
                else None,
            )
        )

        # 1d. fractalpus.research_swarm (headroom probe by default; full run if opted in)
        try:
            from fractalpus.research_swarm import (
                compute_dynamic_headroom,
                run_research_swarm,
            )

            headroom = compute_dynamic_headroom()
            run_swarm_flag = can_credit and spec.get("run_research_swarm") is True
            urls = list(spec.get("urls") or [])
            if run_swarm_flag and urls:
                swarm_report = run_research_swarm(
                    topic=str(spec.get("topic", "arena eval")),
                    urls=urls,
                    out_dir=work_dir / "research_swarm",
                    no_jev=bool(spec.get("no_jev", True)),
                    allow_loopback=bool(spec.get("allow_loopback", False)),
                    allow_public_https=bool(spec.get("allow_public_https", True)),
                )
                completed = swarm_report["tabs_succeeded"] > 0
                research_swarm_result = {
                    "ok": completed,
                    "mode": "full_run",
                    "headroom": _to_json_safe(headroom),
                    "report": _to_json_safe(swarm_report),
                }
                lbl = OutcomeLabel.SOUND if completed else OutcomeLabel.UNSOUND
            else:
                research_swarm_result = {
                    "ok": True,
                    "mode": "headroom_only",
                    "headroom": _to_json_safe(headroom),
                    "note": "Skipped outbound network swarm run (opt in via run_research_swarm=True + urls).",
                }
                lbl = OutcomeLabel.UNOBSERVED
        except Exception as exc:
            research_swarm_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            lbl = OutcomeLabel.UNSOUND

        organs_invoked.append("research_swarm")
        organ_labels.append(lbl)
        ledger_events.extend(
            _emit_organ_lifecycle(
                ledger_root,
                pipeline_exec_id=execution_id,
                capability_id="research_swarm",
                outcome_label=lbl,
                effective=can_credit and lbl is OutcomeLabel.SOUND,
                provenance={
                    "tabs_succeeded": research_swarm_result.get("report", {}).get("tabs_succeeded", 0)
                },
            )
        )
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    promotion_gate_result: dict[str, Any] | None = None
    if isinstance(spec.get("promotion_candidate"), Mapping):
        promo_opts = spec.get("promotion_options")
        promotion_gate_result = run_promotion_eval_release_pipeline(
            spec["promotion_candidate"],
            repo_root=ledger_root,
            options=promo_opts if isinstance(promo_opts, Mapping) else None,
        )
        promo_lbl = (
            OutcomeLabel.SOUND
            if promotion_gate_result.get("ok") is True
            else OutcomeLabel.UNSOUND
        )
        organs_invoked.append("octopus_promote_gate")
        organ_labels.append(promo_lbl)
        ledger_events.extend(promotion_gate_result.get("ledger_events") or [])

    agg_label = reduce_outcome_labels(organ_labels)
    ok = agg_label is not OutcomeLabel.UNSOUND
    if bool(spec.get("emit_pipeline_receipt")):
        _emit_mesh_decision_effect(
            _EVAL_RELEASE_ORGAN_ID,
            consumer_id=_EVAL_RELEASE_CONSUMER_ID,
            activation_mechanism=_EVAL_RELEASE_ACTIVATION,
            before="pending:run_arena_eval",
            after=f"completed:run_arena_eval:{agg_label.value}",
            receipt_id=execution_id,
            phase="session_start",
            effective=can_credit and agg_label is OutcomeLabel.SOUND,
            crashed=False,
            provenance=_spec_provenance(spec),
            repo_root=ledger_root,
            execution_id=f"{execution_id}:decision_effect",
            detail={
                "pipeline": "run_arena_eval",
                "outcome_label": agg_label.value,
                "organs_invoked": organs_invoked,
                "ok": ok,
            },
        )
    result_payload: dict[str, Any] = {
        "ok": ok,
        "execution_id": execution_id,
        "arena_result": arena_result,
        "arena_v2_result": arena_v2_result,
        "arena_v2_ring_pareto_bai_result": arena_v2_ring_pareto_bai_result,
        "research_swarm_result": research_swarm_result,
        "outcome_label": agg_label.value,
        "organs_invoked": organs_invoked,
        "ledger_events": ledger_events,
    }
    if promotion_gate_result is not None:
        result_payload["promotion_gate_result"] = promotion_gate_result
    return _to_json_safe(result_payload)


# ---------------------------------------------------------------------------
# 1b. Holdout & Safety-Invariant Promotion Eval-Release Pipeline
# ---------------------------------------------------------------------------


def run_promotion_eval_release_pipeline(
    candidate_spec: Mapping[str, Any],
    repo_root: str | Path | None = None,
    *,
    options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the Octopus Brain holdout & safety-invariant promotion gate pipeline.

    Evaluates a candidate policy/tool/prompt against paired holdout scores and
    safety invariants via ``fractalpus.octopus_brain.promote_gate``, persists
    an auditable promotion receipt + JSONL ledger entry, and emits mesh organ
    lifecycle telemetry.
    """
    spec = dict(candidate_spec or {})
    opts = dict(options or {})
    candidate_raw = spec.get("candidate")
    candidate: Mapping[str, Any] = (
        candidate_raw if isinstance(candidate_raw, Mapping) else spec
    )
    holdout_ev = spec.get("holdout_evidence")
    if not isinstance(holdout_ev, Mapping):
        cand_ev = candidate.get("holdout_evidence")
        holdout_ev = cand_ev if isinstance(cand_ev, Mapping) else {}

    holdout_baseline = spec.get("holdout_baseline")
    if holdout_baseline is None:
        holdout_baseline = candidate.get("holdout_baseline")
    if holdout_baseline is None:
        holdout_baseline = holdout_ev.get("baseline")
    if holdout_baseline is None:
        holdout_baseline = holdout_ev.get("baseline_scores")

    holdout_candidate = spec.get("holdout_candidate")
    if holdout_candidate is None:
        holdout_candidate = candidate.get("holdout_candidate")
    if holdout_candidate is None:
        holdout_candidate = holdout_ev.get("candidate")
    if holdout_candidate is None:
        holdout_candidate = holdout_ev.get("candidate_scores")

    safety_invariants = spec.get("safety_invariants")
    if safety_invariants is None:
        safety_invariants = candidate.get("safety_invariants")

    min_samples = int(spec.get("min_samples", opts.get("min_samples", 5)))
    alpha = float(spec.get("alpha", opts.get("alpha", 0.05)))
    min_mean_delta = float(spec.get("min_mean_delta", opts.get("min_mean_delta", 0.0)))
    candidate_kind = str(spec.get("candidate_kind", opts.get("candidate_kind", "policy")))

    ledger_root = _resolve_repo_root(repo_root)
    can_credit = work_allowed(ledger_root, opts or spec)
    execution_id = _new_execution_id("promotion_eval")

    try:
        from fractalpus.octopus_brain.promote_gate import (
            evaluate_holdout_promotion_gate,
        )

        gate_result = evaluate_holdout_promotion_gate(
            candidate,
            ledger_root,
            holdout_baseline=holdout_baseline,
            holdout_candidate=holdout_candidate,
            safety_invariants=safety_invariants,
            min_samples=min_samples,
            alpha=alpha,
            min_mean_delta=min_mean_delta,
            candidate_kind=candidate_kind,
            execution_id=execution_id,
            emit_telemetry=bool(opts.get("emit_telemetry", True)),
            persist_receipt=True,
        )
        promoted = bool(gate_result.get("promoted"))
    except Exception as exc:  # noqa: BLE001
        promoted = False
        gate_result = {
            "ok": False,
            "promoted": False,
            "decision": "REJECT",
            "status": "rejected",
            "error": f"{type(exc).__name__}: {exc}",
            "reject_reasons": [f"{type(exc).__name__}: {exc}"],
        }

    decision = "PROMOTE" if promoted else "REJECT"
    status = "promoted" if promoted else "rejected"
    lbl = OutcomeLabel.SOUND if promoted else OutcomeLabel.UNSOUND
    candidate_id = str(
        gate_result.get("candidate_id")
        or candidate.get("candidate_id")
        or candidate.get("id")
        or candidate.get("name")
        or ""
    )

    ledger_events = _emit_organ_lifecycle(
        ledger_root,
        pipeline_exec_id=execution_id,
        capability_id="octopus_promote_gate",
        outcome_label=lbl,
        effective=can_credit and promoted,
        provenance={
            "candidate_id": candidate_id,
            "decision": decision,
            "receipt_sha256": gate_result.get("receipt_sha256"),
        },
    )

    if bool(opts.get("emit_pipeline_receipt") or spec.get("emit_pipeline_receipt")):
        _emit_mesh_decision_effect(
            _EVAL_RELEASE_ORGAN_ID,
            consumer_id=_EVAL_RELEASE_CONSUMER_ID,
            activation_mechanism=_EVAL_RELEASE_ACTIVATION,
            before="pending:run_promotion_eval_release_pipeline",
            after=f"completed:run_promotion_eval_release_pipeline:{decision}",
            receipt_id=execution_id,
            phase="session_start",
            effective=can_credit and promoted,
            crashed=False,
            provenance=_spec_provenance(opts or spec),
            repo_root=ledger_root,
            execution_id=f"{execution_id}:decision_effect",
            detail={
                "pipeline": "run_promotion_eval_release_pipeline",
                "candidate_id": candidate_id,
                "decision": decision,
                "outcome_label": lbl.value,
                "ok": promoted,
            },
        )

    return _to_json_safe(
        {
            "ok": promoted,
            "decision": decision,
            "status": status,
            "execution_id": execution_id,
            "candidate_id": candidate_id,
            "promotion_gate_result": gate_result,
            "receipt_path": gate_result.get("receipt_path"),
            "ledger_path": gate_result.get("ledger_path"),
            "receipt_sha256": gate_result.get("receipt_sha256"),
            "reject_reasons": list(gate_result.get("reject_reasons") or []),
            "outcome_label": lbl.value,
            "organs_invoked": ["octopus_promote_gate"],
            "ledger_events": ledger_events,
        }
    )


# ---------------------------------------------------------------------------
# 2. Downstream Transfer Gate Pipeline
# ---------------------------------------------------------------------------


def run_transfer_gate(
    target_repo: str | Path,
    repo_root: str | Path | None = None,
    *,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run ``downstream_transfer_gate`` on ``target_repo`` with ledger receipts."""
    target_path = Path(target_repo).expanduser().resolve()
    ledger_root = _resolve_repo_root(repo_root) if repo_root is not None else target_path
    can_credit = work_allowed(ledger_root, options) and target_path.is_dir()
    execution_id = _new_execution_id("transfer_gate")
    organs_invoked = ["downstream_transfer_gate"]

    try:
        from fractalpus.downstream_transfer_gate import run_downstream_transfer_gate

        result = run_downstream_transfer_gate(repo_root=target_path)
        gate_ok = (
            result["ok"] is True
            and result["passed_checks"] > 0
            and result["passed_checks"] == result["total_checks"]
        )
        lbl = OutcomeLabel.SOUND if gate_ok else OutcomeLabel.UNSOUND
        transfer_gate_result = _to_json_safe(result)
    except Exception as exc:
        gate_ok = False
        lbl = OutcomeLabel.UNSOUND
        transfer_gate_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    ledger_events = _emit_organ_lifecycle(
        ledger_root,
        pipeline_exec_id=execution_id,
        capability_id="downstream_transfer_gate",
        outcome_label=lbl,
        effective=can_credit and gate_ok,
        provenance={
            "target_repo": str(target_path),
            "passed_checks": transfer_gate_result.get("passed_checks", 0),
        },
    )
    if bool((options or {}).get("emit_pipeline_receipt")):
        _emit_mesh_decision_effect(
            _EVAL_RELEASE_ORGAN_ID,
            consumer_id=_EVAL_RELEASE_CONSUMER_ID,
            activation_mechanism=_EVAL_RELEASE_ACTIVATION,
            before="pending:run_transfer_gate",
            after=f"completed:run_transfer_gate:{lbl.value}",
            receipt_id=execution_id,
            phase="session_start",
            effective=can_credit and gate_ok and lbl is OutcomeLabel.SOUND,
            crashed=False,
            provenance=_spec_provenance(options),
            repo_root=ledger_root,
            execution_id=f"{execution_id}:decision_effect",
            detail={
                "pipeline": "run_transfer_gate",
                "outcome_label": lbl.value,
                "organs_invoked": organs_invoked,
                "ok": gate_ok,
            },
        )
    return _to_json_safe(
        {
            "ok": gate_ok,
            "execution_id": execution_id,
            "target_repo": str(target_path),
            "transfer_gate_result": transfer_gate_result,
            "outcome_label": lbl.value,
            "organs_invoked": organs_invoked,
            "ledger_events": ledger_events,
        }
    )


# ---------------------------------------------------------------------------
# 3. Polyglot Onboarding Pipeline
# ---------------------------------------------------------------------------


def run_polyglot_onboard(
    target_repo: str | Path,
    repo_root: str | Path | None = None,
    *,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run non-interactive ``polyglot_onboard`` (preview by default) with ledger receipts."""
    opts = dict(options or {})
    target_path = Path(target_repo).expanduser().resolve()
    ledger_root = _resolve_repo_root(repo_root) if repo_root is not None else target_path
    can_credit = work_allowed(ledger_root, opts)
    apply_flag = can_credit and opts.get("apply") is True
    execution_id = _new_execution_id("polyglot_onboard")
    organs_invoked = ["polyglot_onboard"]

    try:
        from fractalpus.polyglot_onboard import (
            apply_onboarding,
            detect_brownfield_repo,
            detect_polyglot_stacks,
            ensure_ghost_hands_gitignore,
            preview_onboarding,
            synthesize_ops_config,
            validate_cold_health,
        )

        if not target_path.is_dir():
            raise FileNotFoundError("Onboarding requires an existing target directory")
        stacks = detect_polyglot_stacks(target_path)
        brownfield = detect_brownfield_repo(target_path)
        preview = preview_onboarding(target_path)
        ops_config = preview.get("ops_config") if isinstance(preview, dict) else synthesize_ops_config(target_path)
        cold_health = preview.get("cold_health") if isinstance(preview, dict) else validate_cold_health(preview)
        gitignore_res = ensure_ghost_hands_gitignore(target_path, dry_run=not apply_flag)

        applied_config_path: str | None = None
        if apply_flag:
            applied_path = apply_onboarding(
                target_path,
                ensure_gitignore=bool(opts.get("ensure_gitignore", True)),
            )
            if not applied_path.is_file():
                raise FileNotFoundError("Onboarding did not write a configuration")
            applied_config_path = str(applied_path)

        onboard_result = {
            "ok": True,
            "mode": "apply" if apply_flag else "preview",
            "stacks": _to_json_safe(stacks),
            "brownfield": _to_json_safe(brownfield),
            "ops_config": _to_json_safe(ops_config),
            "cold_health": _to_json_safe(cold_health),
            "gitignore": _to_json_safe(gitignore_res),
            "applied_config_path": applied_config_path,
            "preview": _to_json_safe(preview),
        }
        lbl = OutcomeLabel.SOUND
    except Exception as exc:
        onboard_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        lbl = OutcomeLabel.UNSOUND

    ledger_events = _emit_organ_lifecycle(
        ledger_root,
        pipeline_exec_id=execution_id,
        capability_id="polyglot_onboard",
        outcome_label=lbl,
        effective=can_credit and bool(onboard_result.get("applied_config_path")),
        provenance={
            "target_repo": str(target_path),
            "applied_config_path": onboard_result.get("applied_config_path"),
        },
    )
    ok = lbl is OutcomeLabel.SOUND
    if bool(opts.get("emit_pipeline_receipt")):
        _emit_mesh_decision_effect(
            _EVAL_RELEASE_ORGAN_ID,
            consumer_id=_EVAL_RELEASE_CONSUMER_ID,
            activation_mechanism=_EVAL_RELEASE_ACTIVATION,
            before="pending:run_polyglot_onboard",
            after=f"completed:run_polyglot_onboard:{onboard_result.get('mode', 'error')}:{lbl.value}",
            receipt_id=execution_id,
            phase="session_start",
            effective=can_credit and lbl is OutcomeLabel.SOUND and bool(onboard_result.get("applied_config_path")),
            crashed=False,
            provenance=_spec_provenance(opts),
            repo_root=ledger_root,
            execution_id=f"{execution_id}:decision_effect",
            detail={
                "pipeline": "run_polyglot_onboard",
                "outcome_label": lbl.value,
                "organs_invoked": organs_invoked,
                "ok": ok,
            },
        )
    return _to_json_safe(
        {
            "ok": ok,
            "execution_id": execution_id,
            "target_repo": str(target_path),
            "onboard_result": onboard_result,
            "outcome_label": lbl.value,
            "organs_invoked": organs_invoked,
            "ledger_events": ledger_events,
        }
    )


# ---------------------------------------------------------------------------
# 4. Release Intelligence Pipeline (strictly dry-run / non-destructive safe)
# ---------------------------------------------------------------------------


def run_release_intelligence(
    release_spec: dict[str, Any],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run unified non-destructive release-state/readiness intelligence pipeline."""
    spec = dict(release_spec or {})
    resolved_root = _resolve_repo_root(repo_root)
    can_credit = work_allowed(resolved_root, spec) and bool(spec)
    ops_dir = _work_dir(resolved_root, spec.get("ops_dir") or ".ops")
    execution_id = _new_execution_id("release_intel")
    organs_invoked: list[str] = []
    ledger_events: list[dict[str, Any]] = []
    organ_labels: list[OutcomeLabel] = []

    # 4a. release_train (always dry_run=True)
    try:
        from fractalpus.release_train import (
            ReleaseTrainConfig,
            ReleaseTrainController,
            compute_unreleased_user_facing_age,
            parse_commits,
            validate_semver,
        )

        version = validate_semver(str(spec.get("version", "0.1.0")))
        cfg = ReleaseTrainConfig(
            version=version,
            base_ref=str(spec.get("base_ref", "origin/main")),
            repo_root=resolved_root,
            ops_dir=ops_dir,
            dry_run=True,
            skip_canary=bool(spec.get("skip_canary", True)),
        )
        ctrl = ReleaseTrainController(cfg)
        plan = ctrl.dry_run_plan()
        commits = parse_commits(str(spec.get("commit_log", "")))
        age_summary = compute_unreleased_user_facing_age(commits)
        release_train_result = {
            "ok": True,
            "dry_run": True,
            "version": version,
            "plan": _to_json_safe(plan),
            "parsed_commits_count": len(commits),
            "unreleased_user_facing_age": _to_json_safe(age_summary),
        }
        lbl = OutcomeLabel.SOUND
    except Exception as exc:
        release_train_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        lbl = OutcomeLabel.UNSOUND

    organs_invoked.append("release_train")
    organ_labels.append(lbl)
    ledger_events.extend(
        _emit_organ_lifecycle(
            resolved_root,
            pipeline_exec_id=execution_id,
            capability_id="release_train",
            outcome_label=lbl,
            effective=can_credit and release_train_result.get("parsed_commits_count", 0) > 0,
            provenance={"commit_count": release_train_result.get("parsed_commits_count")},
        )
    )

    # 4b. train_autopilot (graph analysis only; never auto-merges or pushes)
    try:
        from fractalpus.train_autopilot import TrainGraph, parse_pr_list

        prs = list(spec.get("prs") or [])
        graph = TrainGraph.from_prs(prs)
        pr_refs = spec.get("pr_refs")
        parsed_refs = parse_pr_list([str(x) for x in pr_refs]) if pr_refs else []
        train_autopilot_result = {
            "ok": True,
            "dry_run": True,
            "pr_count": len(prs),
            "parsed_pr_refs": parsed_refs,
            "components": _to_json_safe(graph.components()),
            "singletons": _to_json_safe(graph.singletons()),
            "coupled_batches": _to_json_safe(graph.coupled_batches()),
            "overlap_matrix": _to_json_safe(graph.overlap_matrix()),
            "barriers_by_pr": _to_json_safe(graph.barriers_by_pr()),
            "dependencies": _to_json_safe(graph.dependencies()),
        }
        lbl = OutcomeLabel.SOUND
    except Exception as exc:
        train_autopilot_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        lbl = OutcomeLabel.UNSOUND

    organs_invoked.append("train_autopilot")
    organ_labels.append(lbl)
    ledger_events.extend(
        _emit_organ_lifecycle(
            resolved_root,
            pipeline_exec_id=execution_id,
            capability_id="train_autopilot",
            outcome_label=lbl,
            effective=can_credit and train_autopilot_result.get("pr_count", 0) > 0,
            provenance={"pr_count": train_autopilot_result.get("pr_count")},
        )
    )

    # 4c. train_state (read-only lock inspection unless exercise_lock=True)
    try:
        from fractalpus.train_state import (
            acquire_train_lock,
            get_train_lock_path,
            inspect_train_lock,
            release_train_lock,
        )

        scope = str(spec.get("scope", "default"))
        lock_path = get_train_lock_path(ops_dir, scope)
        lock_status = inspect_train_lock(ops_dir, scope)
        lock_exercise: dict[str, Any] | None = None
        if spec.get("exercise_lock", False):
            with tempfile.TemporaryDirectory(prefix="fractalpus-lock-check-") as tmp_ops:
                acquired = acquire_train_lock(tmp_ops, scope=scope, run_id=execution_id)
                tok = (
                    acquired.get("owner_token", "")
                    if isinstance(acquired, dict)
                    else str(getattr(acquired, "owner_token", "") or "")
                )
                lp = (
                    acquired.get("lock_path")
                    if isinstance(acquired, dict)
                    else getattr(acquired, "lock_path", None)
                ) or get_train_lock_path(tmp_ops, scope)
                released = release_train_lock(lp, tok) if tok else False
                lock_exercise = {"acquired": bool(tok), "released": bool(released)}

        train_state_result = {
            "ok": True,
            "scope": scope,
            "lock_path": str(lock_path),
            "lock_status": _to_json_safe(lock_status),
            "lock_exercise": lock_exercise,
        }
        lbl = OutcomeLabel.SOUND
    except Exception as exc:
        train_state_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        lbl = OutcomeLabel.UNSOUND

    organs_invoked.append("train_state")
    organ_labels.append(lbl)
    ledger_events.extend(
        _emit_organ_lifecycle(
            resolved_root,
            pipeline_exec_id=execution_id,
            capability_id="train_state",
            outcome_label=lbl,
            effective=can_credit and (
                train_state_result.get("lock_exercise") == {"acquired": True, "released": True}
                or bool(train_state_result.get("lock_status", {}).get("payload"))
            ),
            provenance={
                "scope": train_state_result.get("scope"),
                "lock_exercise": train_state_result.get("lock_exercise"),
                "held": train_state_result.get("lock_status", {}).get("held"),
            },
        )
    )

    # 4d. roadmap_sync (offline-first; graceful UNOBSERVED if gh unavailable)
    try:
        from fractalpus.roadmap_sync import (
            list_milestones,
            load_offline_board_cache,
            render_roadmap_markdown,
        )

        repo_slug = str(spec.get("repo", "josh-p-dev/Fractalpus"))
        offline_cache = load_offline_board_cache(repo_root=resolved_root)
        milestones: list[dict[str, Any]] = []
        issues: list[dict[str, Any]] = []
        source = "offline_none"
        note: str | None = None

        if isinstance(offline_cache, dict) and bool(offline_cache.get("available")) and bool(offline_cache.get("ok")):
            milestones = list(offline_cache.get("milestones") or [])
            issues = list(offline_cache.get("issues") or [])
            source = "offline_cache"

        if can_credit and spec.get("live_gh") is True and not milestones:
            try:
                milestones = list_milestones(repo_slug, state=str(spec.get("milestone_state", "open")))
                source = "live_gh"
            except Exception as gh_exc:
                source = "offline_fallback"
                note = f"gh unavailable: {type(gh_exc).__name__}: {gh_exc}"

        rendered_md: str | None = None
        if milestones or issues or spec.get("render_empty", False):
            rendered_md = render_roadmap_markdown(
                repo_slug,
                milestones=milestones,
                issues=issues,
            )

        has_data = bool(milestones or issues)
        roadmap_sync_result = {
            "ok": True,
            "repo": repo_slug,
            "source": source,
            "milestone_count": len(milestones),
            "issue_count": len(issues),
            "roadmap_markdown": rendered_md,
            "note": note,
        }
        lbl = OutcomeLabel.SOUND if has_data else OutcomeLabel.UNOBSERVED
    except Exception as exc:
        roadmap_sync_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        lbl = OutcomeLabel.UNSOUND

    organs_invoked.append("roadmap_sync")
    organ_labels.append(lbl)
    ledger_events.extend(
        _emit_organ_lifecycle(
            resolved_root,
            pipeline_exec_id=execution_id,
            capability_id="roadmap_sync",
            outcome_label=lbl,
            effective=can_credit and bool(roadmap_sync_result.get("roadmap_markdown")),
            provenance={"source": roadmap_sync_result.get("source")},
        )
    )

    agg_label = reduce_outcome_labels(organ_labels)
    ok = agg_label is not OutcomeLabel.UNSOUND
    if bool(spec.get("emit_pipeline_receipt")):
        _emit_mesh_decision_effect(
            _EVAL_RELEASE_ORGAN_ID,
            consumer_id=_EVAL_RELEASE_CONSUMER_ID,
            activation_mechanism=_EVAL_RELEASE_ACTIVATION,
            before="pending:run_release_intelligence",
            after=f"completed:run_release_intelligence:{agg_label.value}",
            receipt_id=execution_id,
            phase="session_start",
            effective=can_credit and agg_label is OutcomeLabel.SOUND,
            crashed=False,
            provenance=_spec_provenance(spec),
            ops_dir=ops_dir if ops_dir.is_dir() else None,
            repo_root=resolved_root,
            execution_id=f"{execution_id}:decision_effect",
            detail={
                "pipeline": "run_release_intelligence",
                "outcome_label": agg_label.value,
                "organs_invoked": organs_invoked,
                "ok": ok,
            },
        )
    return _to_json_safe(
        {
            "ok": ok,
            "execution_id": execution_id,
            "release_train_result": release_train_result,
            "train_autopilot_result": train_autopilot_result,
            "train_state_result": train_state_result,
            "roadmap_sync_result": roadmap_sync_result,
            "outcome_label": agg_label.value,
            "organs_invoked": organs_invoked,
            "ledger_events": ledger_events,
        }
    )


# ---------------------------------------------------------------------------
# 5. Live Probes + Self-Host Dogfood Pipeline
# ---------------------------------------------------------------------------


def run_live_probes_pipeline(
    probe_spec: dict[str, Any] | list[str] | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run bounded ``live_probes`` and ``self_host_dogfood`` checks with ledger receipts."""
    spec = {"probe_ids": probe_spec} if isinstance(probe_spec, list) else dict(probe_spec or {})
    resolved_root = _resolve_repo_root(repo_root)
    can_credit = work_allowed(resolved_root, spec)
    verified_count = 0
    execution_id = _new_execution_id("live_probes")
    organs_invoked: list[str] = []
    ledger_events: list[dict[str, Any]] = []
    organ_labels: list[OutcomeLabel] = []

    # 5a. live_probes
    probe_ids = spec.get("probe_ids")
    try:
        from fractalpus.live_probes import (
            PROBE_SPECS,
            effective_budget_ms,
            format_table,
            run_live_probes,
        )

        report = run_live_probes(
            repo_root=resolved_root,
            include_network=bool(spec.get("include_network", False)),
            skip_live=not can_credit or bool(spec.get("skip_live", False)),
            probe_ids=list(probe_ids) if probe_ids is not None else None,
            global_budget_ms=int(spec.get("global_budget_ms", 1950)),
        )
        summary = report.get("summary", {}) if isinstance(report, dict) else {}
        failed_count = int(summary.get("FAILED", 0)) + int(summary.get("TIMED_OUT", 0))
        verified_count = int(summary.get("LIVE_VERIFIED", 0)) + int(summary.get("UNIT_VERIFIED", 0))
        live_probes_result = {
            "ok": failed_count == 0,
            "report": _to_json_safe(report),
            "table": format_table(report),
            "effective_budgets_ms": {s.id: effective_budget_ms(s) for s in PROBE_SPECS},
        }
        if failed_count > 0:
            lbl = OutcomeLabel.UNSOUND
        elif verified_count == 0 or spec.get("skip_live"):
            lbl = OutcomeLabel.UNOBSERVED
        else:
            lbl = OutcomeLabel.SOUND
    except Exception as exc:
        live_probes_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        lbl = OutcomeLabel.UNSOUND

    organs_invoked.append("live_probes")
    organ_labels.append(lbl)
    ledger_events.extend(
        _emit_organ_lifecycle(
            resolved_root,
            pipeline_exec_id=execution_id,
            capability_id="live_probes",
            outcome_label=lbl,
            effective=can_credit and verified_count > 0,
            provenance={"verified_count": verified_count},
        )
    )

    # 5b. self_host_dogfood (isolated temp ops_dir unless explicitly provided)
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    try:
        from fractalpus.self_host_dogfood import (
            query_graveyard_for_brief,
            run_self_host_dogfood_cycle,
            seed_causal_graveyard,
            verify_downstream_onboarding_defaults,
        )

        if spec.get("ops_dir") and can_credit:
            dogfood_ops_dir = _work_dir(resolved_root, spec["ops_dir"])
            dogfood_ops_dir.mkdir(parents=True, exist_ok=True)
        else:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="fractalpus-dogfood-")
            dogfood_ops_dir = Path(tmp_ctx.name)

        live_mode = can_credit and verified_count > 0 and spec.get("live_mode") is True
        if not can_credit or probe_ids == []:
            self_host_dogfood_result = {"ok": True, "mode": "skipped"}
            lbl = OutcomeLabel.UNOBSERVED
        elif bool(spec.get("lightweight", False)):
            seeded = seed_causal_graveyard(dogfood_ops_dir)
            recalled = query_graveyard_for_brief(
                globs=list(spec.get("globs") or ["fractalpus/**"]),
                tags=list(spec.get("tags") or ["verification"]),
                ops_dir=dogfood_ops_dir,
            )
            defaults_receipt = verify_downstream_onboarding_defaults(
                dogfood_ops_dir,
                live_mode=live_mode,
                repo_root=resolved_root,
            )
            ok = getattr(defaults_receipt, "status", "error") == "ok"
            self_host_dogfood_result = {
                "ok": ok,
                "mode": "lightweight",
                "seeded_graveyard": _to_json_safe(seeded),
                "graveyard_recall": _to_json_safe(recalled),
                "downstream_defaults": _to_json_safe(defaults_receipt),
            }
            lbl = OutcomeLabel.SOUND if ok else OutcomeLabel.UNSOUND
        else:
            cycle_report = run_self_host_dogfood_cycle(
                repo_root=resolved_root,
                ops_dir=dogfood_ops_dir,
                live_mode=live_mode,
            )
            status = getattr(cycle_report, "overall_status", None)
            if status is None:
                status = getattr(cycle_report, "status", None)
            if status is None and isinstance(cycle_report, dict):
                status = cycle_report.get("overall_status") or cycle_report.get("status")
            ok = status == "ok"
            self_host_dogfood_result = {
                "ok": ok,
                "mode": "full_cycle",
                "status": status,
                "report": _to_json_safe(cycle_report),
            }
            lbl = OutcomeLabel.SOUND if ok else OutcomeLabel.UNSOUND
    except Exception as exc:
        self_host_dogfood_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        lbl = OutcomeLabel.UNSOUND
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    organs_invoked.append("self_host_dogfood")
    organ_labels.append(lbl)
    ledger_events.extend(
        _emit_organ_lifecycle(
            resolved_root,
            pipeline_exec_id=execution_id,
            capability_id="self_host_dogfood",
            outcome_label=lbl,
            effective=can_credit and verified_count > 0 and self_host_dogfood_result.get("ok") is True,
            provenance={
                "mode": self_host_dogfood_result.get("mode"),
                "verified_count": verified_count,
            },
        )
    )

    agg_label = reduce_outcome_labels(organ_labels)
    ok = agg_label is not OutcomeLabel.UNSOUND
    if bool(spec.get("emit_pipeline_receipt")):
        _emit_mesh_decision_effect(
            _EVAL_RELEASE_ORGAN_ID,
            consumer_id=_EVAL_RELEASE_CONSUMER_ID,
            activation_mechanism=_EVAL_RELEASE_ACTIVATION,
            before="pending:run_live_probes_pipeline",
            after=f"completed:run_live_probes_pipeline:{agg_label.value}",
            receipt_id=execution_id,
            phase="session_start",
            effective=can_credit and agg_label is OutcomeLabel.SOUND and verified_count > 0,
            crashed=False,
            provenance=_spec_provenance(spec),
            repo_root=resolved_root,
            execution_id=f"{execution_id}:decision_effect",
            detail={
                "pipeline": "run_live_probes_pipeline",
                "outcome_label": agg_label.value,
                "organs_invoked": organs_invoked,
                "ok": ok,
            },
        )
    return _to_json_safe(
        {
            "ok": ok,
            "execution_id": execution_id,
            "live_probes_result": live_probes_result,
            "self_host_dogfood_result": self_host_dogfood_result,
            "outcome_label": agg_label.value,
            "organs_invoked": organs_invoked,
            "ledger_events": ledger_events,
        }
    )
