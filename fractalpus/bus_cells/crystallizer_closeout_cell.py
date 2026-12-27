"""Bus cell wiring ``fractalpus.crystallizer`` into the default post-wave closeout loop.

Fail-open on optional runtime errors; records ``DecisionContractV1`` /
``DecisionEffectV1`` telemetry on every post-wave consolidation invocation.
"""
from __future__ import annotations

from collections.abc import Mapping
import os
import pathlib
from typing import Any

from ._shared import record_degraded_organ

try:
    from fractalpus.crystallizer import run_post_wave_consolidation
except Exception as _exc:
    record_degraded_organ(
        "crystallizer",
        _exc,
        context="crystallizer_closeout_cell.import",
        emit_stderr=False,
    )
    run_post_wave_consolidation = None  # type: ignore[assignment]


def _emit_cell_decision_effect(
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
    organ_id = "fractalpus.bus_cells.crystallizer_closeout_cell"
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
        return record_organ_activation(
            organ_id,
            phase=f"bus_cells:{action}",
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


def run_crystallizer_post_wave_closeout(
    repo_root: pathlib.Path | str | None = None,
    *,
    ops_dir: pathlib.Path | str | None = None,
    invocation_counts: Mapping[str, float] | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Run 4-Rung Crystallizer post-wave consolidation during bus closeout."""
    if not callable(run_post_wave_consolidation):
        return {
            "status": "unavailable",
            "reason": "crystallizer_unavailable",
        }
    try:
        report = run_post_wave_consolidation(
            repo_root=repo_root,
            ops_dir=ops_dir,
            invocation_counts=invocation_counts,
        )
    except Exception as exc:
        record_degraded_organ(
            "crystallizer",
            exc,
            context="crystallizer_closeout_cell.run_post_wave_consolidation",
            emit_stderr=False,
        )
        return {
            "status": "degraded",
            "reason": str(exc),
        }

    if emit_ledger:
        _emit_cell_decision_effect(
            action="run_crystallizer_post_wave_closeout",
            consumer_id="org_bus.post_wave_crystallizer_consumer",
            activation_mechanism="fractalpus/bus_cells/crystallizer_closeout_cell.py:run_crystallizer_post_wave_closeout",
            before="unconsolidated_wave",
            after=f"crystallizer_status={report.get('status', 'ok')}",
            receipt_id="crystallizer:post_wave_closeout",
            effective=True,
            ops_dir=ops_dir,
            detail={"status": report.get("status", "ok")},
        )
    return dict(report)


__all__ = ["run_crystallizer_post_wave_closeout"]
