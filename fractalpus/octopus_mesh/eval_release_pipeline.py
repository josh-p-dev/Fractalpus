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

from fractalpus.capability_discovery import record_capability_event
from fractalpus.outcome_labels import (
    OutcomeLabel,
    normalize_outcome_label,
    reduce_outcome_labels,
)

__all__ = (
    "run_arena_eval",
    "run_transfer_gate",
    "run_polyglot_onboard",
    "run_release_intelligence",
    "run_live_probes_pipeline",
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
    outcome_label: OutcomeLabel | str,
    effective: bool = True,
    provenance: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Emit ``invoked`` -> ``executed`` -> ``effective`` ledger receipts.

    Prefers ``fractalpus.octopus_mesh.ledger.emit_organ_receipt`` when Lane A's
    ledger helper is present, otherwise falls back directly to
    ``fractalpus.capability_discovery.record_capability_event``.
    """
    label = normalize_outcome_label(outcome_label).value
    base_prov: dict[str, Any] = {
        "pipeline_exec_id": pipeline_exec_id,
        "outcome_label": label,
        "lane": "octopus_4_c_eval_release",
    }
    if provenance:
        base_prov.update(_to_json_safe(dict(provenance)))

    organ_exec_id = f"{pipeline_exec_id}:{capability_id}"

    # Lazy hook into Lane A's canonical ledger helper when available.
    try:
        from fractalpus.octopus_mesh.ledger import emit_organ_receipt  # type: ignore[import-not-found]

        emitted = emit_organ_receipt(
            ledger_root,
            capability_id=capability_id,
            execution_id=organ_exec_id,
            outcome_label=label,
            effective=effective,
            provenance=base_prov,
        )
        if isinstance(emitted, list):
            return [_to_json_safe(ev) for ev in emitted]
        if isinstance(emitted, dict):
            return [_to_json_safe(emitted)]
    except ImportError:
        pass
    except Exception:
        # Fall back cleanly to capability_discovery if signature differs.
        pass

    events: list[dict[str, Any]] = []
    ev_invoked = record_capability_event(
        ledger_root,
        stage="invoked",
        capability_id=capability_id,
        execution_id=organ_exec_id,
        provenance=base_prov,
    )
    events.append(_to_json_safe(ev_invoked))
    parent_id = ev_invoked.get("event_id") if isinstance(ev_invoked, dict) else None

    ev_executed = record_capability_event(
        ledger_root,
        stage="executed",
        capability_id=capability_id,
        execution_id=organ_exec_id,
        parent_event_id=parent_id,
        provenance=base_prov,
    )
    events.append(_to_json_safe(ev_executed))
    exec_parent_id = ev_executed.get("event_id") if isinstance(ev_executed, dict) else parent_id

    if effective:
        ev_effective = record_capability_event(
            ledger_root,
            stage="effective",
            capability_id=capability_id,
            execution_id=organ_exec_id,
            parent_event_id=exec_parent_id,
            provenance=base_prov,
        )
        events.append(_to_json_safe(ev_effective))

    return events


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Arena Eval Pipeline
# ---------------------------------------------------------------------------


def run_arena_eval(
    eval_spec: dict[str, Any],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run integrated arena, arena_v2, frontier_arena_v2, and research_swarm evaluation.

    Uses isolated temporary storage unless ``eval_spec["state_dir"]`` is set,
    and avoids outbound network requests unless ``eval_spec["run_research_swarm"]``
    is explicitly ``True`` with ``urls``.
    """
    spec = dict(eval_spec or {})
    ledger_root = _resolve_repo_root(repo_root)
    execution_id = _new_execution_id("arena_eval")
    organs_invoked: list[str] = []
    ledger_events: list[dict[str, Any]] = []
    organ_labels: list[OutcomeLabel] = []

    state_dir_raw = spec.get("state_dir")
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    if state_dir_raw:
        work_dir = Path(state_dir_raw).expanduser().resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
    else:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="fractalpus-arena-eval-")
        work_dir = Path(tmp_ctx.name)

    arena_result: dict[str, Any] = {}
    arena_v2_result: dict[str, Any] = {}
    frontier_result: dict[str, Any] = {}
    research_swarm_result: dict[str, Any] = {}

    try:
        # 1a. fractalpus.arena.{eval_core, pareto_archive, organ_discovery, singularity_arena}
        try:
            from fractalpus.arena.eval_core import (
                canonical_sha256,
                check_budget_parity,
                sanitize_prompt_obj,
                wilson_lower_bound,
            )
            from fractalpus.arena.organ_discovery import build_dynamic_organ_inventory
            from fractalpus.arena.pareto_archive import (
                ParetoArchive,
                ParetoMetrics,
                compute_pareto_ranks,
            )
            from fractalpus.arena.singularity_arena import (
                build_arena_evaluator_manifest,
                compare_release_receipts,
            )

            sample_prompt = sanitize_prompt_obj(
                spec.get("sample_prompt", {"task": "eval_smoke", "witness_solution": "hidden"})
            )
            parity_ok, parity_ratio = check_budget_parity(
                int(spec.get("specialist_tokens", 1000)),
                int(spec.get("generalist_tokens", 1020)),
            )
            wilson_lb = wilson_lower_bound(
                int(spec.get("wins", 8)),
                int(spec.get("total_trials", 10)),
            )
            eval_core_info = {
                "prompt_sha256": canonical_sha256(sample_prompt),
                "witness_stripped": "witness_solution" not in sample_prompt,
                "budget_parity_ok": parity_ok,
                "budget_parity_ratio": round(parity_ratio, 6),
                "wilson_lower_bound": round(wilson_lb, 6),
            }

            archive = ParetoArchive(work_dir / "pareto_archive")
            candidates = spec.get("pareto_candidates") or [
                {
                    "candidate_id": "cand_base",
                    "holdout_pass_rate": 0.72,
                    "median_latency_ms": 140.0,
                    "est_cost_usd": 0.02,
                    "anti_fossilization_score": 0.65,
                },
                {
                    "candidate_id": "cand_next",
                    "parent_id": "cand_base",
                    "holdout_pass_rate": 0.85,
                    "median_latency_ms": 110.0,
                    "est_cost_usd": 0.015,
                    "anti_fossilization_score": 0.78,
                },
            ]
            for idx, cand in enumerate(candidates):
                metrics = ParetoMetrics(
                    holdout_pass_rate=float(cand.get("holdout_pass_rate", 0.5)),
                    median_latency_ms=float(cand.get("median_latency_ms", 100.0)),
                    est_cost_usd=float(cand.get("est_cost_usd", 0.01)),
                    anti_fossilization_score=float(cand.get("anti_fossilization_score", 0.5)),
                )
                archive.add_node(
                    candidate_id=str(cand.get("candidate_id", f"cand_{idx}")),
                    parent_id=cand.get("parent_id"),
                    artifact_kind=str(cand.get("artifact_kind", "prompt_cell")),
                    metrics=metrics,
                    patch_sha256=str(cand.get("patch_sha256", _sha256_text(f"cand_{idx}"))),
                    generation=int(cand.get("generation", idx)),
                )
            ranks = compute_pareto_ranks(archive.nodes())
            integrity = archive.verify_archive_integrity()
            pareto_info = {
                "summary": archive.to_summary_dict(),
                "ranks": ranks,
                "frontier_count": len(archive.frontier()),
                "integrity": integrity,
            }

            inventory = build_dynamic_organ_inventory()
            manifest = build_arena_evaluator_manifest()
            comparison_info: dict[str, Any] | None = None
            baseline_receipt = spec.get("baseline_receipt")
            candidate_receipt = spec.get("candidate_receipt")
            if baseline_receipt is not None and candidate_receipt is not None:
                comp = compare_release_receipts(baseline_receipt, candidate_receipt)
                comparison_info = _to_json_safe(comp)

            arena_result = {
                "ok": bool(integrity.get("ok", True)) if isinstance(integrity, dict) else True,
                "eval_core": eval_core_info,
                "pareto_archive": _to_json_safe(pareto_info),
                "organ_discovery": {
                    "organ_count": inventory.get("organ_count", 0),
                    "arena_submodule_count": inventory.get("arena_submodule_count", 0),
                    "arena_submodules": inventory.get("arena_submodules", []),
                },
                "singularity_arena": {
                    "evaluator_manifest": _to_json_safe(manifest),
                    "comparison": comparison_info,
                },
            }
            lbl = OutcomeLabel.SOUND if arena_result["ok"] else OutcomeLabel.UNSOUND
        except Exception as exc:
            arena_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            lbl = OutcomeLabel.UNSOUND

        organs_invoked.append("arena")
        organ_labels.append(lbl)
        ledger_events.extend(
            _emit_organ_lifecycle(
                ledger_root,
                pipeline_exec_id=execution_id,
                capability_id="arena",
                outcome_label=lbl,
                effective=(lbl is OutcomeLabel.SOUND),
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
                MultiMetricEValueGateV2,
                default_canonical_axes,
            )
            from fractalpus.arena_v2.signed_leaderboard import (
                ReleaseMetrics,
                SignedParetoLeaderboard,
            )

            axes = default_canonical_axes()
            gate = MultiMetricEValueGateV2(axes=axes, alpha=float(spec.get("alpha", 0.05)))
            pairs = spec.get("paired_metrics") or [
                (
                    {"quality": 0.72, "latency": 140.0, "cost_per_task": 0.02, "anti_fossilization": 0.65, "visual_grounding": 0.7},
                    {"quality": 0.85, "latency": 110.0, "cost_per_task": 0.015, "anti_fossilization": 0.78, "visual_grounding": 0.82},
                )
            ]
            for base_m, cand_m in pairs:
                gate.update_pair(base_m, cand_m)
            evalue_verdict = gate.evaluate(critical_checks_ok=bool(spec.get("critical_checks_ok", True)))

            lb_path = work_dir / "pareto_leaderboard.jsonl"
            neg_ledger_path = work_dir / "negative_ledger.jsonl"
            lb = SignedParetoLeaderboard(lb_path)
            rel_metrics = ReleaseMetrics(
                quality_score=float(spec.get("quality_score", 0.85)),
                median_latency_ms=float(spec.get("median_latency_ms", 110.0)),
                cost_per_task_usd=float(spec.get("cost_per_task_usd", 0.015)),
                effective_parallelism=float(spec.get("effective_parallelism", 4.0)),
            )
            lb.append_entry(
                release_tag=str(spec.get("release_tag", "0.1.0")),
                commit_sha=str(spec.get("commit_sha", "0" * 40)),
                metrics=rel_metrics,
                evidence_sha256=_sha256_text(execution_id),
                evidence_class="sandbox_verified",
            )
            chain_check = lb.verify_chain()
            frontier_entries = lb.compute_pareto_frontier()

            fw = EvalFirewall(
                EvalFirewallConfig(
                    negative_ledger_path=neg_ledger_path,
                    leaderboard_path=lb_path,
                    require_holdout_novelty=False,
                )
            )
            cand_spec = spec.get("mutant_candidate") or {}
            mutant = MutantCandidate(
                mutant_id=str(cand_spec.get("mutant_id", "mut_smoke_001")),
                proposal_id=str(cand_spec.get("proposal_id", "prop_smoke_001")),
                target_path=str(cand_spec.get("target_path", "sample_module.py")),
                before_source=cand_spec.get("before_source", "def f(x):\n    return x\n"),
                after_source=cand_spec.get("after_source", "def f(x):\n    return x + 1\n"),
                diff_text=cand_spec.get("diff_text", ""),
                release_tag=str(cand_spec.get("release_tag", "0.1.1")),
                paired_observations=pairs,
            )
            fw_verdict = fw.evaluate(mutant)

            chain_ok = (
                bool(chain_check[0])
                if isinstance(chain_check, tuple)
                else bool(chain_check)
            )
            arena_v2_result = {
                "ok": chain_ok,
                "evalue_gate_v2": _to_json_safe(evalue_verdict),
                "axes": [a.name if hasattr(a, "name") else str(a) for a in axes],
                "eval_firewall": _to_json_safe(fw_verdict),
                "signed_leaderboard": {
                    "chain_ok": chain_ok,
                    "chain_detail": _to_json_safe(chain_check),
                    "frontier_count": len(frontier_entries),
                },
            }
            lbl = OutcomeLabel.SOUND if chain_ok else OutcomeLabel.UNSOUND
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
                effective=(lbl is OutcomeLabel.SOUND),
            )
        )

        # 1c. fractalpus.frontier_arena_v2
        try:
            from fractalpus.frontier_arena_v2 import (
                ArenaTask,
                FrontierArenaV2,
                TrialOutcome,
            )

            fa = FrontierArenaV2()
            suite_id = str(spec.get("suite_id", "suite_smoke_v1"))
            domain = str(spec.get("domain", "core_eval"))
            raw_tasks = spec.get("frontier_tasks") or [
                {
                    "task_id": "t1",
                    "difficulty": 0.5,
                    "prompt_or_ast": {"expr": "1+1"},
                    "witness_solution": 2,
                },
                {
                    "task_id": "t2",
                    "difficulty": 0.7,
                    "prompt_or_ast": {"expr": "2*3"},
                    "witness_solution": 6,
                },
            ]
            arena_tasks = [
                ArenaTask(
                    task_id=str(t["task_id"]),
                    suite_id=suite_id,
                    domain=domain,
                    difficulty=float(t.get("difficulty", 0.5)),
                    canary_hash=str(t.get("canary_hash", _sha256_text(f"{suite_id}:{t['task_id']}"))),
                    prompt_or_ast=t.get("prompt_or_ast", {}),
                    witness_solution=t.get("witness_solution"),
                )
                for t in raw_tasks
            ]
            fa.register_suite(suite_id, domain, arena_tasks)
            raw_outcomes = spec.get("frontier_outcomes") or [
                {
                    "arm_id": "arm_baseline",
                    "task_id": arena_tasks[0].task_id,
                    "passed": True,
                    "cost_usd": 0.01,
                    "latency_ms": 120.0,
                    "model_family": "gemini",
                    "input_tokens": 100,
                    "output_tokens": 50,
                },
                {
                    "arm_id": "arm_candidate",
                    "task_id": arena_tasks[0].task_id,
                    "passed": True,
                    "cost_usd": 0.008,
                    "latency_ms": 95.0,
                    "model_family": "gemini",
                    "input_tokens": 100,
                    "output_tokens": 45,
                },
            ]
            for out in raw_outcomes:
                fa.record_outcome(
                    TrialOutcome(
                        arm_id=str(out["arm_id"]),
                        suite_id=suite_id,
                        task_id=str(out["task_id"]),
                        passed=bool(out.get("passed", False)),
                        cost_usd=float(out.get("cost_usd", 0.0)),
                        latency_ms=float(out.get("latency_ms", 0.0)),
                        model_family=str(out.get("model_family", "")),
                        input_tokens=int(out.get("input_tokens", 0)),
                        output_tokens=int(out.get("output_tokens", 0)),
                    )
                )
            sat = fa.check_saturation(suite_id)
            lb_report = fa.compute_leaderboard(honesty_tag="unit_verified")
            frontier_result = {
                "ok": True,
                "suite_id": suite_id,
                "saturation": _to_json_safe(sat),
                "leaderboard": _to_json_safe(lb_report),
            }
            lbl = OutcomeLabel.SOUND
        except Exception as exc:
            frontier_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            lbl = OutcomeLabel.UNSOUND

        organs_invoked.append("frontier_arena_v2")
        organ_labels.append(lbl)
        ledger_events.extend(
            _emit_organ_lifecycle(
                ledger_root,
                pipeline_exec_id=execution_id,
                capability_id="frontier_arena_v2",
                outcome_label=lbl,
                effective=(lbl is OutcomeLabel.SOUND),
            )
        )

        # 1d. fractalpus.research_swarm (headroom probe by default; full run if opted in)
        try:
            from fractalpus.research_swarm import (
                compute_dynamic_headroom,
                run_research_swarm,
            )

            headroom = compute_dynamic_headroom()
            run_swarm_flag = bool(spec.get("run_research_swarm", False))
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
                research_swarm_result = {
                    "ok": True,
                    "mode": "full_run",
                    "headroom": _to_json_safe(headroom),
                    "report": _to_json_safe(swarm_report),
                }
                lbl = OutcomeLabel.SOUND
            else:
                research_swarm_result = {
                    "ok": True,
                    "mode": "headroom_only",
                    "headroom": _to_json_safe(headroom),
                    "note": "Skipped outbound network swarm run (opt in via run_research_swarm=True + urls).",
                }
                lbl = OutcomeLabel.SOUND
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
                effective=(lbl is OutcomeLabel.SOUND),
            )
        )
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    agg_label = reduce_outcome_labels(organ_labels)
    return _to_json_safe(
        {
            "ok": agg_label is not OutcomeLabel.UNSOUND,
            "execution_id": execution_id,
            "arena_result": arena_result,
            "arena_v2_result": arena_v2_result,
            "frontier_result": frontier_result,
            "research_swarm_result": research_swarm_result,
            "outcome_label": agg_label.value,
            "organs_invoked": organs_invoked,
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
    _ = options  # reserved for forward-compatible flags
    target_path = Path(target_repo).expanduser().resolve()
    ledger_root = _resolve_repo_root(repo_root) if repo_root is not None else target_path
    execution_id = _new_execution_id("transfer_gate")
    organs_invoked = ["downstream_transfer_gate"]

    try:
        from fractalpus.downstream_transfer_gate import run_downstream_transfer_gate

        result = run_downstream_transfer_gate(repo_root=target_path)
        gate_ok = bool(result.get("ok")) if isinstance(result, dict) else False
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
        effective=gate_ok,
        provenance={"target_repo": str(target_path)},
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
    apply_flag = bool(opts.get("apply", False))
    target_path = Path(target_repo).expanduser().resolve()
    ledger_root = _resolve_repo_root(repo_root) if repo_root is not None else target_path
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
        effective=(lbl is OutcomeLabel.SOUND),
        provenance={"target_repo": str(target_path), "apply": apply_flag},
    )
    return _to_json_safe(
        {
            "ok": lbl is OutcomeLabel.SOUND,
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
    ops_dir = Path(spec.get("ops_dir") or (resolved_root / ".ops")).expanduser().resolve()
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
            effective=(lbl is OutcomeLabel.SOUND),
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
            effective=(lbl is OutcomeLabel.SOUND),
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
            effective=(lbl is OutcomeLabel.SOUND),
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

        if bool(spec.get("live_gh", False)) and not milestones:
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

        has_data = source in ("offline_cache", "live_gh")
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
            effective=(lbl is OutcomeLabel.SOUND),
        )
    )

    agg_label = reduce_outcome_labels(organ_labels)
    return _to_json_safe(
        {
            "ok": agg_label is not OutcomeLabel.UNSOUND,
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
    probe_spec: dict[str, Any] | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run bounded ``live_probes`` and ``self_host_dogfood`` checks with ledger receipts."""
    spec = dict(probe_spec or {})
    resolved_root = _resolve_repo_root(repo_root)
    execution_id = _new_execution_id("live_probes")
    organs_invoked: list[str] = []
    ledger_events: list[dict[str, Any]] = []
    organ_labels: list[OutcomeLabel] = []

    # 5a. live_probes
    try:
        from fractalpus.live_probes import (
            PROBE_SPECS,
            effective_budget_ms,
            format_table,
            run_live_probes,
        )

        probe_ids = spec.get("probe_ids")
        report = run_live_probes(
            repo_root=resolved_root,
            include_network=bool(spec.get("include_network", False)),
            skip_live=bool(spec.get("skip_live", False)),
            probe_ids=list(probe_ids) if probe_ids is not None else None,
            global_budget_ms=int(spec.get("global_budget_ms", 1950)),
        )
        summary = report.get("summary", {}) if isinstance(report, dict) else {}
        failed_count = int(summary.get("FAILED", 0)) + int(summary.get("TIMED_OUT", 0))
        live_probes_result = {
            "ok": failed_count == 0,
            "report": _to_json_safe(report),
            "table": format_table(report),
            "effective_budgets_ms": {s.id: effective_budget_ms(s) for s in PROBE_SPECS},
        }
        if failed_count > 0:
            lbl = OutcomeLabel.UNSOUND
        elif bool(spec.get("skip_live", False)):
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
            effective=(lbl is OutcomeLabel.SOUND),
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

        if spec.get("ops_dir"):
            dogfood_ops_dir = Path(spec["ops_dir"]).expanduser().resolve()
            dogfood_ops_dir.mkdir(parents=True, exist_ok=True)
        else:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="fractalpus-dogfood-")
            dogfood_ops_dir = Path(tmp_ctx.name)

        live_mode = bool(spec.get("live_mode", False))
        if bool(spec.get("lightweight", False)):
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
            effective=(lbl is OutcomeLabel.SOUND),
        )
    )

    agg_label = reduce_outcome_labels(organ_labels)
    return _to_json_safe(
        {
            "ok": agg_label is not OutcomeLabel.UNSOUND,
            "execution_id": execution_id,
            "live_probes_result": live_probes_result,
            "self_host_dogfood_result": self_host_dogfood_result,
            "outcome_label": agg_label.value,
            "organs_invoked": organs_invoked,
            "ledger_events": ledger_events,
        }
    )
