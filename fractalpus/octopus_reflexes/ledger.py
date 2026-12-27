"""Universal capability ledger emitter for Fractalpus octopus reflexes.

Pure-stdlib hot-path helper that appends honest ``invoked`` and ``effective``
JSONL events compatible with ``fractalpus.smartscripts.recorder``.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "SCHEMA_VERSION",
    "LEDGER_KIND",
    "PROVENANCE_LIVE",
    "VALID_STATES",
    "DECISION_CONTRACT_SCHEMA",
    "DECISION_EFFECT_SCHEMA",
    "build_decision_contract",
    "evaluate_decision_effect",
    "emit_organ_receipt",
    "summarize_organ_ledger",
]

SCHEMA_VERSION = "1.0"
LEDGER_KIND = "octopus_reflex"
PROVENANCE_LIVE = "live_execution"
VALID_STATES: frozenset[str] = frozenset({"invoked", "executed", "effective"})
DECISION_CONTRACT_SCHEMA = "DecisionContractV1"
DECISION_EFFECT_SCHEMA = "DecisionEffectV1"

_PLACEHOLDER_ACTORS: frozenset[str] = frozenset(
    {"", "none", "n/a", "na", "null", "unknown", "self", "producer", "tbd"}
)
_EMPTY_SENTINELS: frozenset[str] = frozenset(
    {"", "none", "n/a", "na", "null", "unknown", "tbd"}
)
_CONFLICT_CLAIM_KEYS: frozenset[str] = frozenset(
    {
        "claimed_state",
        "decision_effect_state",
        "effective_state",
        "claim",
        "event_type",
        "state",
    }
)
_PRODUCER_KEYS: frozenset[str] = frozenset(
    {"producer_id", "producer", "organ_id", "capability_id"}
)
_NON_LIVE_FLAGS: tuple[str, ...] = ("dry_run", "fixture", "synthetic_test")

_GATE_FN_UNRESOLVED = object()
_cached_gate_fn: Any = _GATE_FN_UNRESOLVED


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _get_effective_work_gate_fn() -> Any:
    """Resolve and cache ``effective_work.evaluate_decision_effect_gates`` once."""
    global _cached_gate_fn
    if _cached_gate_fn is not _GATE_FN_UNRESOLVED:
        return _cached_gate_fn
    mod = sys.modules.get("fractalpus.effective_work")
    if mod is None:
        try:
            from fractalpus import effective_work as mod  # type: ignore[no-redef]
        except Exception:
            _cached_gate_fn = None
            return None
    fn = getattr(mod, "evaluate_decision_effect_gates", None)
    _cached_gate_fn = fn if callable(fn) else None
    return _cached_gate_fn


def build_decision_contract(
    *,
    organ: str,
    consumer_id: str | None = None,
    activation_mechanism: str | None = None,
    default_on: bool = True,
    provenance: str = PROVENANCE_LIVE,
) -> dict[str, Any]:
    """Construct a ``DecisionContractV1`` payload for an octopus reflex organ."""
    organ_str = str(organ)
    resolved_consumer = (
        f"octopus_reflexes.consumer.{organ_str}"
        if consumer_id is None
        else str(consumer_id)
    )
    resolved_mechanism = (
        f"reflex:{organ_str}"
        if activation_mechanism is None
        else str(activation_mechanism)
    )
    return {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": organ_str,
        "identified_consumer": resolved_consumer,
        "activation_mechanism": resolved_mechanism,
        "default_on": bool(default_on),
        "provenance": str(provenance),
    }


def _has_crash_evidence_stdlib(containers: list[Mapping[str, Any]]) -> bool:
    for m in containers:
        if m.get("crashed") is True:
            return True
        for key in ("error_type", "crash_reason"):
            val = m.get(key)
            if isinstance(val, str) and val.strip():
                return True
        ec = m.get("exit_code")
        if ec is not None and not isinstance(ec, bool) and isinstance(ec, (int, float)) and ec != 0:
            return True
    return False


def _has_valid_delta_stdlib(behavioral_delta: Any) -> bool:
    if isinstance(behavioral_delta, Mapping):
        if any(
            behavioral_delta.get(flag) is True
            for flag in ("self_certified", "estimated", "dry_run", "synthetic_test")
        ):
            return False
        if behavioral_delta.get("changed") is False or behavioral_delta.get("decision_changed") is False:
            return False
        if behavioral_delta.get("changed") is True or behavioral_delta.get("decision_changed") is True:
            return True
        if "before" in behavioral_delta and "after" in behavioral_delta:
            if behavioral_delta["before"] != behavioral_delta["after"]:
                return True
        for key in ("receipt_id", "receipt", "evidence_ref", "evidence_path"):
            val = behavioral_delta.get(key)
            if isinstance(val, str) and val.strip().lower() not in _EMPTY_SENTINELS:
                return True
        return False
    if isinstance(behavioral_delta, str):
        return behavioral_delta.strip().lower() not in _EMPTY_SENTINELS
    return False


def _evaluate_gates_stdlib(
    *,
    organ: str,
    state: str,
    target_claimed: str,
    decision_contract: Mapping[str, Any],
    behavioral_delta: Any,
    detail: Mapping[str, Any],
    provenance: str,
) -> dict[str, Any]:
    containers: list[Mapping[str, Any]] = [decision_contract, detail]
    if isinstance(behavioral_delta, Mapping):
        containers.append(behavioral_delta)
    failures: list[str] = []

    consumer_id = str(decision_contract.get("identified_consumer") or "").strip()
    g1_ok = (
        bool(consumer_id)
        and consumer_id.lower() not in _PLACEHOLDER_ACTORS
        and consumer_id != organ
    )
    if not g1_ok:
        failures.append(
            "consumer_matches_producer" if consumer_id == organ else "missing_identified_consumer"
        )

    activation_mechanism = str(decision_contract.get("activation_mechanism") or "").strip()
    default_on = decision_contract.get("default_on") is True
    g2_ok = bool(activation_mechanism) and default_on
    if not g2_ok:
        failures.append("missing_default_on_activation")

    non_live_flag = any(m.get(flag) for m in containers for flag in _NON_LIVE_FLAGS)
    has_crash = _has_crash_evidence_stdlib(containers)
    g3_ok = provenance == PROVENANCE_LIVE and not non_live_flag and not has_crash
    if provenance != PROVENANCE_LIVE or non_live_flag:
        failures.append(f"non_live_provenance:{provenance}")
    if has_crash:
        failures.append("execution_crash_detected")

    g4_ok = _has_valid_delta_stdlib(behavioral_delta)
    if not g4_ok:
        failures.append("missing_behavioral_delta_receipt")

    explicit_zero_invoked = (
        detail.get("invoked") is False
        or (
            isinstance(detail.get("invoked"), int)
            and not isinstance(detail.get("invoked"), bool)
            and detail["invoked"] == 0
        )
        or state.lower() in {"available", "enabled"}
    )
    if explicit_zero_invoked:
        failures.append("zero_invocations_cannot_earn_credit")

    all_four = g1_ok and g2_ok and g3_ok and g4_ok and not explicit_zero_invoked
    if all_four and target_claimed == "EFFECTIVE":
        eff_state = "EFFECTIVE"
    elif all_four and target_claimed == "CONSUMED":
        eff_state = "CONSUMED"
    elif explicit_zero_invoked:
        eff_state = "ENABLED" if state.lower() == "enabled" else "AVAILABLE"
    else:
        eff_state = "INVOKED"

    return {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "claimed_state": target_claimed,
        "effective_state": eff_state,
        "downgraded": target_claimed in {"CONSUMED", "EFFECTIVE"} and not all_four,
        "self_certified_rejected": consumer_id == organ and target_claimed in {"CONSUMED", "EFFECTIVE"},
        "operational_credit": 1.0 if eff_state == "EFFECTIVE" else 0.0,
        "gates": {
            "identified_consumer": g1_ok,
            "default_on_activation": g2_ok,
            "live_execution_zero_crashes": g3_ok,
            "behavioral_delta_receipt": g4_ok,
        },
        "gate_failures": failures,
        "producer_id": organ,
        "consumer_id": consumer_id or None,
        "activation_mechanism": activation_mechanism or None,
        "provenance": provenance,
    }


def evaluate_decision_effect(
    *,
    organ: str,
    state: str,
    execution_id: str,
    decision_contract: dict[str, Any],
    behavioral_delta: dict[str, Any] | str | None = None,
    detail: dict[str, Any] | None = None,
    provenance: str = PROVENANCE_LIVE,
    claimed_state: str | None = None,
) -> dict[str, Any]:
    """Evaluate 4-gate ``DecisionEffectV1`` credit via ``effective_work`` or pure-stdlib fallback."""
    organ_str = str(organ)
    prov_str = str(provenance)
    target_claimed = (
        claimed_state.upper()
        if claimed_state is not None
        else ("EFFECTIVE" if state == "effective" else "INVOKED")
    )
    effective_delta: dict[str, Any] | str | None = behavioral_delta
    if state == "invoked" and effective_delta is None:
        effective_delta = {"changed": False}

    raw_detail = detail if isinstance(detail, dict) else {}
    probe_detail = dict(raw_detail)
    for key in _CONFLICT_CLAIM_KEYS:
        if key in probe_detail and str(probe_detail[key]).strip().upper() != target_claimed:
            del probe_detail[key]
    for key in _PRODUCER_KEYS:
        if key in probe_detail and str(probe_detail[key]).strip() != organ_str:
            del probe_detail[key]
    probe_detail["decision_contract"] = decision_contract
    probe_detail["claimed_state"] = target_claimed
    if effective_delta is not None:
        probe_detail["behavioral_delta"] = effective_delta
    else:
        probe_detail.pop("behavioral_delta", None)

    record: dict[str, Any] = {
        "capability_id": organ_str,
        "execution_id": str(execution_id),
        "state": state,
        "provenance": prov_str,
        "detail": probe_detail,
    }

    gate_fn = _get_effective_work_gate_fn()
    result: dict[str, Any] | None = None
    if gate_fn is not None:
        try:
            candidate = gate_fn(record, contract=decision_contract)
            if isinstance(candidate, dict):
                result = candidate
        except Exception:
            result = None

    if result is None:
        result = _evaluate_gates_stdlib(
            organ=organ_str,
            state=state,
            target_claimed=target_claimed,
            decision_contract=decision_contract,
            behavioral_delta=effective_delta,
            detail=probe_detail,
            provenance=prov_str,
        )

    # Enforce Pillar-4 invariant even if a custom/upstream helper differed.
    explicit_zero_invoked = (
        raw_detail.get("invoked") is False
        or (
            isinstance(raw_detail.get("invoked"), int)
            and not isinstance(raw_detail.get("invoked"), bool)
            and raw_detail["invoked"] == 0
        )
        or state.lower() in {"available", "enabled"}
    )
    if explicit_zero_invoked and result.get("effective_state") == "EFFECTIVE":
        result["effective_state"] = "ENABLED" if state.lower() == "enabled" else "AVAILABLE"
        result["operational_credit"] = 0.0
    elif state == "invoked" and target_claimed == "INVOKED" and result.get("effective_state") == "EFFECTIVE":
        result["effective_state"] = "INVOKED"
        result["operational_credit"] = 0.0

    result.setdefault("schema_version", DECISION_EFFECT_SCHEMA)
    result.setdefault("claimed_state", target_claimed)
    result.setdefault("effective_state", "INVOKED")
    result.setdefault("operational_credit", 1.0 if result["effective_state"] == "EFFECTIVE" else 0.0)
    result.setdefault("gates", {})
    result.setdefault("gate_failures", [])
    result.setdefault("producer_id", organ_str)
    result.setdefault("consumer_id", decision_contract.get("identified_consumer"))
    result.setdefault("activation_mechanism", decision_contract.get("activation_mechanism"))
    result.setdefault("provenance", prov_str)
    return result


def _build_event(
    *,
    organ: str,
    execution_id: str,
    state: str,
    parent_event_id: str | None,
    detail: dict[str, Any],
    timestamp_utc: str,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp_utc": timestamp_utc,
        "event_id": uuid.uuid4().hex,
        "execution_id": str(execution_id),
        "parent_event_id": parent_event_id,
        "capability_id": str(organ),
        "kind": LEDGER_KIND,
        "state": state,
        "provenance": PROVENANCE_LIVE,
        "detail": detail,
    }


def emit_organ_receipt(
    ledger_path: Path | str,
    *,
    organ: str,
    execution_id: str,
    elapsed_ms: float,
    effective: bool,
    detail: dict[str, Any] | None = None,
    tokens_saved_est: int = 0,
    consumer_id: str | None = None,
    activation_mechanism: str | None = None,
    behavioral_delta: dict[str, Any] | str | None = None,
    default_on: bool = True,
) -> dict[str, Any]:
    """Append honest ``invoked`` (and optional ``effective``) ledger events.

    Fail-soft on read-only filesystems or unwritable paths: returns
    ``ok=False`` and a structured ``warning`` while preserving the constructed
    ``events`` list so hot-path guards never crash.
    """
    target = Path(ledger_path)
    ts = _utc_now_iso()
    merged_detail: dict[str, Any] = dict(detail) if detail else {}
    merged_detail["ms"] = round(float(elapsed_ms), 3)
    merged_detail["tokens_saved_est"] = int(tokens_saved_est)

    contract = build_decision_contract(
        organ=organ,
        consumer_id=consumer_id,
        activation_mechanism=activation_mechanism,
        default_on=default_on,
        provenance=PROVENANCE_LIVE,
    )

    invoked_effect = evaluate_decision_effect(
        organ=organ,
        state="invoked",
        execution_id=execution_id,
        decision_contract=contract,
        behavioral_delta={"changed": False},
        detail=merged_detail,
        provenance=PROVENANCE_LIVE,
        claimed_state="INVOKED",
    )
    invoked_detail = dict(merged_detail) if effective else merged_detail
    invoked_detail["decision_contract"] = contract
    invoked_detail["decision_effect"] = invoked_effect
    invoked_detail["decision_effect_state"] = "INVOKED"
    invoked_detail["operational_credit"] = 0.0
    invoked_detail["identified_consumer"] = contract["identified_consumer"]
    invoked_detail["activation_mechanism"] = contract["activation_mechanism"]
    invoked_detail["default_on"] = contract["default_on"]

    invoked_event = _build_event(
        organ=organ,
        execution_id=execution_id,
        state="invoked",
        parent_event_id=None,
        detail=invoked_detail,
        timestamp_utc=ts,
    )
    events: list[dict[str, Any]] = [invoked_event]
    if effective:
        eff_delta: dict[str, Any] | str = (
            {
                "changed": True,
                "receipt_id": f"{execution_id}:{organ}:effective",
                "provenance": PROVENANCE_LIVE,
            }
            if behavioral_delta is None
            else behavioral_delta
        )
        eff_effect = evaluate_decision_effect(
            organ=organ,
            state="effective",
            execution_id=execution_id,
            decision_contract=contract,
            behavioral_delta=eff_delta,
            detail=merged_detail,
            provenance=PROVENANCE_LIVE,
            claimed_state="EFFECTIVE",
        )
        eff_state = str(eff_effect["effective_state"])
        eff_credit = 1.0 if eff_state == "EFFECTIVE" else 0.0
        effective_detail = dict(merged_detail)
        effective_detail.update(
            {
                "decision_contract": contract,
                "decision_effect": eff_effect,
                "decision_effect_state": eff_state,
                "operational_credit": eff_credit,
                "behavioral_delta": eff_delta,
                "identified_consumer": contract["identified_consumer"],
                "activation_mechanism": contract["activation_mechanism"],
                "default_on": contract["default_on"],
            }
        )
        effective_event = _build_event(
            organ=organ,
            execution_id=execution_id,
            state="effective",
            parent_event_id=invoked_event["event_id"],
            detail=effective_detail,
            timestamp_utc=ts,
        )
        events.append(effective_event)

    payload = "".join(
        json.dumps(ev, separators=(",", ":"), ensure_ascii=True) + "\n"
        for ev in events
    )
    warning: str | None = None
    ok = True
    try:
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
    except FileNotFoundError:
        try:
            parent = target.parent
            if str(parent):
                os.makedirs(parent, exist_ok=True)
            with open(target, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
        except OSError as exc:
            ok = False
            warning = f"ledger_write_failed: {type(exc).__name__}: {exc}"
    except OSError as exc:
        ok = False
        warning = f"ledger_write_failed: {type(exc).__name__}: {exc}"

    return {
        "ok": ok,
        "events": events,
        "warning": warning,
        "ledger_path": str(target),
    }


def summarize_organ_ledger(ledger_path: Path | str) -> dict[str, dict[str, int]]:
    """Summarize ``invoked`` and ``effective`` counts per organ from JSONL."""
    target = Path(ledger_path)
    if not target.is_file():
        return {}

    summary: dict[str, dict[str, int]] = {}
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                organ = record.get("capability_id")
                state = record.get("state")
                if not isinstance(organ, str) or not organ:
                    continue
                if state not in ("invoked", "effective"):
                    continue
                bucket = summary.setdefault(organ, {"invoked": 0, "effective": 0})
                bucket[state] += 1
    except OSError:
        return {}

    return summary
