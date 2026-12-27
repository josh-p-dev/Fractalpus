"""Unified Octopus Mesh router facade.

Connects all 22 wired Fractalpus organs behind a single cohesive, JSON-safe,
receipt-emitting interface with zero import-time side effects.

Pure Python 3.10+ stdlib + local ``fractalpus`` imports.
"""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
from enum import Enum
import json
from pathlib import Path
import time
from typing import Any
import uuid

from fractalpus.octopus_mesh.eval_release_pipeline import (
    run_arena_eval,
    run_live_probes_pipeline,
    run_polyglot_onboard,
    run_release_intelligence,
    run_transfer_gate,
)
from fractalpus.octopus_mesh.ledger import (
    emit_organ_receipt,
    summarize_mesh_ledger,
    work_allowed,
)
from fractalpus.octopus_mesh.neural_routing import (
    decide_quorum,
    has_routing_input,
    route_task_neural,
)
from fractalpus.octopus_mesh.wire_mesh import (
    dispatch_wire_frame,
)
from fractalpus.outcome_labels import OutcomeLabel

WIRED_ORGANS: tuple[str, ...] = (
    "octopus_mesh.router",
    "jev_features",
    "jev_triage_reflex",
    "modality_router",
    "topology_router",
    "topology_ledger",
    "outcome_labels",
    "quorum_policy",
    "wire_protocol",
    "wire_fleet_bridge",
    "bridges.gh_actions_bridge",
    "arena",
    "arena_v2",
    "frontier_arena_v2",
    "research_swarm",
    "polyglot_onboard",
    "downstream_transfer_gate",
    "release_train",
    "train_autopilot",
    "train_state",
    "live_probes",
    "self_host_dogfood",
)

__all__ = [
    "OctopusMeshRouter",
    "WIRED_ORGANS",
    "route_task",
    "wire_dispatch",
    "quorum_decide",
    "arena_eval",
    "transfer_gate",
    "polyglot_onboard",
    "release_intelligence",
    "live_probes",
    "mesh_status",
]


def _resolve_root(repo_root: str | Path | None) -> Path | None:
    if repo_root is None:
        return None
    return Path(repo_root).expanduser().resolve()


def _to_json_safe(value: Any) -> Any:
    """Recursively convert arbitrary values into JSON-serializable primitives."""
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
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_to_json_safe(item) for item in value]
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return repr(value)


