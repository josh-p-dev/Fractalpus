"""Mesh receipt ledger delegation and summary helpers.

Delegates canonical event emission to ``fractalpus.capability_discovery.record_capability_event``
so every organ receipt participates in the shared ``.ops/capability_ledger.jsonl`` ledger with
1-to-1 ``execution_id`` and ``parent_event_id`` chaining compatible with Octopus-1 and
``_read_ledger_summary_fast``.

Pure Python stdlib plus local ``fractalpus`` imports.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import uuid
from pathlib import Path
from typing import Any

from fractalpus.capability_discovery import (
    _read_ledger_summary_fast,
    record_capability_event,
)
from fractalpus.outcome_labels import OutcomeLabel, normalize_outcome_label


def _make_json_safe(value: Any) -> Any:
    """Convert arbitrary values into JSON-serializable primitives."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _make_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_make_json_safe(item) for item in value]
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return repr(value)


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
    phase: str = "bus_pre_dispatch",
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
                str(k): _make_json_safe(v)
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


def _build_verified_decision_metadata(
    *,
    organ_id: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    provenance: str,
    effective: bool,
    crashed: bool = False,
) -> dict[str, Any]:
    """Construct DecisionContractV1/DecisionEffectV1 and evaluate via the 4-gate checker."""
    from fractalpus.effective_work import evaluate_decision_effect_gates

    changed = bool(effective and not crashed)
    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": changed,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    probe_record: dict[str, Any] = {
        "organ_id": organ_id,
        "capability_id": organ_id,
        "event_type": "effective" if changed else "invoked",
        "state": "effective" if changed else "invoked",
        "provenance": provenance,
        "invoked": True,
        "enabled": False,
        "detail": {},
    }
    gate_res = evaluate_decision_effect_gates(
        probe_record,
        contract=decision_contract,
        effect=decision_effect,
    )
    meta: dict[str, Any] = {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
        "decision_effect_state": gate_res["effective_state"],
        "operational_credit": gate_res["operational_credit"],
    }
    if gate_res["gate_failures"]:
        meta["gate_failures"] = gate_res["gate_failures"]
    return meta


def emit_mesh_ledger_decision_effect(
    repo_root: str | Path,
    *,
    capability_id: str,
    execution_id: str,
    effective: bool,
    outcome_label: str,
    ops_dir: str | Path | None = None,
    provenance: Any = "live_execution",
    latency_ms: float = 0.0,
    kind: str = "organ",
) -> dict[str, Any] | None:
    """Emit the 2-event ``fractalpus.octopus_mesh.ledger`` record on demand."""
    cap_id = str(capability_id).strip()
    exec_id = str(execution_id).strip()
    resolved_outcome = str(outcome_label).strip()
    return _emit_mesh_decision_effect(
        "fractalpus.octopus_mesh.ledger",
        consumer_id="bus_pre_dispatch.mesh_ledger_consumer",
        activation_mechanism="bus_pre_dispatch:mesh_ledger_receipt_emitted",
        before=f"pending:{cap_id}",
        after=f"emitted:{cap_id}:{resolved_outcome}",
        receipt_id=exec_id,
        phase="bus_pre_dispatch",
        effective=bool(effective),
        crashed=False,
        provenance=provenance,
        latency_ms=float(latency_ms),
        ops_dir=ops_dir,
        repo_root=repo_root,
        execution_id=f"{exec_id}:mesh_ledger",
        detail={
            "target_capability_id": cap_id,
            "outcome_label": resolved_outcome,
            "kind": str(kind),
            "receipt_effective": bool(effective),
        },
    )


def work_allowed(root: Path, spec: Mapping[str, Any] | None = None) -> bool:
    """Snapshot eligibility before the first receipt can create a missing root."""
    return root.is_dir() and not (spec or {}).get("dry_run")


