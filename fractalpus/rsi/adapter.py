"""Thin fail-open integration adapters for Wave-2 org_bus wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Sequence

from ._io import atomic_write_json, utc_now_iso
from .consult import enrich_launch_brief
from .harvest import (
    _contains_non_finite_number,
    _is_strict_int,
    _reject_non_finite_json_constant,
    harvest_wave,
)
from .retire import audit_retirements

RETIRE_AUDIT_EVERY_N_WAVES = 3
_ADAPTER_STATE_REL = Path("rsi") / "adapter_state.json"


def _emit_rsi_decision_effect(
    *,
    surface: str,
    event: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed
        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    eff_ops: Path | str | None = ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    if not eff_ops:
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.adapter"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
        "surface": surface,
        "event": event,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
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
            phase=f"rsi:{event}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"surface": surface, "event": event, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def on_launch_brief(
    *,
    repo_root: Path | str,
    ops_dir: Path | str,
    slot: str,
    level: str,
    role: str,
    owned_globs: Sequence[str] | str,
    tags: Sequence[str] | str,
    brief_text: str,
    wave_id: str | None = None,
) -> str:
    """Enrich a launch brief with pre-flight RSI context. Always fail-open."""
    enriched = brief_text
    effective = False
    try:
        enriched = enrich_launch_brief(
            repo_root=repo_root,
            ops_dir=ops_dir,
            slot=slot,
            level=level,
            role=role,
            owned_globs=owned_globs,
            tags=tags,
            brief_text=brief_text,
            wave_id=wave_id,
        )
        effective = True
    except Exception:
        enriched = brief_text
        effective = False
    _emit_rsi_decision_effect(
        surface="session_start",
        event="rsi.adapter.launch_brief_emitted",
        consumer_id="org_bus.launch_brief_consumer",
        activation_mechanism="fractalpus.rsi.adapter:on_launch_brief",
        before=f"brief_chars={len(brief_text)}",
        after=f"enriched_chars={len(enriched)}",
        receipt_id=f"launch_brief:{slot}:{wave_id or 'default'}",
        effective=effective,
        crashed=not effective,
        ops_dir=ops_dir,
        detail={"slot": slot, "wave_id": wave_id or "default"},
    )
    return enriched


def _load_wave_count(state_path: Path) -> int:
    if not state_path.is_file():
        return 0
    try:
        data = json.loads(
            state_path.read_text(encoding="utf-8", errors="replace"),
            parse_constant=_reject_non_finite_json_constant,
        )
        if isinstance(data, dict):
            raw = data.get("wave_count")
            if _is_strict_int(raw) and raw >= 0:
                return int(raw)
    except (OSError, ValueError, TypeError):
        pass
    return 0


def on_retire_closeout(
    *,
    repo_root: Path | str,
    ops_dir: Path | str,
    wave_id: str | None = None,
    retire_every_n: int = RETIRE_AUDIT_EVERY_N_WAVES,
    emit_patches: bool = True,
) -> dict[str, Any]:
    """Run wave harvest and periodic retirement audit on closeout. Fail-open."""
    errors: list[str] = []
    harvest_result: dict[str, Any] | None = None
    retire_result: dict[str, Any] | None = None
    wave_count = 0

    try:
        ops_path = Path(ops_dir)
        state_path = ops_path / _ADAPTER_STATE_REL
        wave_count = _load_wave_count(state_path) + 1

        try:
            harvest_result = harvest_wave(ops_path, wave_id=wave_id, dry_run=False)
            if not isinstance(harvest_result, dict) or _contains_non_finite_number(harvest_result):
                errors.append("harvest: invalid_or_non_finite_result")
                harvest_result = None
        except Exception as exc:
            errors.append(f"harvest: {type(exc).__name__}: {exc}")

        try:
            atomic_write_json(
                state_path,
                {
                    "schema_version": "1.0",
                    "wave_count": wave_count,
                    "last_wave_id": wave_id,
                    "updated_utc": utc_now_iso(),
                },
            )
        except Exception as exc:
            errors.append(f"state: {type(exc).__name__}: {exc}")

        if not _is_strict_int(retire_every_n) or retire_every_n <= 0:
            errors.append(
                f"retire_every_n: invalid_positive_int ({retire_every_n!r})"
            )
            cadence = RETIRE_AUDIT_EVERY_N_WAVES
        else:
            cadence = int(retire_every_n)

        if wave_count % cadence == 0:
            try:
                retire_result = audit_retirements(
                    repo_root=repo_root,
                    ops_dir=ops_path,
                    emit_patches=emit_patches,
                    dry_run=False,
                )
                if not isinstance(retire_result, dict) or _contains_non_finite_number(retire_result):
                    errors.append("retire: invalid_or_non_finite_result")
                    retire_result = None
            except Exception as exc:
                errors.append(f"retire: {type(exc).__name__}: {exc}")
    except Exception as exc:
        errors.append(f"adapter: {type(exc).__name__}: {exc}")

    ok = len(errors) == 0
    _emit_rsi_decision_effect(
        surface="stop",
        event="rsi.adapter.retire_closeout_completed",
        consumer_id="org_bus.retire_closeout_consumer",
        activation_mechanism="fractalpus.rsi.adapter:on_retire_closeout",
        before=f"wave_id={wave_id or 'default'}",
        after=f"wave_count={wave_count}:ok={ok}",
        receipt_id=f"retire_closeout:{wave_id or 'default'}:{wave_count}",
        effective=ok,
        crashed=not ok,
        ops_dir=ops_dir,
        detail={"wave_id": wave_id or "default", "wave_count": wave_count, "error_count": len(errors)},
    )
    return {
        "ok": ok,
        "harvest": harvest_result,
        "retire": retire_result,
        "wave_count": wave_count,
        "errors": errors,
    }
