"""Single-pass, zero-polling stalled-worker watchdog for active shift lanes.

Reads active shift cards under ``<ops_dir>/shifts/active/`` and classifies each
lane strictly into one of four states:

- ``healthy``: active lane with recent activity within ``stale_seconds``.
- ``ready_to_retire``: lane has a valid ``DONE.json`` receipt or explicit
  completed status.
- ``nudge_required``: active lane idle at or beyond ``stale_seconds`` without
  a ``DONE.json`` receipt.
- ``stale_orphan``: missing/invalid conversation ID, missing parent (for
  non-L0 lanes), missing activity timestamp, or idle at or beyond
  ``orphan_seconds``.

Provides a bounded, idempotent nudge planner deduplicated per
``(conversation_id, window_bucket)`` with state persisted atomically under
``<ops_dir>/stalled_worker_watchdog_nudges.json`` when ``dry_run`` is False.

Pure Python 3.10+ stdlib only. Zero polling loops, zero sleeps, zero threads,
zero invented concurrency caps, and zero ETA estimates.
"""

# cli-only-intentional: reason="on-demand non-polling stalled-worker detector CLI (fractalpus watchdog); live heartbeat_supervisor wiring tracked as follow-up" expiry=2027-02-01

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

WATCHDOG_SCHEMA = "StalledWorkerWatchdogV1"

CLASSIFICATION_HEALTHY = "healthy"
CLASSIFICATION_READY_TO_RETIRE = "ready_to_retire"
CLASSIFICATION_NUDGE_REQUIRED = "nudge_required"
CLASSIFICATION_STALE_ORPHAN = "stale_orphan"

ALL_CLASSIFICATIONS: tuple[str, ...] = (
    CLASSIFICATION_HEALTHY,
    CLASSIFICATION_READY_TO_RETIRE,
    CLASSIFICATION_NUDGE_REQUIRED,
    CLASSIFICATION_STALE_ORPHAN,
)

DEFAULT_STALE_SECONDS = 300.0
DEFAULT_ORPHAN_SECONDS = 1800.0
NUDGE_STATE_FILENAME = "stalled_worker_watchdog_nudges.json"

_COMPLETED_STATUSES: frozenset[str] = frozenset(
    {"completed", "complete", "done", "finished", "closed", "retired", "archived"}
)
_INVALID_IDS: frozenset[str] = frozenset({"", "none", "null", "unknown", "missing"})

_ACTIVITY_TIMESTAMP_KEYS: tuple[str, ...] = (
    "last_heartbeat_at",
    "last_heartbeat_utc",
    "last_heartbeat_ts",
    "heartbeat_at",
    "heartbeat_utc",
    "last_activity_at",
    "last_seen_at",
    "updated_at",
    "ts",
    "started_at",
    "created_at",
    "created_ts",
)

DoneResolver = Callable[[dict[str, Any], Path, Path | None], dict[str, Any] | None]


def _validate_threshold(name: str, value: float) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    return parsed


