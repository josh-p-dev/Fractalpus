"""Drop-in PreInvocation cell: <2ms bounded-tail loud organ alarm.

Reads at most ``max_tail_bytes`` from ``.ops/degraded_organs.jsonl`` and emits
a ``[LOUD_ORGAN_ALARM]`` system message when any organ has ``>= threshold``
errors within ``window_seconds``.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_DEFAULT_THRESHOLD = 3
_DEFAULT_WINDOW_SECONDS = 86400
_DEFAULT_MAX_TAIL_BYTES = 65536
_MAX_ERROR_CHARS = 140


def _parse_utc_timestamp(raw: Any) -> float | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _truncate_single_line(raw: Any, max_chars: int = _MAX_ERROR_CHARS) -> str:
    text = " ".join(str(raw or "").splitlines()).strip()
    if len(text) <= max_chars:
        return text
    return f"{text[: max_chars - 3]}..."


def _evaluate_offenders(
    log_path: Path,
    *,
    threshold: int,
    window_seconds: int,
    max_tail_bytes: int,
) -> list[tuple[str, int, str]]:
    if not log_path.is_file():
        return []

    try:
        file_size = log_path.stat().st_size
        if file_size <= 0:
            return []
        with log_path.open("rb") as fh:
            offset = max(0, file_size - max_tail_bytes)
            if offset > 0:
                fh.seek(offset)
            raw_bytes = fh.read(max_tail_bytes)
    except OSError:
        return []

    text = raw_bytes.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if offset > 0 and lines:
        lines = lines[1:]

    now_ts = datetime.now(timezone.utc).timestamp()
    cutoff_ts = now_ts - max(0, window_seconds)

    counts: dict[str, int] = {}
    last_errors: dict[str, str] = {}

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            entry = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue

        organ = str(entry.get("organ") or "").strip()
        if not organ:
            continue

        ts = _parse_utc_timestamp(entry.get("utc"))
        if ts is not None and ts < cutoff_ts:
            continue

        counts[organ] = counts.get(organ, 0) + 1
        err_msg = entry.get("error") or entry.get("message") or entry.get("reason") or "unknown error"
        last_errors[organ] = _truncate_single_line(err_msg)

    return [
        (organ, count, last_errors.get(organ, "unknown error"))
        for organ, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if count >= threshold
    ]


def check_degraded_organs_alarm(
    ops_dir: Path,
    *,
    threshold: int = _DEFAULT_THRESHOLD,
    window_seconds: int = _DEFAULT_WINDOW_SECONDS,
    max_tail_bytes: int = _DEFAULT_MAX_TAIL_BYTES,
) -> str | None:
    """Return a ``[LOUD_ORGAN_ALARM]`` string if any organ meets the error threshold."""
    ops_path = Path(ops_dir)
    log_path = ops_path / "degraded_organs.jsonl"
    offenders = _evaluate_offenders(
        log_path,
        threshold=threshold,
        window_seconds=window_seconds,
        max_tail_bytes=max_tail_bytes,
    )
    if not offenders:
        return None

    # Only reconcile on the alarm path so the clean <2ms hot path has zero overhead.
    try:
        from fractalpus.vitals.degraded_organ_reconciler import (
            reconcile_degraded_organs,
        )

        result = reconcile_degraded_organs(ops_path)
        if result.resolved_count > 0:
            offenders = _evaluate_offenders(
                log_path,
                threshold=threshold,
                window_seconds=window_seconds,
                max_tail_bytes=max_tail_bytes,
            )
            if not offenders:
                return None
    except Exception as exc:  # noqa: BLE001 — fail-open; still emit the alarm if reconcile errors
        logging.getLogger(__name__).debug("degraded_organ_reconciler failed: %s", exc)

    parts = [f"{organ}={count} (last: {err})" for organ, count, err in offenders]
    return f"[LOUD_ORGAN_ALARM] Degraded organs detected: {'; '.join(parts)}"


def run_cell(payload: dict[str, Any], repo_root: Path) -> dict[str, Any] | None:
    """PreInvocation cell entrypoint."""
    _ = payload
    alarm = check_degraded_organs_alarm(Path(repo_root) / ".ops")
    if not alarm:
        return None
    return {"injectSteps": [{"systemMessage": {"systemMessage": alarm}}]}
