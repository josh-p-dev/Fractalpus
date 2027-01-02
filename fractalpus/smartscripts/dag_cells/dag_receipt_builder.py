"""Receipt models, exceptions, frontier telemetry, and finalization for DAG execution."""

from __future__ import annotations

import importlib
import json
import logging
import math
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_PRICING_BASIS
from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts.breakers import (
    BreakerResult,
    check_g1_preflight,
    check_g3_freshness_contract,
    check_g5_worktree_hygiene,
    check_g6_payload_merge_gate,
)
from fractalpus.smartscripts.cross_project_compounding import measure_compounding_delta
from fractalpus.smartscripts.dag import (
    DagNode,
    DagPlan,
    DagValidationError,
    canonical_hash,
)
from fractalpus.smartscripts.native_executor_bridge import (
    NATIVE_BACKEND as _NATIVE_BLOOD_BACKEND,
)
from fractalpus.smartscripts_cells.dag_and_fleet_helpers import (
    _emit_smartscript_live_receipt,
)

logger = logging.getLogger("fractalpus.smartscripts.runtime")

try:
    import smartscript_depot as _depot_pkg
    from smartscript_depot.core.verdicts import (
        AlignmentVerdict as _DepotAlignmentVerdict,
    )
    from smartscript_depot.core.verdicts import (
        ConstitutionalVerdictV1 as _DepotConstitutionalVerdictV1,
    )
    from smartscript_depot.core.verdicts import (
        canonical_json_dumps as _depot_canonical_json_dumps,
    )

    HAS_SMARTSCRIPT_DEPOT: bool = True
    _ACTIVE_BACKEND: str = "smartscript_depot"
except ImportError:
    _depot_pkg = None  # type: ignore[assignment]
    _DepotAlignmentVerdict = None  # type: ignore[assignment,misc]
    _DepotConstitutionalVerdictV1 = None  # type: ignore[assignment,misc]
    _depot_canonical_json_dumps = None  # type: ignore[assignment]
    HAS_SMARTSCRIPT_DEPOT = False
    _ACTIVE_BACKEND = "fallback"

_TIER_TO_TRAJECTORY_STEP: dict[str, tuple[str, str]] = {
    "tier2_jev_s1": ("system1_judge", "judge"),
    "tier3_escalate_s2": ("system2_escalate", "escalate"),
    "tier3_multimodal_s2": ("system2_escalate", "multimodal"),
    "tier0_motor": ("desktop", "act"),
    "tier_2_5_embedded_s2": ("system2_escalate", "solve"),
    "tier_2_5_agentic_explore": ("system2_escalate", "explore"),
}


