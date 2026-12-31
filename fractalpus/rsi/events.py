"""Append-only structured RSI event log with idempotency keys."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ._io import append_jsonl_locked, read_jsonl_safe, sha256_canonical_json, utc_now_iso

EVENTS_SCHEMA_VERSION = "1.0"
MAX_EVENT_LINE_BYTES = 16384


def _emit_rsi_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    surface: str,
    event: str,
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
    organ_id = "fractalpus.rsi.events"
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
            detail={"action": action, "surface": surface, "event": event, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def default_events_path(ops_dir: Path | str) -> Path:
    """Return ``<ops_dir>/rsi/events.jsonl``."""
    return Path(ops_dir) / "rsi" / "events.jsonl"


def _validate_finite(value: Any, path: str = "payload") -> None:
    """Recursively reject NaN, Inf, and -Inf in event payloads."""
    if isinstance(value, bool):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite numeric value at {path}: {value!r}")
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            _validate_finite(v, f"{path}.{k}")
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _validate_finite(item, f"{path}[{idx}]")


def make_event(
    event: str,
    *,
    source: str,
    payload: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Construct a schema-v1.0 RSI event dictionary."""
    if not isinstance(event, str) or not event.strip():
        raise ValueError("event must be a non-empty string")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("source must be a non-empty string")
    if payload is not None and not isinstance(payload, Mapping):
        raise TypeError(f"payload must be a Mapping or None, got {type(payload).__name__}")
    payload_dict = dict(payload) if payload is not None else {}
    _validate_finite(payload_dict, "payload")
    if idempotency_key is not None:
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency_key must be a non-empty string when provided")
        ikey = idempotency_key.strip()
    else:
        ikey = sha256_canonical_json(
            {"event": event, "source": source, "payload": payload_dict}
        )[:24]
    event_id = "evt-" + sha256_canonical_json(
        {
            "event": event,
            "source": source,
            "idempotency_key": ikey,
            "payload": payload_dict,
        }
    )[:12]
    return {
        "schema_version": EVENTS_SCHEMA_VERSION,
        "event_id": event_id,
        "idempotency_key": ikey,
        "event": event,
        "ts_utc": utc_now_iso(),
        "source": source,
        "payload": payload_dict,
    }


def emit_event(
    ops_dir: Path | str,
    event: str,
    *,
    source: str,
    payload: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Create and append an RSI event to ``<ops_dir>/rsi/events.jsonl``."""
    evt = make_event(
        event,
        source=source,
        payload=payload,
        idempotency_key=idempotency_key,
    )
    appended = append_jsonl_locked(
        default_events_path(ops_dir),
        evt,
        max_line_bytes=MAX_EVENT_LINE_BYTES,
        idempotency_key=evt["idempotency_key"],
    )
    _emit_rsi_decision_effect(
        action="emit_event",
        consumer_id="fractalpus.rsi.harvest_consumer",
        activation_mechanism="fractalpus.rsi.events:emit_event",
        surface="post_tool_use",
        event="rsi.events.structured_event_emitted",
        before="event_log_pending",
        after=f"appended={bool(appended)}:{evt['event_id']}",
        receipt_id=evt["event_id"],
        effective=bool(appended),
        ops_dir=ops_dir,
        detail={"event_name": event, "source": source, "appended": bool(appended)},
    )
    return evt


def read_events(
    ops_dir: Path | str,
    *,
    event_filter: str | None = None,
    tail_bytes: int | None = None,
) -> list[dict[str, Any]]:
    """Read RSI events from ``<ops_dir>/rsi/events.jsonl``, optionally filtered by event name."""
    events = read_jsonl_safe(default_events_path(ops_dir), tail_bytes=tail_bytes)
    if event_filter is not None:
        return [e for e in events if e.get("event") == event_filter]
    return events