def _new_execution_id(prefix: str = "omr") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _emit_mesh_decision_effect(
    organ_id: str,
    *,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    phase: str = "bus_pre_dispatch",
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    latency_ms: float = 0.0,
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    ops_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit fail-open DecisionContractV1/DecisionEffectV1 telemetry."""
    if consumer_id == organ_id:
        return None
    try:
        from fractalpus.octopus_ledger import emitter as _ledger_emitter
    except Exception:
        return None
    try:
        raw_prov = provenance.strip() if isinstance(provenance, str) else ""
        canonical_prov = (
            raw_prov
            if raw_prov in ("live_execution", "dry_run", "synthetic_test")
            else "synthetic_test"
        )
        eff_flag = bool(effective and not crashed)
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
                effective=eff_flag,
                crashed=bool(crashed),
                provenance=canonical_prov,
                latency_ms=latency_ms,
                tokens_saved_est=tokens_saved_est,
                cost_usd_saved=cost_usd_saved,
                ops_dir=ops_dir,
                repo_root=repo_root,
                execution_id=execution_id,
                detail=detail,
            )
        record_fn = getattr(_ledger_emitter, "record_organ_activation", None)
        if not callable(record_fn):
            return None
        eff_ops = (
            Path(ops_dir)
            if ops_dir is not None
            else (Path(repo_root) / ".ops" if repo_root is not None else None)
        )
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
            "claimed_state": "EFFECTIVE" if eff_flag else "INVOKED",
            "provenance": canonical_prov,
            "crash_count": 1 if crashed else 0,
            "behavioral_delta": {
                "changed": eff_flag,
                "before": str(before),
                "after": str(after),
                "receipt_id": str(receipt_id),
            },
        }
        return record_fn(
            organ_id,
            phase=phase,
            invoked=True,
            effective=eff_flag,
            latency_ms=latency_ms,
            tokens_saved_est=tokens_saved_est,
            cost_usd_saved=cost_usd_saved,
            detail=detail,
            ops_dir=eff_ops,
            execution_id=execution_id,
            provenance=canonical_prov,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except Exception:
        return None


def _build_wire_propagation_spec(
    task_spec: Mapping[str, Any],
    neural_res: Mapping[str, Any],
) -> dict[str, Any]:
    """Build a ``!FWP3`` wire dispatch spec from a routed task result."""
    raw_prop = task_spec.get("propagate_wire")
    task_id = str(task_spec.get("task_id") or neural_res.get("execution_id") or "task")
    gearing = neural_res.get("gearing") if isinstance(neural_res.get("gearing"), Mapping) else {}
    topology = neural_res.get("topology") if isinstance(neural_res.get("topology"), Mapping) else {}
    decision = topology.get("decision") if isinstance(topology.get("decision"), Mapping) else {}

    default_delta: dict[str, Any] = {
        "execution_id": str(neural_res.get("execution_id") or ""),
        "ok": bool(neural_res.get("ok", False)),
        "outcome_label": str(neural_res.get("outcome_label") or ""),
        "gear": str(gearing.get("gear") or ""),
        "topology": str(decision.get("topology") or ""),
    }

    spec: dict[str, Any] = {
        "msg_type": str(task_spec.get("wire_msg_type") or "MESH_ROUTE"),
        "entity_id": str(task_spec.get("wire_entity_id") or f"task:{task_id}"),
        "state_delta": default_delta,
    }
    if isinstance(raw_prop, Mapping):
        for key, value in raw_prop.items():
            if key == "state_delta" and isinstance(value, Mapping):
                merged = dict(default_delta)
                merged.update(dict(value))
                spec["state_delta"] = merged
            else:
                spec[str(key)] = value
    return spec


def route_task(
    task_spec: dict[str, Any],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Route a task through the Octopus Mesh neural pipeline with optional ``!FWP3`` wire propagation."""
    if not isinstance(task_spec, Mapping):
        raise TypeError(f"task_spec must be a dict/mapping, got {type(task_spec).__name__}")

    t0 = time.perf_counter()
    resolved_root = _resolve_root(repo_root)
    task = dict(task_spec)
    eligible = has_routing_input(task) and work_allowed(resolved_root or Path.cwd(), task)
    result = dict(route_task_neural(task, repo_root=resolved_root))

    organs_invoked: list[str] = list(result.get("organs_invoked") or [])
    ledger_events: list[dict[str, Any]] = list(result.get("ledger_events") or [])
    ok = bool(result.get("ok", False))
    topology_receipt = next(
        (receipt.get("effective_event_id") for receipt in ledger_events
         if receipt.get("capability_id") == "topology_ledger"),
        None,
    )

    wire_propagation: dict[str, Any] | None = None
    if eligible and ok and task.get("propagate_wire"):
        wire_spec = _build_wire_propagation_spec(task, result)
        wire_propagation = dispatch_wire_frame(wire_spec, repo_root=resolved_root)
        ok = ok and bool(wire_propagation.get("ok", False))
        for organ in wire_propagation.get("organs_invoked") or []:
            if organ not in organs_invoked:
                organs_invoked.append(str(organ))
        ledger_events.extend(wire_propagation.get("ledger_events") or [])

    if "octopus_mesh.router" not in organs_invoked:
        organs_invoked.append("octopus_mesh.router")

    router_exec_id = _new_execution_id("omr")
    latency_ms = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 4)

    router_receipt: dict[str, Any] | None = None
    ledger_summary: dict[str, Any] | None = None
    if resolved_root is not None:
        outcome_label = str(result.get("outcome_label") or ("SOUND" if ok else "UNSOUND"))
        router_receipt = emit_organ_receipt(
            resolved_root,
            capability_id="octopus_mesh.router",
            execution_id=router_exec_id,
            effective=bool(
                eligible
                and ok
                and topology_receipt
                and result.get("outcome_label") == OutcomeLabel.SOUND.value
            ),
            evidence={"topology_event_id": topology_receipt},
            outcome_label=outcome_label,
            latency_ms=latency_ms,
            detail={
                "route_execution_id": result.get("execution_id"),
                "wire_propagated": wire_propagation is not None,
                "organs_invoked_count": len(organs_invoked),
            },
            kind="router",
        )
        _emit_mesh_decision_effect(
            "fractalpus.octopus_mesh.router",
            consumer_id="bus_pre_dispatch.mesh_router_consumer",
            activation_mechanism="bus_pre_dispatch:octopus_mesh.route_task.dispatched",
            before=f"task:{task.get('task_id') or result.get('execution_id') or router_exec_id}:unrouted",
            after=f"routed:{outcome_label}:wire={wire_propagation is not None}:organs={len(organs_invoked)}",
            receipt_id=str(
                router_receipt.get("effective_event_id")
                or router_receipt.get("invoked_event_id")
                or router_exec_id
            ),
            phase="bus_pre_dispatch",
            effective=bool(
                eligible
                and ok
                and topology_receipt
                and result.get("outcome_label") == OutcomeLabel.SOUND.value
            ),
            provenance="dry_run" if task.get("dry_run") else "live_execution",
            latency_ms=latency_ms,
            repo_root=resolved_root,
            execution_id=f"{router_exec_id}:decision_effect",
            detail={
                "route_execution_id": result.get("execution_id"),
                "wire_propagated": wire_propagation is not None,
                "organs_invoked_count": len(organs_invoked),
                "outcome_label": outcome_label,
            },
        )
        ledger_events.extend(router_receipt.get("events") or [])
        ledger_summary = summarize_mesh_ledger(resolved_root)

    result["ok"] = ok
    result["organs_invoked"] = organs_invoked
    result["ledger_events"] = ledger_events
    result["wire_propagation"] = wire_propagation
    result["router_receipt"] = router_receipt
    result["ledger_summary"] = ledger_summary
    return _to_json_safe(result)