def _validate_node_output(value: Any, *, path: str = "output") -> None:
    """Recursively reject non-finite float values (NaN, inf, -inf) in outputs/receipts."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DagValidationError(f"Non-finite float detected in {path}: {value!r}")
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            _validate_node_output(v, path=f"{path}.{k}")
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _validate_node_output(item, path=f"{path}[{idx}]")


def _parse_json_output(raw_text: str) -> tuple[bool, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        lines = lines[1:] if lines and lines[0].startswith("```") else lines
        lines = lines[:-1] if lines and lines[-1].strip() == "```" else lines
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
        _validate_node_output(parsed, path="json_output")
        return True, parsed
    except (ValueError, DagValidationError):
        return False, None


class DagExecutionError(RuntimeError):
    """Base exception raised when a ``smartscript.v2`` DAG execution fails."""


class TierBBlockedError(DagExecutionError):
    """Raised when a DAG node matches a Tier-B restricted action pattern."""


class BreakerTrippedError(DagExecutionError):
    """Raised when a G1–G6 circuit breaker trips and fail-closed raising is enabled."""

    def __init__(self, message: str, *, breaker_result: BreakerResult) -> None:
        super().__init__(message)
        self.breaker_result = breaker_result


@dataclass
class NodeExecutionReceipt:
    """Structured execution receipt for a single DAG node."""

    node_id: str
    node_kind: str
    wave_index: int
    execution_tier: str
    status: str
    latency_ms: float
    tokens_used: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    jev_call_id: str | None = None
    jev_model_id: str | None = None
    model_id: str | None = None
    tri_state: str | None = None
    breaker_results: list[dict[str, Any]] = field(default_factory=list)
    output: Any = None
    error: str | None = None
    cache_hit: bool = False
    backend: str = _ACTIVE_BACKEND

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["latency_ms"] = round(float(self.latency_ms), 4)
        data["tokens_used"] = int(self.tokens_used)
        data["input_tokens"] = int(self.input_tokens)
        data["output_tokens"] = int(self.output_tokens)
        data["estimated_cost_usd"] = float(self.estimated_cost_usd)
        data["cache_hit"] = bool(self.cache_hit)
        return data


@dataclass
class SmartScriptDagReceipt:
    """Aggregate execution receipt for a full ``smartscript.v2`` DAG run."""

    plan_id: str
    plan_hash: str
    status: str
    started_at_utc: str
    finished_at_utc: str
    total_latency_ms: float
    adaptive_concurrency: dict[str, Any]
    wave_count: int
    node_receipts: list[NodeExecutionReceipt]
    breaker_results: list[dict[str, Any]]
    schema_version: str = "smartscript.dag_receipt.v1"
    g8_verdict: dict[str, Any] | None = None
    total_tokens_used: int = 0
    total_estimated_cost_usd: float = 0.0
    pricing_basis: str = HOSTED_JEV_PRICING_BASIS
    hosted_jev_calls: int = 0
    tier3_escalations: int = 0
    error: str | None = None
    backend: str = _ACTIVE_BACKEND
    native_blood: bool = False
    native_fallback_reason: str | None = None
    frontier_verification: dict[str, Any] | None = None
    merkle_ledger: dict[str, Any] | None = None
    causal_blame: dict[str, Any] | None = None
    skill_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        resolved_skill_id = str(self.skill_id or self.plan_id or "").strip() or "unknown"
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "skill_id": resolved_skill_id,
            "plan_hash": self.plan_hash,
            "status": self.status,
            "started_at_utc": self.started_at_utc,
            "finished_at_utc": self.finished_at_utc,
            "total_latency_ms": round(float(self.total_latency_ms), 4),
            "adaptive_concurrency": dict(self.adaptive_concurrency),
            "wave_count": int(self.wave_count),
            "node_receipts": [r.to_dict() for r in self.node_receipts],
            "breaker_results": list(self.breaker_results),
            "g8_verdict": self.g8_verdict,
            "total_tokens_used": int(self.total_tokens_used),
            "total_estimated_cost_usd": round(float(self.total_estimated_cost_usd), 10),
            "pricing_basis": self.pricing_basis,
            "hosted_jev_calls": int(self.hosted_jev_calls),
            "tier3_escalations": int(self.tier3_escalations),
            "error": self.error,
            "backend": self.backend,
            "native_blood": bool(self.native_blood),
            "native_fallback_reason": self.native_fallback_reason,
            "frontier_verification": self.frontier_verification,
            "merkle_ledger": self.merkle_ledger,
            "causal_blame": self.causal_blame,
        }

    def to_jsonl_line(self) -> str:
        payload = self.to_dict()
        if HAS_SMARTSCRIPT_DEPOT and _depot_canonical_json_dumps is not None:
            return _depot_canonical_json_dumps(payload)
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    def write_jsonl(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(self.to_jsonl_line() + "\n")
        return target


def _fold_depot_verdict(status: str, plan_hash: str) -> dict[str, Any] | None:
    """Fold overall DAG status into a ``smartscript_depot.ConstitutionalVerdictV1``."""
    if not HAS_SMARTSCRIPT_DEPOT or _DepotConstitutionalVerdictV1 is None or _DepotAlignmentVerdict is None:
        return None
    mapping = {
        "ok": (_DepotAlignmentVerdict.ALIGNED.value, "proceed"),
        "blocked": (_DepotAlignmentVerdict.VIOLATION.value, "halt"),
        "escalated": (_DepotAlignmentVerdict.ESCALATE_TO_CURIOUS_S2.value, "escalate"),
        "error": (_DepotAlignmentVerdict.VIOLATION.value, "halt"),
    }
    verdict_val, g8_action = mapping.get(status, (_DepotAlignmentVerdict.ALIGNED.value, "proceed"))
    return _DepotConstitutionalVerdictV1(
        verdict=verdict_val,
        g8_action=g8_action,
        target_sha256=plan_hash,
        provenance="s0_deterministic",
    ).to_dict()


def _mk_receipt(
    node: DagNode,
    wave_index: int,
    tier: str,
    status: str,
    t0: float,
    breakers: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> NodeExecutionReceipt:
    return NodeExecutionReceipt(
        node_id=node.id,
        node_kind=node.kind,
        wave_index=wave_index,
        execution_tier=tier,
        status=status,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
        breaker_results=breakers if breakers is not None else [],
        **kwargs,
    )


def _emit_cerebellum_trajectory(
    *, trajectory_id: str, workflow_name: str, steps: list[Any], total_latency_ms: float,
    total_tokens: int, timestamp_utc: str, source_tier: str, state_dir: Path,
    repo_root: Path | str | None, inputs: dict[str, Any] | None = None,
    outputs: dict[str, Any] | None = None, provenance: str = "live_execution",
    session_id: str = "", metadata: dict[str, Any] | None = None,
) -> None:
    if not steps:
        return
    # Legacy cerebellum_daemon.LiveTrajectoryRecorder retired in ghost_hands core reset.
    return


def _record_dag_cerebellum_trajectory(
    *, plan: DagPlan, plan_hash: str, wave_count: int, status: str,
    node_receipts: list[NodeExecutionReceipt], total_latency_ms: float, total_tokens: int,
    timestamp_utc: str, state_dir: Path, repo_root: Path | str | None,
) -> None:
    try:
        from fractalpus.smartscripts.trajectory_cerebellum import TrajectoryStep

        steps = []
        for idx, nr in enumerate(node_receipts):
            modality, action = _TIER_TO_TRAJECTORY_STEP.get(
                nr.execution_tier, ("smartscript", "call") if nr.node_kind == "call" else ("cli", "exec")
            )
            outputs_dict = dict(nr.output) if isinstance(nr.output, Mapping) else ({} if nr.output is None else {"result": nr.output})
            steps.append(TrajectoryStep(
                step_index=idx, modality=modality, action=action,
                params={"node_id": nr.node_id, "node_kind": nr.node_kind, "wave_index": nr.wave_index},
                outputs=outputs_dict, latency_ms=float(nr.latency_ms), tokens_used=int(nr.tokens_used),
                succeeded=nr.status in {"ok", "verified_noop"}, metadata={"execution_tier": nr.execution_tier},
            ))
        _emit_cerebellum_trajectory(
            trajectory_id=f"{plan.plan_id}:{plan_hash[:12]}:{uuid.uuid4().hex[:8]}",
            workflow_name=str(plan.plan_id), steps=steps, total_latency_ms=total_latency_ms,
            total_tokens=total_tokens, timestamp_utc=timestamp_utc, source_tier="hybrid_dag",
            state_dir=state_dir, repo_root=repo_root,
            metadata={"plan_hash": plan_hash, "wave_count": int(wave_count), "status": status},
        )
    except Exception:  # noqa: BLE001, S110
        pass


def resolve_step_succeeded(res: Mapping[str, Any]) -> bool | None:
    """Return explicit bool ``succeeded`` when present, else ``None`` (never default to ``True``)."""
    raw = res.get("succeeded")
    return raw if isinstance(raw, bool) else None


def _record_live_cerebellum_trajectory(
    *, runtime: Any, manifest: Any, effective_inputs: Mapping[str, Any],
    step_outputs: list[dict[str, Any]], aggregate_outputs: Mapping[str, Any],
    receipt: Any, provenance: str | None, cerebellum_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> None:
    try:
        from fractalpus.smartscripts.native_portal_bridge import check_bucket_a_step
        from fractalpus.smartscripts.runtime_cells.store import _resolve_repo_root
        from fractalpus.smartscripts.trajectory_cerebellum import (
            CliAnchor,
            TrajectoryStep,
        )

        resolved_root = _resolve_repo_root(runtime.store.store_dir, repo_root)
        target_raw = cerebellum_dir if cerebellum_dir is not None else getattr(runtime, "cerebellum_dir", None)
        target_dir = Path(target_raw) if target_raw is not None else resolved_root / ".ops" / "cerebellum"
        out_by_idx = {item["step_index"]: dict(item) for item in step_outputs if isinstance(item, Mapping) and isinstance(item.get("step_index"), int)}
        traj_steps = []
        for idx, step in enumerate(manifest.steps or ()):
            res = out_by_idx.get(step.step_index, {})
            if res.get("skipped"):
                continue
            step_kind = str(getattr(step, "step_kind", "") or "").lower()
            raw_mod = str(getattr(step, "modality", "") or "").lower()
            is_cli = raw_mod == "cli" or step_kind in {"shell", "cli", "command", "native_command"}
            modality = "cli" if is_cli else (raw_mod or "cli")
            raw_act = str(getattr(step, "action", "") or step_kind or "shell")
            step_act = (raw_act if raw_act in {"assert_exit", "assert_stdout", "exec"} else "exec") if modality == "cli" else raw_act
            params = dict(getattr(step, "params", None) or {})
            meta: dict[str, Any] = {"step_kind": step_kind, "smartscript_action": raw_act}
            cli_anchor = None
            if is_cli:
                raw_argv = params.get("argv") or params.get("command_argv") or params.get("command")
                if isinstance(raw_argv, (list, tuple)) and raw_argv:
                    argv = [str(a) for a in raw_argv]
                    try:
                        check_bucket_a_step(argv=argv)
                    except Exception as guard_exc:  # noqa: BLE001
                        meta["bucket_a_warning"] = str(guard_exc)
                    cli_anchor = CliAnchor(argv=argv, cwd_pattern=str(params.get("cwd", "") or ""), expected_exit_code=0)
            traj_steps.append(TrajectoryStep(
                step_index=idx, modality=modality, action=step_act, params=params, cli_anchor=cli_anchor,
                outputs=dict(res.get("outputs") or {}) if isinstance(res.get("outputs"), Mapping) else {},
                latency_ms=float(res.get("latency_ms", 0.0) or 0.0), tokens_used=int(res.get("tokens_used", 0) or 0),
                succeeded=resolve_step_succeeded(res), metadata=meta,
            ))
        _emit_cerebellum_trajectory(
            trajectory_id=f"ss-{receipt.receipt_id[:12]}", workflow_name=str(manifest.skill_id),
            steps=traj_steps, inputs=dict(effective_inputs), outputs=dict(aggregate_outputs),
            provenance=str(provenance or manifest.provenance or "live_execution"),
            source_tier=str(receipt.execution_mode), session_id=str(receipt.execution_id or ""),
            total_latency_ms=float(receipt.latency_ms), total_tokens=int(receipt.tokens_used),
            timestamp_utc=str(receipt.timestamp_utc), state_dir=target_dir, repo_root=resolved_root,
            metadata={"skill_id": manifest.skill_id, "version": int(manifest.version), "workflow_name": str(manifest.workflow_name), "receipt_id": str(receipt.receipt_id)},
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Skipping live cerebellum trajectory recording for %s: %s", manifest.skill_id, exc)

# ---------------------------------------------------------------------------
# Frontier telemetry, Merkle ledger, causal blame, preflight, and finalize
# ---------------------------------------------------------------------------


def plan_to_frontier_manifest(plan: DagPlan) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    for node in plan.nodes:
        step: dict[str, Any] = {
            "id": node.id,
            "kind": node.kind,
            "ref": str(
                node.spec.get("ref")
                or node.spec.get("target_id")
                or node.spec.get("callable")
                or node.id
            ),
            "depends_on": list(node.depends_on),
        }
        for extra_key in (
            "op",
            "effects",
            "effect_row",
            "taint",
            "taint_sources",
            "taint_sinks",
            "inputs",
            "outputs",
            "params",
            "metadata",
        ):
            if extra_key in node.spec:
                step[extra_key] = node.spec[extra_key]
        steps.append(step)
    return {
        "schema_version": str(getattr(plan, "schema_version", "smartscript.v2")),
        "id": str(plan.plan_id),
        "name": str(plan.plan_id),
        "steps": steps,
    }


def run_frontier_pre_execution_gate(executor: Any, plan: DagPlan) -> dict[str, Any] | None:
    if not executor.enable_frontier_verification:
        return None
    try:
        bridge = importlib.import_module("fractalpus.bridges.ssdepot_v030_optimizer")
        optimize_fn = getattr(bridge, "optimize_and_verify_dag", None)
        if not callable(optimize_fn):
            return None
        manifest = plan_to_frontier_manifest(plan)
        result = optimize_fn(
            manifest,
            cost_profile=executor.frontier_cost_profile,
            policy=executor.frontier_policy,
        )
        return dict(result) if isinstance(result, Mapping) else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("Frontier pre-execution verification skipped (fail-open): %s", exc)
        return {
            "installed": False,
            "available": False,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


def resolve_merkle_ledger_db_path(executor: Any) -> Path | None:
    if executor.merkle_ledger_path is not None:
        return executor.merkle_ledger_path
    if executor.ops_dir is not None:
        return executor.ops_dir / "ledger" / "merkle_ledger.db"
    return None


def record_frontier_merkle_ledger(
    executor: Any,
    *,
    plan: DagPlan,
    node_receipts: list[NodeExecutionReceipt],
    run_id: str,
    status: str,
) -> dict[str, Any] | None:
    db_path = resolve_merkle_ledger_db_path(executor)
    if db_path is None or not node_receipts:
        return None
    store: Any = None
    try:
        ledger_mod = importlib.import_module("smartscript_depot.ledger")
        store_cls = getattr(ledger_mod, "MerkleLedgerStore", None)
        engine_cls = getattr(ledger_mod, "TimeTravelReplayEngine", None)
        spec_cls = getattr(ledger_mod, "ReplayStepSpec", None)
        if not (callable(store_cls) and callable(engine_cls) and callable(spec_cls)):
            return {
                "recorded": False,
                "available": False,
                "db_path": str(db_path),
                "run_id": run_id,
            }
        db_path.parent.mkdir(parents=True, exist_ok=True)
        node_deps = {n.id: tuple(n.depends_on) for n in plan.nodes}
        specs = []
        for rec in node_receipts:
            payload = {
                "node_id": rec.node_id,
                "status": rec.status,
                "ok": rec.status not in {"error", "blocked"},
                "error": rec.error,
                "output": rec.output
                if isinstance(rec.output, (dict, list, str, int, float, bool, type(None)))
                else str(rec.output),
            }
            specs.append(
                spec_cls(
                    step_id=rec.node_id,
                    fn=lambda _x, _p=payload: _p,
                    op_id=rec.node_kind,
                    depends_on=node_deps.get(rec.node_id, ()),
                    cost_usd=float(rec.estimated_cost_usd),
                )
            )
        store = store_cls(db_path)
        engine = engine_cls(store)
        recorded = engine.record_run(
            specs,
            {"plan_id": plan.plan_id, "status": status},
            script_id=str(plan.plan_id),
            run_id=run_id,
            metadata={"plan_id": plan.plan_id, "status": status},
        )
        merkle_root = getattr(recorded, "merkle_root", None) or getattr(recorded, "root_hash", None)
        return {
            "recorded": True,
            "available": True,
            "db_path": str(db_path),
            "run_id": str(getattr(recorded, "run_id", run_id)),
            "merkle_root": str(merkle_root) if merkle_root else None,
            "leaf_count": len(specs),
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("Frontier Merkle ledger recording skipped (fail-open): %s", exc)
        return {
            "recorded": False,
            "available": False,
            "db_path": str(db_path),
            "run_id": run_id,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        if store is not None:
            close_fn = getattr(store, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:  # noqa: BLE001, S110
                    pass


def compute_frontier_causal_blame(
    executor: Any,
    *,
    plan: DagPlan,
    node_receipts: list[NodeExecutionReceipt],
    run_id: str,
) -> dict[str, Any] | None:
    if not executor.enable_causal_blame or not any(r.status == "error" for r in node_receipts):
        return None
    try:
        bridge = importlib.import_module("fractalpus.bridges.ssdepot_v030_optimizer")
        blame_fn = getattr(bridge, "run_counterfactual_blame", None)
        if not callable(blame_fn):
            return None
        node_deps = {n.id: list(n.depends_on) for n in plan.nodes}
        obs = {
            "dag_id": str(plan.plan_id),
            "run_id": run_id,
            "steps": [
                {
                    "id": rec.node_id,
                    "depends_on": node_deps.get(rec.node_id, []),
                    "ok": rec.status not in {"error", "blocked"},
                    "value": rec.output
                    if isinstance(rec.output, (dict, list, str, int, float, bool, type(None)))
                    else str(rec.output),
                    "error": rec.error,
                    "cost_usd": float(rec.estimated_cost_usd),
                    "latency_ms": float(rec.latency_ms),
                    "kind": rec.node_kind,
                }
                for rec in node_receipts
            ],
        }
        result = blame_fn(observation_source=obs, run_id=run_id)
        if not isinstance(result, Mapping):
            return None
        causal_receipt = result.get("causal_receipt")
        blame_scores: dict[str, float] = {}
        minimal_failing_steps: list[str] = []
        if isinstance(causal_receipt, Mapping):
            ranked = causal_receipt.get("ranked_attributions") or []
            if isinstance(ranked, Sequence):
                for item in ranked:
                    if isinstance(item, Mapping):
                        sid = item.get("node_id") or item.get("step_id") or item.get("id")
                        score = item.get("shapley_value", item.get("blame_score", item.get("score")))
                        if sid is not None and score is not None:
                            blame_scores[str(sid)] = float(score)
            raw_min = causal_receipt.get("minimal_failing_subset") or []
            if isinstance(raw_min, Sequence) and not isinstance(raw_min, (str, bytes)):
                minimal_failing_steps = [str(s) for s in raw_min]
        return {
            "installed": bool(result.get("installed", False)),
            "available": bool(result.get("available", False)),
            "ok": bool(result.get("ok", False)),
            "blame_scores": blame_scores,
            "minimal_failing_steps": minimal_failing_steps,
            "causal_receipt": causal_receipt,
            "error": result.get("error"),
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("Frontier causal blame skipped (fail-open): %s", exc)
        return {
            "installed": False,
            "available": False,
            "ok": False,
            "blame_scores": {},
            "minimal_failing_steps": [],
            "causal_receipt": None,
            "error": f"{type(exc).__name__}: {exc}",
        }


def run_preflight_breakers(executor: Any) -> list[BreakerResult]:
    results = [
        check_g1_preflight(
            worktree_path=executor.worktree_path,
            required_paths=executor.required_paths,
            required_commands=executor.required_commands,
            require_python=executor.require_python,
            min_free_bytes=executor.min_free_bytes,
        )
    ]
    if executor.contract_required_keys or any(
        x is not None
        for x in (
            executor.contract_payload,
            executor.contract_timestamp_iso,
            executor.contract_max_age_s,
            executor.cli_path,
            executor.expected_subcommands,
        )
    ):
        results.append(
            check_g3_freshness_contract(
                payload=executor.contract_payload,
                required_keys=executor.contract_required_keys,
                timestamp_iso=executor.contract_timestamp_iso,
                max_age_s=executor.contract_max_age_s,
                cli_path=executor.cli_path,
                expected_subcommands=executor.expected_subcommands,
            )
        )
    if executor.forbidden_paths or any(
        x is not None
        for x in (executor.lock_path, executor.lock_pid, executor.repo_root, executor.base_ref, executor.head_ref)
    ):
        results.append(
            check_g5_worktree_hygiene(
                lock_path=executor.lock_path,
                lock_pid=executor.lock_pid,
                forbidden_paths=executor.forbidden_paths,
                repo_root=executor.repo_root,
                base_ref=executor.base_ref,
                head_ref=executor.head_ref,
            )
        )
    if executor.payload_required_keys or any(
        x is not None
        for x in (
            executor.raw_payload,
            executor.payload_max_bytes,
            executor.outage_tracker,
            executor.branch_name,
            executor.conflict_probe,
            executor.gate_exit_codes,
        )
    ):
        results.append(
            check_g6_payload_merge_gate(
                raw_payload=executor.raw_payload,
                required_keys=executor.payload_required_keys,
                max_bytes=executor.payload_max_bytes,
                outage_tracker=executor.outage_tracker,
                branch_name=executor.branch_name,
                disallowed_branches=executor.disallowed_branches,
                conflict_probe=executor.conflict_probe,
                gate_exit_codes=executor.gate_exit_codes,
            )
        )
    return results


def resolve_private_cerebellum_dir(executor: Any) -> Path | None:
    candidate = (
        Path(executor.cerebellum_dir)
        if executor.cerebellum_dir is not None
        else (
            Path(executor.repo_root) / ".ops" / "cerebellum"
            if executor.repo_root is not None
            else Path(".ops") / "cerebellum"
        )
    )
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if ".ops" in resolved.parts:
        return candidate
    repo_base = Path(executor.repo_root).resolve() if executor.repo_root is not None else Path.cwd().resolve()
    try:
        resolved.relative_to(repo_base)
        return None
    except ValueError:
        return candidate


def finalize_dag_receipt(
    executor: Any,
    *,
    plan: DagPlan,
    status: str,
    started_at_utc: str,
    t0: float,
    adaptive_concurrency: dict[str, Any],
    wave_count: int,
    node_receipts: list[NodeExecutionReceipt],
    breaker_results: list[dict[str, Any]],
    g8_verdict: dict[str, Any] | None = None,
    error: str | None = None,
    native_blood: bool = False,
    native_fallback_reason: str | None = None,
    frontier_verification: dict[str, Any] | None = None,
    merkle_ledger: dict[str, Any] | None = None,
    causal_blame: dict[str, Any] | None = None,
) -> SmartScriptDagReceipt:
    total_latency_ms = (time.perf_counter() - t0) * 1000.0
    total_tokens = sum(r.tokens_used for r in node_receipts)
    total_cost = sum(r.estimated_cost_usd for r in node_receipts)
    hosted_jev_calls = sum(1 for r in node_receipts if r.execution_tier == "tier2_jev_s1")
    tier3_escalations = sum(
        1 for r in node_receipts if r.execution_tier == "tier3_escalate_s2" or r.status == "escalated"
    )
    plan_hash = str(getattr(plan, "plan_hash", None) or canonical_hash(plan.to_dict()))
    if g8_verdict is None:
        g8_verdict = _fold_depot_verdict(status, plan_hash)
    receipt = SmartScriptDagReceipt(
        plan_id=plan.plan_id,
        plan_hash=plan_hash,
        status=status,
        started_at_utc=started_at_utc,
        finished_at_utc=_utc_now_iso(),
        total_latency_ms=total_latency_ms,
        adaptive_concurrency=adaptive_concurrency,
        wave_count=wave_count,
        node_receipts=node_receipts,
        breaker_results=breaker_results,
        g8_verdict=g8_verdict,
        total_tokens_used=total_tokens,
        total_estimated_cost_usd=total_cost,
        pricing_basis=HOSTED_JEV_PRICING_BASIS,
        hosted_jev_calls=hosted_jev_calls,
        tier3_escalations=tier3_escalations,
        error=error,
        backend=_NATIVE_BLOOD_BACKEND if native_blood else _ACTIVE_BACKEND,
        native_blood=bool(native_blood),
        native_fallback_reason=native_fallback_reason,
        frontier_verification=frontier_verification,
        merkle_ledger=merkle_ledger,
        causal_blame=causal_blame,
    )
    if executor.receipt_path is not None:
        receipt.write_jsonl(executor.receipt_path)
    if not executor.dry_run:
        try:
            _comp_exec = {
                "executed_count": len(node_receipts),
                "zero_dollar_hits": sum(1 for r in node_receipts if r.estimated_cost_usd == 0.0 and r.status == "ok"),
                "total_wall_ms": total_latency_ms,
                "total_tokens": total_tokens,
            }
            measure_compounding_delta(
                {"total_count": len(node_receipts), "zero_dollar_hits": 0},
                _comp_exec,
            )
        except Exception as exc:  # noqa: BLE001 — fail-open compounding telemetry
            logger.debug("Compounding delta measurement skipped: %s", exc)
        _emit_smartscript_live_receipt(
            script_id=plan.plan_id,
            status=status,
            cost_usd=total_cost,
            tokens_used=total_tokens,
            native_blood=bool(native_blood),
            elapsed_ms=total_latency_ms,
            timestamp_utc=receipt.finished_at_utc,
            repo_root=executor.repo_root,
        )
    if not executor.dry_run and status == "ok":
        target_dir = resolve_private_cerebellum_dir(executor)
        if target_dir is not None:
            if executor.receipt_path is None:
                try:
                    target_dir.mkdir(parents=True, exist_ok=True)
                    with (target_dir / "exec_receipts.jsonl").open("a", encoding="utf-8") as fh:
                        fh.write(receipt.to_jsonl_line() + "\n")
                except Exception:  # noqa: BLE001, S110
                    pass
            if executor.record_trajectories:
                _record_dag_cerebellum_trajectory(
                    plan=plan,
                    plan_hash=plan_hash,
                    wave_count=wave_count,
                    status=status,
                    node_receipts=node_receipts,
                    total_latency_ms=total_latency_ms,
                    total_tokens=total_tokens,
                    timestamp_utc=receipt.finished_at_utc,
                    state_dir=target_dir,
                    repo_root=executor.repo_root,
                )
    return receipt