def _parse_epoch(raw: Any) -> float | None:
    """Coerce an epoch number or ISO-8601 string to finite non-negative seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) and val >= 0.0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            numeric = float(text)
            return numeric if math.isfinite(numeric) and numeric >= 0.0 else None
        except ValueError:
            pass
        iso = f"{text[:-1]}+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        epoch = dt.timestamp()
        return epoch if math.isfinite(epoch) and epoch >= 0.0 else None
    return None


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _clean_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if cleaned.lower() in _INVALID_IDS:
        return None
    return cleaned


def _extract_conversation_id(card: dict[str, Any]) -> str | None:
    for key in ("conversation_id", "cid", "id"):
        cid = _clean_id(card.get(key))
        if cid is not None:
            return cid
    return None


def _extract_parent_id(card: dict[str, Any]) -> str | None:
    for key in ("parent_conversation_id", "parent_cid", "parent_id", "parent"):
        pid = _clean_id(card.get(key))
        if pid is not None:
            return pid
    return None


def _extract_level(card: dict[str, Any]) -> str:
    raw = card.get("level")
    return raw.strip().lower() if isinstance(raw, str) else ""


def _is_completed_status(card: dict[str, Any]) -> bool:
    if card.get("done") is True:
        return True
    for key in ("status", "state"):
        raw = card.get(key)
        if isinstance(raw, str) and raw.strip().lower() in _COMPLETED_STATUSES:
            return True
    return False


def _extract_last_activity_ts(card: dict[str, Any], card_path: Path | None) -> float | None:
    for key in _ACTIVITY_TIMESTAMP_KEYS:
        ts = _parse_epoch(card.get(key))
        if ts is not None:
            return ts
    if card_path is not None and card_path.is_file():
        try:
            return float(card_path.stat().st_mtime)
        except OSError:
            return None
    return None


def default_done_resolver(
    card: dict[str, Any],
    ops_dir: Path,
    card_path: Path | None = None,
) -> dict[str, Any] | None:
    """Resolve an optional ``DONE.json`` receipt for a shift card."""
    for key in ("done_json_path", "done_path"):
        raw = card.get(key)
        if isinstance(raw, str) and raw.strip():
            receipt = _read_json_dict(Path(raw.strip()))
            if receipt is not None:
                return receipt

    for key in ("worktree_path", "worktree"):
        raw = card.get(key)
        if isinstance(raw, str) and raw.strip():
            receipt = _read_json_dict(Path(raw.strip()) / "DONE.json")
            if receipt is not None:
                return receipt

    cid = _extract_conversation_id(card)
    if cid is not None:
        for candidate in (
            ops_dir / "shifts" / "done" / f"{cid}.json",
            ops_dir / "done" / cid / "DONE.json",
        ):
            receipt = _read_json_dict(candidate)
            if receipt is not None:
                return receipt

    if card_path is not None:
        receipt = _read_json_dict(ops_dir / "shifts" / "done" / f"{card_path.stem}.json")
        if receipt is not None:
            return receipt

    return None


def classify_shift_card(
    card: dict[str, Any],
    *,
    ops_dir: Path,
    now_ts: float,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    orphan_seconds: float = DEFAULT_ORPHAN_SECONDS,
    card_path: Path | None = None,
    done_resolver: DoneResolver | None = None,
) -> dict[str, Any]:
    """Classify a single active shift card into one of four strict states."""
    resolver = done_resolver or default_done_resolver
    cid = _extract_conversation_id(card)
    parent_id = _extract_parent_id(card)
    level = _extract_level(card)
    last_activity_ts = _extract_last_activity_ts(card, card_path)
    idle_seconds = (
        round(max(0.0, now_ts - last_activity_ts), 3)
        if last_activity_ts is not None
        else None
    )

    done_receipt = resolver(card, ops_dir, card_path)
    if done_receipt is not None or _is_completed_status(card):
        reason = "done_receipt_present" if done_receipt is not None else "explicit_completed_status"
        classification = CLASSIFICATION_READY_TO_RETIRE
    elif cid is None:
        reason = "missing_or_invalid_conversation_id"
        classification = CLASSIFICATION_STALE_ORPHAN
    elif level != "l0" and parent_id is None:
        reason = "missing_parent"
        classification = CLASSIFICATION_STALE_ORPHAN
    elif idle_seconds is None:
        reason = "missing_activity_timestamp"
        classification = CLASSIFICATION_STALE_ORPHAN
    elif idle_seconds >= orphan_seconds:
        reason = "exceeded_orphan_threshold"
        classification = CLASSIFICATION_STALE_ORPHAN
    elif idle_seconds >= stale_seconds:
        reason = "exceeded_stale_threshold"
        classification = CLASSIFICATION_NUDGE_REQUIRED
    else:
        reason = "recent_activity"
        classification = CLASSIFICATION_HEALTHY

    return {
        "card_file": card_path.name if card_path is not None else None,
        "conversation_id": cid,
        "parent_id": parent_id,
        "level": level or None,
        "classification": classification,
        "reason": reason,
        "idle_seconds": idle_seconds,
        "has_done_receipt": done_receipt is not None,
    }


def plan_nudges(
    lanes: list[dict[str, Any]],
    *,
    ops_dir: Path,
    now_ts: float,
    window_seconds: float,
    dry_run: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Build deterministic, deduplicated nudge actions for ``nudge_required`` lanes."""
    bucket_width = max(1.0, float(window_seconds))
    window_bucket = int(now_ts // bucket_width)
    state_path = ops_dir / NUDGE_STATE_FILENAME

    existing = _read_json_dict(state_path)
    sent_map: dict[str, Any] = {}
    if isinstance(existing, dict) and isinstance(existing.get("sent"), dict):
        sent_map = dict(existing["sent"])

    planned: list[dict[str, Any]] = []
    skipped_dedup = 0
    state_dirty = False

    for lane in lanes:
        if lane.get("classification") != CLASSIFICATION_NUDGE_REQUIRED:
            continue
        cid = lane.get("conversation_id")
        if not isinstance(cid, str) or not cid:
            continue
        dedup_key = f"{cid}:{window_bucket}"
        if dedup_key in sent_map:
            skipped_dedup += 1
            continue

        idle_s = lane.get("idle_seconds")
        idle_label = f"{int(idle_s)}s" if isinstance(idle_s, (int, float)) else "unknown"
        planned.append(
            {
                "action": "nudge",
                "conversation_id": cid,
                "parent_id": lane.get("parent_id"),
                "recipient": cid,
                "window_bucket": window_bucket,
                "dedup_key": dedup_key,
                "idle_seconds": idle_s,
                "dry_run": dry_run,
                "message": (
                    f"[WATCHDOG_NUDGE] Lane {cid} idle {idle_label} without DONE.json; "
                    "push status or completion receipt."
                ),
            }
        )
        sent_map[dedup_key] = {
            "conversation_id": cid,
            "window_bucket": window_bucket,
            "recorded_at": now_ts,
        }
        state_dirty = True

    if state_dirty and not dry_run:
        _atomic_write_json(
            state_path,
            {
                "schema": WATCHDOG_SCHEMA,
                "window_seconds": bucket_width,
                "sent": sent_map,
            },
        )

    return planned, skipped_dedup


def scan_stalled_workers(
    ops_dir: Path | str,
    *,
    stale_seconds: float = DEFAULT_STALE_SECONDS,
    orphan_seconds: float = DEFAULT_ORPHAN_SECONDS,
    nudge: bool = False,
    dry_run: bool = False,
    now_ts: float | None = None,
    done_resolver: DoneResolver | None = None,
) -> dict[str, Any]:
    """Execute a single-pass scan over ``<ops_dir>/shifts/active/``."""
    t0 = time.perf_counter()
    stale_s = _validate_threshold("stale_seconds", stale_seconds)
    orphan_s = _validate_threshold("orphan_seconds", orphan_seconds)
    ops_path = Path(ops_dir)
    active_dir = ops_path / "shifts" / "active"
    eval_now = float(now_ts) if now_ts is not None else time.time()

    counts: dict[str, int] = {key: 0 for key in ALL_CLASSIFICATIONS}
    lanes: list[dict[str, Any]] = []

    if active_dir.is_dir():
        for card_path in sorted(active_dir.glob("*.json")):
            card = _read_json_dict(card_path)
            if card is None:
                lane = {
                    "card_file": card_path.name,
                    "conversation_id": None,
                    "parent_id": None,
                    "level": None,
                    "classification": CLASSIFICATION_STALE_ORPHAN,
                    "reason": "unreadable_or_invalid_json",
                    "idle_seconds": None,
                    "has_done_receipt": False,
                }
            else:
                lane = classify_shift_card(
                    card,
                    ops_dir=ops_path,
                    now_ts=eval_now,
                    stale_seconds=stale_s,
                    orphan_seconds=orphan_s,
                    card_path=card_path,
                    done_resolver=done_resolver,
                )
            counts[lane["classification"]] += 1
            lanes.append(lane)

    nudges: list[dict[str, Any]] = []
    nudges_skipped_dedup = 0
    if nudge:
        nudges, nudges_skipped_dedup = plan_nudges(
            lanes,
            ops_dir=ops_path,
            now_ts=eval_now,
            window_seconds=stale_s,
            dry_run=dry_run,
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "schema": WATCHDOG_SCHEMA,
        "ops_dir": str(ops_path),
        "shifts_active_dir": str(active_dir),
        "stale_seconds": stale_s,
        "orphan_seconds": orphan_s,
        "nudge_enabled": bool(nudge),
        "dry_run": bool(dry_run),
        "total_lanes": len(lanes),
        "counts": counts,
        "elapsed_ms": elapsed_ms,
        "nudges": nudges,
        "nudges_skipped_dedup": nudges_skipped_dedup,
        "lanes": lanes,
    }
