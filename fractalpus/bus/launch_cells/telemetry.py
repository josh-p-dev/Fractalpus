"""Decision-effect, capability ledger, L0 startup receipt, and card-hint telemetry helpers."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import uuid
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf
from fractalpus.slash_command_format import parse_leading_slash_command


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus.launch"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        res = record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None
    try:
        from fractalpus.routing.decision_ledger import record_decision_contract

        record_decision_contract(
            decision_id=str(receipt_id or "").strip() or f"launch:{action}:{uuid.uuid4().hex[:8]}",
            race_key=str((detail or {}).get("race_key") or f"bus:{action}"),
            arm_id=str((detail or {}).get("arm_id") or (detail or {}).get("role") or consumer_id),
            producer_id=organ_id,
            identified_consumer=consumer_id,
            activation_mechanism=activation_mechanism,
            default_on=True,
            conversation_id=str((detail or {}).get("conversation_id") or ""),
            metadata={"action": action, "before": str(before), "after": str(after), **(detail or {})},
            ops_dir=eff_ops,
        )
    except (ImportError, OSError, TypeError, ValueError):
        return res
    return res


def _extract_bridge_route_summary(bridge_result: Any) -> dict[str, Any]:
    """Extract non-empty pre-dispatch routing, FSM, and pheromone facts from BridgeLaunchResult."""
    if bridge_result is None:
        return {}
    out: dict[str, Any] = {}
    decision = getattr(bridge_result, "decision", None)
    if decision is not None:
        topo = str(getattr(decision, "topology", "") or "").strip()
        arm_id = str(getattr(decision, "arm_id", "") or "").strip()
        dag_shape = str(getattr(decision, "dag_shape", "") or "").strip()
        if topo:
            out["topology"] = topo
        if arm_id:
            out["arm_id"] = arm_id
        if dag_shape:
            out["dag_shape"] = dag_shape
        conf = getattr(decision, "confidence", None)
        if isinstance(conf, (int, float)) and not isinstance(conf, bool):
            out["confidence"] = round(float(conf), 4)
    claim_key = str(getattr(bridge_result, "claim_key", "") or "").strip()
    if claim_key:
        out["claim_key"] = claim_key
    if bool(getattr(bridge_result, "fsm_bypassed", False)):
        out["fsm_bypassed"] = True
    signal = getattr(bridge_result, "pheromone_signal", None)
    if signal is not None:
        net_score = getattr(signal, "net_score", None)
        if isinstance(net_score, (int, float)) and not isinstance(net_score, bool):
            out["pheromone_net_score"] = round(float(net_score), 4)
        if bool(getattr(signal, "is_claimed", False)):
            out["pheromone_claimed"] = True
    fallback_reason = str(getattr(bridge_result, "fallback_reason", "") or "").strip()
    if fallback_reason:
        out["fallback_reason"] = fallback_reason
    return out


def _emit_l0_startup_receipt(
    ob: Any,
    *,
    out_dir: pathlib.Path,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    slot: str,
    model: str,
    requested_model: str,
    parent_conversation_id: str,
    retired_old_cid: str,
    predecessor_retirement: dict[str, Any] | None = None,
    dispatched_prompt: str,
    pre_dispatch_binding: dict[str, Any] | None,
    launch_mode: str,
) -> tuple[pathlib.Path, dict[str, Any]]:
    """Persist a durable ``L0StartupReceipt`` record for L0 launch or shift rotation."""
    binding = pre_dispatch_binding or {}
    first_line = dispatched_prompt.splitlines()[0] if dispatched_prompt else ""
    leading_cmd, _ = parse_leading_slash_command(first_line)
    goal_at_zero = bool(first_line) and not first_line[0].isspace() and leading_cmd == "goal"
    ret_info = predecessor_retirement or {}
    verified_retired_cid = retired_old_cid if ret_info.get("ok") is True else ""
    receipt: dict[str, Any] = {
        "schema_version": "l0_startup_receipt/v1",
        "receipt_type": "L0StartupReceipt",
        "receipt_id": f"l0start_{uuid.uuid4().hex[:12]}",
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "conversation_id": conversation_id,
        "slot": slot,
        "model": model,
        "requested_model": requested_model,
        "parent_conversation_id": parent_conversation_id or "",
        "retired_old_cid": verified_retired_cid,
        "predecessor_retirement": (
            {
                "conversation_id": str(ret_info.get("conversation_id") or retired_old_cid),
                "ok": bool(ret_info.get("ok", False)),
                "status": "retired" if ret_info.get("ok") is True else "failed",
                **({"error": str(ret_info["error"])} if ret_info.get("error") else {}),
            }
            if (retired_old_cid or ret_info)
            else {"conversation_id": "", "ok": True, "status": "none"}
        ),
        "goal_mode": goal_at_zero,
        "goal_at_char_zero": goal_at_zero,
        "l0_goal_line_1": first_line if goal_at_zero else "",
        "prompt_sha256": hashlib.sha256(dispatched_prompt.encode("utf-8")).hexdigest(),
        "overlay_id": str(binding.get("overlay_id") or ""),
        "capsule_injected": bool(binding.get("capsule_injected", False)),
        "memory_cone_digest": str(binding.get("memory_cone_digest") or ""),
        "bridge_claim_key": str(binding.get("bridge_claim_key") or ""),
        "output_dir": str(out_dir),
        "launch_mode": launch_mode,
    }
    receipt_path = out_dir / "L0StartupReceipt.json"
    ob._atomic_write_json(receipt_path, receipt)
    if ops_dir is not None and ops_dir.is_dir():
        try:
            ledger_file = ops_dir / "l0_startup_receipts.jsonl"
            with ledger_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(receipt, sort_keys=True) + "\n")
        except OSError:
            pass
    return receipt_path, receipt


def _record_launch_capability_events(
    repo_root: str | pathlib.Path | None,
    *,
    capability_id: str,
    execution_id: str,
    provenance: dict[str, Any] | None = None,
    ops_dir: str | pathlib.Path | None = None,
    effective: bool = False,
    wave_id: str | None = None,
    measured_benefit: dict[str, Any] | None = None,
) -> bool:
    """Record invoked (and conditionally effective) capability ledger events (fail-open)."""
    if not repo_root:
        return False
    root_path = pathlib.Path(repo_root)
    if not root_path.exists():
        return False
    ops_path = pathlib.Path(ops_dir) if ops_dir is not None else (root_path / ".ops")
    has_ops = (root_path / ".ops").is_dir() or ops_path.is_dir()
    if not has_ops:
        return False
    try:
        from fractalpus.capability_discovery import record_capability_event

        resolved_wave_id = _lf()._resolve_launch_wave_id(root_path, ops_path, wave_id)
        inv_prov = dict(provenance or {})
        inv_prov.setdefault("wave_id", resolved_wave_id)
        inv_prov.setdefault("source", "live_execution")
        inv_rec = record_capability_event(
            root_path,
            stage="invoked",
            capability_id=capability_id,
            execution_id=execution_id,
            provenance=inv_prov,
        )
        if effective:
            parent_id = inv_rec.get("event_id") if isinstance(inv_rec, dict) else None
            eff_prov = dict(inv_prov)
            if isinstance(measured_benefit, dict) and measured_benefit:
                eff_prov["measured_benefit"] = dict(measured_benefit)
            record_capability_event(
                root_path,
                stage="effective",
                capability_id=capability_id,
                execution_id=execution_id,
                parent_event_id=parent_id,
                provenance=eff_prov,
            )
        return True
    except Exception:
        return False


def _register_launch_card_hint(
    *,
    conversation_id: str,
    card_path: str | pathlib.Path,
    level: str = "",
    role: str = "",
    shifts_dir: str = "",
    output_dir: str = "",
    workspace_root: str = "",
    no_central_index: bool = False,
) -> bool:
    """Register a card-location hint for custom --output-dir / --no-central-index launches (fail-open)."""
    try:
        from fractalpus.infra.card_hints import register_card_hint
    except ImportError:
        return False
    try:
        register_card_hint(
            conversation_id=conversation_id,
            card_path=str(card_path),
            level=level,
            role=role,
            shifts_dir=shifts_dir,
            output_dir=output_dir,
            workspace_root=workspace_root,
            no_central_index=no_central_index,
        )
        return True
    except Exception:
        return False


def record_worktree_forge_receipt(
    *,
    ops_dir: pathlib.Path | str,
    dry_run: bool = False,
    succeeded: bool = False,
    execution_id: str | None = None,
    source: str = "bus_launch",
    portal_tags: list[str] | None = None,
    tokens_saved_est: int = 120,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a canonical ``worktree-forge`` receipt to ``exec_receipts.jsonl``.

    Only emits ``success=True`` and positive ``tokens_saved_est`` when
    ``succeeded`` is True and ``dry_run`` is False.
    """
    is_live_success = bool(succeeded) and not bool(dry_run)
    exec_mode = "dry_run" if dry_run else "live"
    provenance = "dry_run" if dry_run else "live_execution"
    eid = str(execution_id or "").strip() or f"wf-{uuid.uuid4().hex[:12]}"
    ts_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    receipt: dict[str, Any] = {
        "ts_utc": ts_utc,
        "skill_id": "worktree-forge",
        "execution_id": eid,
        "gear": "S0",
        "success": is_live_success,
        "execution_mode": exec_mode,
        "provenance": provenance,
        "baseline_latency_ms": 4500.0 if is_live_success else 0.0,
        "tokens_saved_est": int(tokens_saved_est) if is_live_success else 0,
        "portal_tags": list(portal_tags) if portal_tags is not None else ["worktree-forge", "seed-epic-tree", "bus-launch"],
        "source": source,
        "dry_run": bool(dry_run),
    }
    if extra:
        for k, v in extra.items():
            if k not in receipt:
                receipt[k] = v
    receipt_path = pathlib.Path(ops_dir) / "smartscripts" / "exec_receipts.jsonl"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    with receipt_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n")
    return receipt