def emit_organ_receipt(
    repo_root: str | Path,
    *,
    capability_id: str,
    execution_id: str | None = None,
    effective: bool = False,
    evidence: Mapping[str, Any] | None = None,
    outcome_label: str | None = None,
    detail: dict[str, Any] | None = None,
    latency_ms: float | None = None,
    kind: str = "organ",
    provenance: str | None = None,
) -> dict[str, Any]:
    """Emit canonical ``invoked -> executed -> (effective)`` receipt events for a mesh organ.

    Callers must verify completion and supply the corresponding evidence in
    ``evidence``. Descriptive ``detail``, a success label or a latency alone earns no credit.

    Note that ``record_capability_event`` deduplicates ``stage == "invoked"`` by
    ``execution_id`` alone (not ``(execution_id, capability_id)``). When ``execution_id``
    is omitted, a fresh unique ID (``exec_<hex16>``) is generated per receipt.
    """
    cap_id = str(capability_id).strip()
    if not cap_id:
        raise ValueError("capability_id must be a non-empty string")

    if execution_id is None:
        exec_id = f"exec_{uuid.uuid4().hex[:16]}"
    else:
        exec_id = str(execution_id).strip()
        if not exec_id:
            raise ValueError("execution_id must be a non-empty string when provided")

    effective = (
        effective is True
        and isinstance(evidence, Mapping)
        and bool(evidence)
        and work_allowed(Path(repo_root).expanduser(), detail)
        and not (detail or {}).get("skipped")
        and not evidence.get("skipped")
        and not evidence.get("dry_run")
    )
    if outcome_label is None:
        resolved_outcome = (
            OutcomeLabel.SOUND.value if effective else OutcomeLabel.UNOBSERVED.value
        )
    else:
        resolved_outcome = normalize_outcome_label(outcome_label).value

    effective = effective and resolved_outcome == OutcomeLabel.SOUND.value
    if provenance is not None:
        canonical_prov = _canonicalize_provenance(provenance)
    elif (detail or {}).get("synthetic_test") or (detail or {}).get("fixture"):
        canonical_prov = "synthetic_test"
    elif (detail or {}).get("dry_run") or (
        isinstance(evidence, Mapping) and evidence.get("dry_run")
    ):
        canonical_prov = "dry_run"
    else:
        canonical_prov = "live_execution"

    prov_meta: dict[str, Any] = {
        "kind": str(kind),
        "outcome_label": resolved_outcome,
    }
    if latency_ms is not None:
        prov_meta["latency_ms"] = float(latency_ms)
    if detail is not None:
        prov_meta["detail"] = _make_json_safe(dict(detail))
    if effective and evidence is not None:
        prov_meta["evidence"] = _make_json_safe(dict(evidence))

    invoked_evt = record_capability_event(
        repo_root,
        stage="invoked",
        capability_id=cap_id,
        execution_id=exec_id,
        parent_event_id=None,
        provenance=canonical_prov,
        detail=prov_meta,
    )
    invoked_event_id: str | None = invoked_evt.get("event_id")
    # Replaying an execution ID cannot turn an old invocation into new work.
    if invoked_evt.get("duplicate"):
        effective = False

    executed_evt = record_capability_event(
        repo_root,
        stage="executed",
        capability_id=cap_id,
        execution_id=exec_id,
        parent_event_id=invoked_event_id,
        provenance=canonical_prov,
        detail=prov_meta,
    )
    executed_event_id: str | None = executed_evt.get("event_id")

    events: list[dict[str, Any]] = [invoked_evt, executed_evt]
    effective_event_id: str | None = None

    if effective:
        effective_detail = dict(prov_meta)
        try:
            decision_meta = _build_verified_decision_metadata(
                organ_id=cap_id,
                consumer_id="bus_pre_dispatch.mesh_ledger_consumer",
                activation_mechanism="bus_pre_dispatch:mesh_ledger_receipt_emitted",
                before=f"pending:{cap_id}",
                after=f"emitted:{cap_id}:{resolved_outcome}",
                receipt_id=exec_id,
                provenance=canonical_prov,
                effective=True,
                crashed=False,
            )
            effective_detail.update(decision_meta)
        except Exception:
            pass
        effective_evt = record_capability_event(
            repo_root,
            stage="effective",
            capability_id=cap_id,
            execution_id=exec_id,
            parent_event_id=executed_event_id,
            provenance=canonical_prov,
            detail=effective_detail,
        )
        effective_event_id = effective_evt.get("event_id")
        events.append(effective_evt)

    return _make_json_safe(
        {
            "execution_id": exec_id,
            "capability_id": cap_id,
            "outcome_label": resolved_outcome,
            "effective": bool(effective),
            "events": events,
            "invoked_event_id": invoked_event_id,
            "executed_event_id": executed_event_id,
            "effective_event_id": effective_event_id,
        }
    )


def summarize_mesh_ledger(repo_root: str | Path) -> dict[str, Any]:
    """Summarize ``<repo_root>/.ops/capability_ledger.jsonl`` per ``capability_id``.

    Returns per-capability counts of ``invoked``, ``executed``, and ``effective``,
    aggregate totals (``total_invoked``, ``total_executed``, ``total_effective``),
    the resolved ``ledger_path``, and ``stage_counts`` from
    ``capability_discovery._read_ledger_summary_fast``.
    """
    root = Path(repo_root).expanduser().resolve()
    ledger_path = root / ".ops" / "capability_ledger.jsonl"

    capabilities: dict[str, dict[str, int]] = {}
    total_invoked = 0
    total_executed = 0
    total_effective = 0

    if ledger_path.is_file():
        try:
            with ledger_path.open("r", encoding="utf-8", errors="ignore") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    cap_id = rec.get("capability_id")
                    if not isinstance(cap_id, str) or not cap_id:
                        continue
                    stage = rec.get("stage") or rec.get("state") or rec.get("status")
                    if stage not in ("invoked", "executed", "effective"):
                        continue
                    entry = capabilities.setdefault(
                        cap_id,
                        {"invoked": 0, "executed": 0, "effective": 0},
                    )
                    entry[stage] += 1
                    if stage == "invoked":
                        total_invoked += 1
                    elif stage == "executed":
                        total_executed += 1
                    elif stage == "effective":
                        total_effective += 1
        except OSError:
            pass

    return {
        "ledger_path": str(ledger_path),
        "capabilities": capabilities,
        "total_invoked": total_invoked,
        "total_executed": total_executed,
        "total_effective": total_effective,
        "stage_counts": _read_ledger_summary_fast(ledger_path),
    }


__all__ = [
    "emit_mesh_ledger_decision_effect",
    "emit_organ_receipt",
    "summarize_mesh_ledger",
    "work_allowed",
]
