"""Decision-effect telemetry, wave/gear resolution, and defect-probability extraction."""
from __future__ import annotations

import json
import logging
import math
import os
import pathlib
from collections.abc import Mapping, Sequence
from typing import Any

from fractalpus.bus.retire_cells.common import _read_json_dict_safe

_logger = logging.getLogger(__name__)

def _emit_bus_decision_effect(
    *,
    organ_id: str,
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
    except (ImportError, OSError, ValueError, TypeError) as exc:
        _logger.debug("retire decision effect emitter unavailable: %s", exc)
        return None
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
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        _logger.debug("retire decision effect emission failed: %s", exc)
        return None
    try:
        from fractalpus.routing.decision_ledger import record_decision_effect

        eff_rec = record_decision_effect(
            decision_id=str(receipt_id or "").strip() or f"retire:{action}",
            ci_passed=(detail or {}).get("ci_passed") if isinstance((detail or {}).get("ci_passed"), bool) else None,
            latency_ms=(detail or {}).get("latency_ms"),
            token_cost_usd=(detail or {}).get("token_cost_usd"),
            rework_reopen=bool((detail or {}).get("rework_reopen", False)),
            effective=bool(effective),
            claimed_state="EFFECTIVE" if effective else "INVOKED",
            provenance="live_execution",
            conversation_id=str((detail or {}).get("conversation_id") or ""),
            metadata={"organ_id": organ_id, "action": action, "before": str(before), "after": str(after), **(detail or {})},
            ops_dir=eff_ops,
        )
        if eff_rec is not None:
            from fractalpus.routing.bandit_cells.thompson_bai import (
                record_decision_effect_to_bai,
            )

            record_decision_effect_to_bai(eff_rec, ops_dir=eff_ops)
    except (ImportError, OSError, TypeError, ValueError):
        return res
    return res


def _resolve_retire_wave_id(
    wave_id: str | None,
    ctx: dict[str, Any],
    card: dict[str, Any],
    repo_root: pathlib.Path,
) -> str:
    """Resolve wave_id from explicit arg, ctx, card, env, active MISSION.json, or release fallback."""
    for candidate in (
        wave_id,
        ctx.get("wave_id"),
        card.get("wave_id"),
        os.environ.get("FRACTALPUS_WAVE_ID"),
    ):
        text = str(candidate or "").strip()
        if text:
            return text
    mission = _read_json_dict_safe(repo_root / ".ops" / "MISSION.json")
    if (
        str(mission.get("status") or "").strip().lower() == "active"
        and mission.get("superseded_by") is None
    ):
        active_wave = mission.get("active_wave")
        if isinstance(active_wave, dict):
            for key in ("wave", "wave_id", "id"):
                val = str(active_wave.get(key) or "").strip()
                if val:
                    return val
        for key in ("wave_id", "active_wave_id"):
            val = str(mission.get(key) or "").strip()
            if val:
                return val
        rev = mission.get("revision")
        if isinstance(rev, int) and not isinstance(rev, bool) and rev > 0:
            return f"rev{rev}"
    try:
        import fractalpus

        ver = str(getattr(fractalpus, "__version__", "") or "").strip()
        if ver:
            return f"release-v{ver.lstrip('v')}"
    except (ImportError, AttributeError, ValueError, TypeError) as exc:
        _logger.debug("Could not resolve fractalpus.__version__ for wave_id fallback: %s", exc)
    return "release-untagged"


def _resolve_active_gear(
    cid: str,
    card: dict[str, Any],
    ctx: dict[str, Any],
    target_ops: pathlib.Path,
) -> str:
    """Resolve actual launched gear from card, routing_ledger.jsonl, or ctx (never default to 'cruise')."""
    for key in ("active_gear", "gear"):
        val = str(card.get(key) or "").strip().lower()
        if val and val != "unknown":
            return val

    receipt_id = str(card.get("routing_receipt_id") or ctx.get("routing_receipt_id") or "").strip()
    ledger_path = target_ops / "routing_ledger.jsonl"
    if ledger_path.is_file() and (receipt_id or cid):
        try:
            _tail_bytes = 262144
            with ledger_path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if size > _tail_bytes:
                    fh.seek(size - _tail_bytes)
                    fh.readline()  # discard partial leading line
                else:
                    fh.seek(0)
                lines = fh.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for raw_line in reversed(lines):
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            row_rid = str(row.get("receipt_id") or "").strip()
            row_cid = str(row.get("conversation_id") or "").strip()
            if receipt_id:
                matched = row_rid == receipt_id
            else:
                matched = bool(cid and row_cid == cid)
            if not matched:
                continue
            row_gear = str(row.get("active_gear") or row.get("selected_gear") or row.get("gear") or "").strip().lower()
            if not row_gear or row_gear == "unknown":
                jev = row.get("jev_signals")
                if isinstance(jev, dict):
                    tb = jev.get("thompson_bandit")
                    if isinstance(tb, dict):
                        row_gear = str(tb.get("selected_gear") or "").strip().lower()
            if row_gear and row_gear != "unknown":
                return row_gear
            if receipt_id:
                # Exact receipt matched with missing/unknown gear: do not fall back to an earlier dispatch.
                break

    for key in ("active_gear", "gear"):
        val = str(ctx.get(key) or "").strip().lower()
        if val and val != "unknown":
            return val

    return "unknown"


_DECISION_EFFECT_KEYS: tuple[str, ...] = (
    "decision_contract",
    "decision_effect",
    "decision_contracts",
    "decision_effects",
    "operational_credit",
    "downstream_consumed",
    "claimed_state",
    "decision_state",
    "operational_state",
    "decision_effect_state",
)


def _has_nested_unconsumed_veto(src: Mapping[str, Any]) -> bool:
    if src.get("downstream_consumed") is False:
        return True
    for nested_key in ("decision_contract", "decision_effect", "detail"):
        nested = src.get(nested_key)
        if isinstance(nested, Mapping) and nested.get("downstream_consumed") is False:
            return True
    for list_key in ("decision_contracts", "decision_effects"):
        items = src.get(list_key)
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, Mapping) and entry.get("downstream_consumed") is False:
                    return True
    return False


