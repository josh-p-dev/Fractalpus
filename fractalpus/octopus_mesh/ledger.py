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
    provenance: dict[str, Any] = {
        "kind": str(kind),
        "outcome_label": resolved_outcome,
    }
    if latency_ms is not None:
        provenance["latency_ms"] = float(latency_ms)
    if detail is not None:
        provenance["detail"] = _make_json_safe(dict(detail))
    if effective and evidence is not None:
        provenance["evidence"] = _make_json_safe(dict(evidence))

    invoked_evt = record_capability_event(
        repo_root,
        stage="invoked",
        capability_id=cap_id,
        execution_id=exec_id,
        parent_event_id=None,
        provenance=provenance,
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
        provenance=provenance,
    )
    executed_event_id: str | None = executed_evt.get("event_id")

    events: list[dict[str, Any]] = [invoked_evt, executed_evt]
    effective_event_id: str | None = None

    if effective:
        effective_evt = record_capability_event(
            repo_root,
            stage="effective",
            capability_id=cap_id,
            execution_id=exec_id,
            parent_event_id=executed_event_id,
            provenance=provenance,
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


__all__ = ["emit_organ_receipt", "summarize_mesh_ledger", "work_allowed"]
