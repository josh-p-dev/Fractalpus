"""Active autophagy runtime for read-only organ ROI scoring from the capability ledger."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sys
from typing import Any
from uuid import uuid4

__all__ = ["score_organ_roi_from_ledger"]

_ORGAN_ID = "autophagy"
_LEDGER_REL_PATH = Path(".ops") / "capability_ledger.jsonl"
_ALLOWED_KINDS = frozenset((None, "", "organ"))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _extract_numeric(record: dict[str, Any], key: str) -> float | None:
    """Extract a finite non-boolean numeric value from record['detail'] or top-level record."""
    detail = record.get("detail")
    raw: Any = None
    found = False
    if isinstance(detail, dict) and key in detail:
        raw = detail[key]
        found = raw is not None
    if not found and key in record:
        raw = record[key]
        found = raw is not None
    if not found or isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val):
        return None
    return val


def _append_jsonl_atomic(ledger_path: Path, payload: dict[str, Any]) -> None:
    """Atomically append a single-line JSON event to the capability ledger."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

    with ledger_path.open("a+b") as handle:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                handle.seek(0, os.SEEK_END)
                handle.write(line)
                handle.flush()
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                handle.seek(0, os.SEEK_END)
                handle.write(line)
                handle.flush()
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _emit_autophagy_event(
    root: Path,
    *,
    state: str,
    execution_id: str,
    tokens_saved_est: int = 0,
    ms_saved: float = 0.0,
) -> None:
    """Emit an autophagy organ event using the shared ledger writer when available."""
    detail = {
        "tokens_saved_est": int(tokens_saved_est),
        "ms_saved": float(ms_saved),
    }

    try:
        from fractalpus.octopus_brain.ledger import emit_organ_event  # type: ignore[import-not-found]
    except ImportError:
        emit_organ_event = None

    if emit_organ_event is not None:
        try:
            emit_organ_event(
                root,
                capability_id=_ORGAN_ID,
                state=state,
                execution_id=execution_id,
                provenance="live",
                detail=detail,
            )
            return
        except TypeError:
            pass

    event: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp_utc": _utc_now_iso(),
        "event_id": uuid4().hex,
        "execution_id": execution_id,
        "parent_event_id": None,
        "capability_id": _ORGAN_ID,
        "kind": "organ",
        "state": state,
        "provenance": "live",
        "detail": detail,
    }
    _append_jsonl_atomic(root / _LEDGER_REL_PATH, event)


def score_organ_roi_from_ledger(
    repo_root: Path | str,
    *,
    min_observation_waves: int = 1,
    execution_id: str = "",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Compute read-only per-organ ROI scores from ``.ops/capability_ledger.jsonl``.

    Reads the ledger *before* emitting autophagy's own event(s) so self-emissions
    never inflate the observed metrics for this invocation. Never deletes or
    modifies any source files.
    """
    root = Path(repo_root)
    ledger_path = root / _LEDGER_REL_PATH
    min_waves = int(min_observation_waves)

    raw_stats: dict[str, dict[str, Any]] = {}
    all_waves: set[str] = set()

    if ledger_path.is_file():
        try:
            content = ledger_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            content = ""

        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue

            kind = record.get("kind")
            if kind not in _ALLOWED_KINDS:
                continue

            cap_raw = record.get("capability_id")
            if not isinstance(cap_raw, str):
                continue
            cap_id = cap_raw.strip()
            if not cap_id:
                continue

            entry = raw_stats.setdefault(
                cap_id,
                {
                    "invoked": 0,
                    "effective": 0,
                    "tokens_saved_est": 0,
                    "ms_saved": 0.0,
                    "waves": set(),
                },
            )

            state = record.get("state")
            if state == "invoked":
                entry["invoked"] += 1
            elif state == "effective":
                entry["effective"] += 1

            exec_raw = record.get("execution_id")
            if isinstance(exec_raw, str):
                exec_clean = exec_raw.strip()
                if exec_clean:
                    entry["waves"].add(exec_clean)
                    all_waves.add(exec_clean)

            tok = _extract_numeric(record, "tokens_saved_est")
            if tok is not None:
                entry["tokens_saved_est"] += max(0, int(tok))

            ms = _extract_numeric(record, "ms_saved")
            if ms is not None:
                entry["ms_saved"] += max(0.0, float(ms))

    observation_waves_seen = len(all_waves)
    eligible_for_pruning = observation_waves_seen >= min_waves

    organ_scores: dict[str, dict[str, Any]] = {}
    compost_recommendations: list[dict[str, Any]] = []
    keep_organs: list[str] = []

    for cap_id in sorted(raw_stats):
        stats = raw_stats[cap_id]
        invoked = int(stats["invoked"])
        effective_count = int(stats["effective"])
        effective_rate = round(effective_count / invoked, 4) if invoked > 0 else 0.0
        wave_ids = sorted(stats["waves"])
        obs_waves = len(wave_ids)
        tokens_val = int(stats["tokens_saved_est"])
        ms_val = float(stats["ms_saved"])

        if effective_count > 0:
            keep_organs.append(cap_id)
            status = "keep"
            note = f"Organ {cap_id!r} recorded {effective_count} effective receipt(s)."
        elif not eligible_for_pruning:
            status = "insufficient_observation_waves"
            note = (
                f"Only {observation_waves_seen}/{min_waves} observation wave(s) seen; "
                "pruning deferred."
            )
        elif invoked > 0:
            status = "review_for_compost"
            note = (
                f"Organ {cap_id!r} was invoked {invoked} time(s) across "
                f"{obs_waves} wave(s) with 0 effective receipts."
            )
            compost_recommendations.append(
                {
                    "capability_id": cap_id,
                    "action": "review_for_compost",
                    "read_only": True,
                    "invoked": invoked,
                    "effective": effective_count,
                    "observation_waves": obs_waves,
                    "reason": note,
                }
            )
        else:
            status = "unobserved"
            note = f"Organ {cap_id!r} has 0 invoked and 0 effective receipts."

        organ_scores[cap_id] = {
            "invoked": invoked,
            "effective": effective_count,
            "effective_rate": effective_rate,
            "tokens_saved_est": tokens_val,
            "ms_saved": ms_val,
            "observation_waves": obs_waves,
            "wave_ids": wave_ids,
            "status": status,
            "note": note,
        }

    tokens_saved_est = int(sum(s["tokens_saved_est"] for s in organ_scores.values()))
    ms_saved = float(sum(s["ms_saved"] for s in organ_scores.values()))
    effective = bool(len(organ_scores) > 0)

    if emit_ledger:
        _emit_autophagy_event(
            root,
            state="invoked",
            execution_id=execution_id,
            tokens_saved_est=0,
            ms_saved=0.0,
        )
        if effective:
            _emit_autophagy_event(
                root,
                state="effective",
                execution_id=execution_id,
                tokens_saved_est=0,
                ms_saved=0.0,
            )

    return {
        "organ": _ORGAN_ID,
        "observation_waves_seen": observation_waves_seen,
        "eligible_for_pruning": eligible_for_pruning,
        "organ_scores": organ_scores,
        "compost_recommendations": compost_recommendations,
        "keep_organs": keep_organs,
        "tokens_saved_est": tokens_saved_est,
        "ms_saved": ms_saved,
        "effective": effective,
    }