def _evaluate_retire_decision_effect(
    compatible_sources: Sequence[dict[str, Any]],
    *,
    merged_out: bool,
    rolled_back: bool,
) -> dict[str, Any]:
    """Enforce DecisionEffectV1 operational_credit discipline without overwriting vetoes."""
    has_fields = any(
        k in src and src[k] is not None
        for src in compatible_sources
        for k in _DECISION_EFFECT_KEYS
    )
    if not has_fields:
        return {
            "decision_effect_enforced": False,
            "operational_credit": 0.0,
            "decision_effect_state": "UNVERIFIED_MERGE_ONLY" if merged_out else "UNVERIFIED",
            "decision_effect_gate_failures": [],
        }
    if rolled_back:
        return {
            "decision_effect_enforced": True,
            "operational_credit": 0.0,
            "decision_effect_state": "ROLLED_BACK",
            "decision_effect_gate_failures": ["rolled_back"],
        }

    try:
        from fractalpus.effective_work import evaluate_decision_effect_gates
    except Exception:
        return {
            "decision_effect_enforced": True,
            "operational_credit": 0.0,
            "decision_effect_state": "INVOKED" if merged_out else "AVAILABLE",
            "decision_effect_gate_failures": ["decision_effect_evaluator_unavailable"],
        }

    explicit_unconsumed = any(_has_nested_unconsumed_veto(src) for src in compatible_sources)
    failures: list[str] = []
    pairs: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] = []

    # Collect producer / default_on vetoes across ALL compatible sources so no overwrite can hide them.
    all_producers: set[str] = set()
    has_default_on_false = False
    for src in compatible_sources:
        containers: list[Mapping[str, Any]] = [src]
        for nk in ("decision_contract", "decision_effect", "detail"):
            if isinstance(src.get(nk), Mapping):
                containers.append(src[nk])
        for lk in ("decision_contracts", "decision_effects"):
            if src.get(lk) is not None and not isinstance(src.get(lk), list):
                failures.append(f"invalid_{lk}:must_be_list")
            elif isinstance(src.get(lk), list):
                for entry in src[lk]:
                    if not isinstance(entry, Mapping):
                        failures.append(f"invalid_{lk}:entry_must_be_object")
                    else:
                        containers.append(entry)
        for m in containers:
            if m.get("default_on") is False:
                has_default_on_false = True
            for pk in ("producer_id", "producer", "organ_id", "capability_id"):
                pv = m.get(pk)
                if isinstance(pv, str) and pv.strip():
                    all_producers.add(pv.strip())

        c_raw = src.get("decision_contract")
        e_raw = src.get("decision_effect")
        if c_raw is not None and not isinstance(c_raw, dict):
            failures.append("invalid_decision_contract:must_be_object")
            c_raw = None
        if e_raw is not None and not isinstance(e_raw, dict):
            failures.append("invalid_decision_effect:must_be_object")
            e_raw = None
        if c_raw is not None or e_raw is not None:
            pairs.append((src, c_raw, e_raw))

        c_list = [x for x in (src.get("decision_contracts") or []) if isinstance(x, dict)]
        e_list = [x for x in (src.get("decision_effects") or []) if isinstance(x, dict)]
        if c_list or e_list:
            matched_c: set[int] = set()
            for e_entry in e_list:
                e_prod = str(e_entry.get("producer_id") or e_entry.get("organ_id") or "").strip()
                pair_c: dict[str, Any] | None = None
                for ci, c_entry in enumerate(c_list):
                    if ci in matched_c:
                        continue
                    c_prod = str(c_entry.get("producer_id") or c_entry.get("organ_id") or "").strip()
                    if (e_prod and e_prod == c_prod) or (len(c_list) == 1 and len(e_list) == 1):
                        pair_c = c_entry
                        matched_c.add(ci)
                        break
                pairs.append((src, pair_c, e_entry))
            for ci, c_entry in enumerate(c_list):
                if ci not in matched_c:
                    pairs.append((src, c_entry, None))

        if not (c_raw is not None or e_raw is not None or c_list or e_list) and any(
            k in src and src[k] is not None for k in _DECISION_EFFECT_KEYS
        ):
            pairs.append((src, None, None))

    if has_default_on_false:
        failures.append("missing_default_on_activation")
    if len(all_producers) > 1:
        failures.append("conflicting_producer_id")
    if explicit_unconsumed:
        failures.append("downstream_not_consumed")

    eval_states: list[str] = []
    all_credited = bool(pairs) and not failures
    for src, c_item, e_item in pairs:
        gate_res = evaluate_decision_effect_gates(src, contract=c_item, effect=e_item)
        failures.extend(str(f) for f in (gate_res.get("gate_failures") or []))
        eff_state = str(gate_res.get("effective_state") or "AVAILABLE")
        eval_states.append(eff_state)
        if float(gate_res.get("operational_credit") or 0.0) <= 0.0:
            all_credited = False

    dedup_failures = list(dict.fromkeys(failures))
    if explicit_unconsumed or not all_credited or dedup_failures:
        fallback_state = next(
            (s for s in eval_states if s not in {"CONSUMED", "EFFECTIVE"}),
            "INVOKED" if merged_out else "AVAILABLE",
        )
        return {
            "decision_effect_enforced": True,
            "operational_credit": 0.0,
            "decision_effect_state": fallback_state,
            "decision_effect_gate_failures": dedup_failures,
        }

    return {
        "decision_effect_enforced": True,
        "operational_credit": 1.0,
        "decision_effect_state": "EFFECTIVE",
        "decision_effect_gate_failures": [],
    }


def _extract_predicted_defect_prob(sources: Sequence[dict[str, Any]]) -> float | None:
    for src in sources:
        for key in ("predicted_defect_prob", "failure_probability", "predicted_prob"):
            raw = src.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                val = float(raw)
                if math.isfinite(val) and 0.0 <= val <= 1.0:
                    return val
            except (TypeError, ValueError):
                continue
    return None
