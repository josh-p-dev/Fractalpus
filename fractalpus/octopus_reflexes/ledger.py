"""Universal capability ledger emitter for Fractalpus octopus reflexes.

Pure-stdlib hot-path helper that appends honest ``invoked`` and ``effective``
JSONL events compatible with ``fractalpus.smartscripts.recorder``.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "SCHEMA_VERSION",
    "LEDGER_KIND",
    "PROVENANCE_LIVE",
    "VALID_STATES",
    "emit_organ_receipt",
    "summarize_organ_ledger",
]

SCHEMA_VERSION = "1.0"
LEDGER_KIND = "octopus_reflex"
PROVENANCE_LIVE = "live_execution"
VALID_STATES: frozenset[str] = frozenset({"invoked", "executed", "effective"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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

    invoked_event = _build_event(
        organ=organ,
        execution_id=execution_id,
        state="invoked",
        parent_event_id=None,
        detail=dict(merged_detail),
        timestamp_utc=ts,
    )
    events: list[dict[str, Any]] = [invoked_event]
    if effective:
        effective_event = _build_event(
            organ=organ,
            execution_id=execution_id,
            state="effective",
            parent_event_id=invoked_event["event_id"],
            detail=dict(merged_detail),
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
        parent = target.parent
        if str(parent):
            os.makedirs(parent, exist_ok=True)
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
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
