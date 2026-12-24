"""Append-only structured RSI event log with idempotency keys."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ._io import append_jsonl_locked, read_jsonl_safe, sha256_canonical_json, utc_now_iso

EVENTS_SCHEMA_VERSION = "1.0"
MAX_EVENT_LINE_BYTES = 16384


def default_events_path(ops_dir: Path | str) -> Path:
    """Return ``<ops_dir>/rsi/events.jsonl``."""
    return Path(ops_dir) / "rsi" / "events.jsonl"


def make_event(
    event: str,
    *,
    source: str,
    payload: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Construct a schema-v1.0 RSI event dictionary."""
    payload_dict = dict(payload) if payload is not None else {}
    if idempotency_key:
        ikey = str(idempotency_key)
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
    append_jsonl_locked(
        default_events_path(ops_dir),
        evt,
        max_line_bytes=MAX_EVENT_LINE_BYTES,
        idempotency_key=evt["idempotency_key"],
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