def wire_dispatch(
    event_spec: dict[str, Any],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Dispatch a ``!FWP3`` wire frame through ``wire_protocol``, ``wire_fleet_bridge``, and optional GH bridge."""
    return _to_json_safe(dispatch_wire_frame(event_spec, repo_root=_resolve_root(repo_root)))


def quorum_decide(
    proposal: dict[str, Any],
    votes: list[dict[str, Any]],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Evaluate a blind diverse-model quorum ballot fail-closed with ledger receipts."""
    return _to_json_safe(decide_quorum(proposal, votes, repo_root=_resolve_root(repo_root)))


def arena_eval(
    eval_spec: dict[str, Any],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run the integrated arena / arena_v2 / frontier_arena_v2 / research_swarm eval pipeline."""
    return _to_json_safe(run_arena_eval(eval_spec, repo_root=_resolve_root(repo_root)))


def transfer_gate(
    target_repo: str | Path,
    repo_root: str | Path | None = None,
    *,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run ``downstream_transfer_gate`` on ``target_repo`` with ledger receipts."""
    return _to_json_safe(
        run_transfer_gate(target_repo, repo_root=_resolve_root(repo_root), options=options)
    )


def polyglot_onboard(
    target_repo: str | Path,
    repo_root: str | Path | None = None,
    *,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run non-interactive ``polyglot_onboard`` (preview by default) with ledger receipts."""
    return _to_json_safe(
        run_polyglot_onboard(target_repo, repo_root=_resolve_root(repo_root), options=options)
    )


def release_intelligence(
    release_spec: dict[str, Any],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run the non-destructive release-train intelligence pipeline."""
    return _to_json_safe(
        run_release_intelligence(release_spec, repo_root=_resolve_root(repo_root))
    )


def live_probes(
    probe_spec: dict[str, Any] | list[str] | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run bounded ``live_probes`` and ``self_host_dogfood`` checks with ledger receipts."""
    return _to_json_safe(
        run_live_probes_pipeline(probe_spec, repo_root=_resolve_root(repo_root))
    )


def mesh_status(repo_root: str | Path | None = None) -> dict[str, Any]:
    """Summarize ``WIRED_ORGANS`` and ``.ops/capability_ledger.jsonl`` lifecycle counts."""
    resolved_root = _resolve_root(repo_root) or Path.cwd().resolve()
    ledger_summary = summarize_mesh_ledger(resolved_root)
    capabilities = ledger_summary.get("capabilities") or {}

    organs: dict[str, dict[str, Any]] = {}
    wired_invoked = 0
    wired_executed = 0
    wired_effective = 0
    for organ in WIRED_ORGANS:
        entry = capabilities.get(organ)
        inv = int(entry.get("invoked", 0)) if isinstance(entry, Mapping) else 0
        exe = int(entry.get("executed", 0)) if isinstance(entry, Mapping) else 0
        eff = int(entry.get("effective", 0)) if isinstance(entry, Mapping) else 0
        counts: dict[str, Any] = {
            "invoked": inv,
            "executed": exe,
            "effective": eff,
            "inactivity_classification": (
                "ACTIVE" if (inv > 0 or eff > 0) else "UNREALIZED_POTENTIAL"
            ),
            "compost_eligible": False,
        }
        organs[organ] = counts
        if inv > 0:
            wired_invoked += 1
        if exe > 0:
            wired_executed += 1
        if eff > 0:
            wired_effective += 1

    return _to_json_safe(
        {
            "ok": True,
            "repo_root": str(resolved_root),
            "wired_organs": list(WIRED_ORGANS),
            "wired_organ_count": len(WIRED_ORGANS),
            "wired_invoked_count": wired_invoked,
            "wired_executed_count": wired_executed,
            "wired_effective_count": wired_effective,
            "total_invoked": ledger_summary.get("total_invoked", 0),
            "total_executed": ledger_summary.get("total_executed", 0),
            "total_effective": ledger_summary.get("total_effective", 0),
            "organs": organs,
            "ledger_path": ledger_summary.get("ledger_path"),
            "stage_counts": ledger_summary.get("stage_counts"),
            "ledger_summary": ledger_summary,
        }
    )


class OctopusMeshRouter:
    """Cohesive object-oriented facade over the unified Octopus Mesh pipelines."""

    def __init__(self, repo_root: str | Path | None = None) -> None:
        self.repo_root: Path | None = _resolve_root(repo_root)

    def _effective_root(self, repo_root: str | Path | None) -> Path | None:
        if repo_root is not None:
            return _resolve_root(repo_root)
        return self.repo_root

    def route_task(
        self,
        task_spec: dict[str, Any],
        repo_root: str | Path | None = None,
    ) -> dict[str, Any]:
        return route_task(task_spec, repo_root=self._effective_root(repo_root))

    def wire_dispatch(
        self,
        event_spec: dict[str, Any],
        repo_root: str | Path | None = None,
    ) -> dict[str, Any]:
        return wire_dispatch(event_spec, repo_root=self._effective_root(repo_root))

    def quorum_decide(
        self,
        proposal: dict[str, Any],
        votes: list[dict[str, Any]],
        repo_root: str | Path | None = None,
    ) -> dict[str, Any]:
        return quorum_decide(proposal, votes, repo_root=self._effective_root(repo_root))

    def arena_eval(
        self,
        eval_spec: dict[str, Any],
        repo_root: str | Path | None = None,
    ) -> dict[str, Any]:
        return arena_eval(eval_spec, repo_root=self._effective_root(repo_root))

    def transfer_gate(
        self,
        target_repo: str | Path,
        repo_root: str | Path | None = None,
        *,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return transfer_gate(
            target_repo,
            repo_root=self._effective_root(repo_root),
            options=options,
        )

    def polyglot_onboard(
        self,
        target_repo: str | Path,
        repo_root: str | Path | None = None,
        *,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return polyglot_onboard(
            target_repo,
            repo_root=self._effective_root(repo_root),
            options=options,
        )

    def release_intelligence(
        self,
        release_spec: dict[str, Any],
        repo_root: str | Path | None = None,
    ) -> dict[str, Any]:
        return release_intelligence(release_spec, repo_root=self._effective_root(repo_root))

    def live_probes(
        self,
        probe_spec: dict[str, Any] | list[str] | None = None,
        repo_root: str | Path | None = None,
    ) -> dict[str, Any]:
        return live_probes(probe_spec, repo_root=self._effective_root(repo_root))

    def mesh_status(self, repo_root: str | Path | None = None) -> dict[str, Any]:
        return mesh_status(repo_root=self._effective_root(repo_root))
