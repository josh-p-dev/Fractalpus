"""Execution receipt guard requiring valid ``skill_id`` and bounded ``stderr_tail``.

Pure stdlib helper built on ``locked_append_jsonl_line`` so concurrent writers
never interleave or truncate JSONL receipt lines.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_STDERR_TAIL_CHARS = 500


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_skill_id(skill_id: Any) -> str:
    """Reject blank or ``"unknown"`` (case-insensitive) ``skill_id`` values."""
    if not isinstance(skill_id, str):
        raise ValueError(f"skill_id must be a non-blank string, got {type(skill_id).__name__}")  # noqa: TRY004
    cleaned = skill_id.strip()
    if not cleaned or cleaned.lower() == "unknown":
        raise ValueError(f"Invalid skill_id {skill_id!r}: blank or 'unknown' is forbidden")
    return cleaned


def _bound_stderr_tail(stderr: Any, max_chars: int = DEFAULT_STDERR_TAIL_CHARS) -> str:
    if stderr is None:
        return ""
    text = str(stderr)
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    return text[-max_chars:]


def write_exec_receipt(
    receipt_path: str | Path,
    *,
    skill_id: str,
    ok: bool = True,
    effective: bool | None = None,
    verified: bool = False,
    stage: str | None = None,
    exit_code: int | None = None,
    tokens_saved_est: int = 0,
    latency_ms: float = 0.0,
    stderr: str = "",
    stderr_max_chars: int = DEFAULT_STDERR_TAIL_CHARS,
    utc: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and atomically append a SmartScript execution receipt line.

    - Rejects blank or ``"unknown"`` ``skill_id`` with ``ValueError`` (zero writes).
    - Persists real ``tokens_saved_est`` (preserving ``> 0`` savings).
    - Enforces honest ``effective``/``verified``/``stage`` semantics (never emits
      ``verified=True`` or ``effective=True`` on a failed run).
    - Attaches bounded ``stderr_tail`` on failure (``H2-A5``).
    """
    validated_skill = validate_skill_id(skill_id)
    ts_utc = utc.strip() if isinstance(utc, str) and utc.strip() else _utc_now_iso()
    has_exit_int = isinstance(exit_code, int) and not isinstance(exit_code, bool)
    is_ok = bool(ok)
    if has_exit_int and exit_code != 0:
        is_ok = False
        effective_val = False
        verified_val = False
    elif not is_ok:
        effective_val = False
        verified_val = False
    elif has_exit_int and exit_code == 0:
        effective_val = True
        verified_val = True
    else:
        effective_val = True if effective is None else bool(effective)
        verified_val = bool(verified)

    raw_stage = stage.strip() if isinstance(stage, str) and stage.strip() else None
    if not is_ok:
        if raw_stage is not None and raw_stage.lower() not in {"verified", "effective"}:
            stage_val = raw_stage
        else:
            stage_val = "failed"
    elif has_exit_int and exit_code == 0:
        if raw_stage is not None and raw_stage.lower() not in {"executed", "invoked", "effective"}:
            stage_val = raw_stage
        else:
            stage_val = "verified"
    elif raw_stage is not None:
        stage_val = raw_stage
    elif verified_val:
        stage_val = "verified"
    elif effective_val:
        stage_val = "effective"
    else:
        stage_val = "executed"

    record: dict[str, Any] = {
        "schema_version": "exec_receipt.v2",
        "skill_id": validated_skill,
        "ok": is_ok,
        "effective": effective_val,
        "verified": verified_val,
        "stage": stage_val,
        "tokens_saved_est": int(tokens_saved_est),
        "latency_ms": float(latency_ms),
        "utc": ts_utc,
    }
    if exit_code is not None:
        record["exit_code"] = exit_code
    if not is_ok or stderr:
        record["stderr_tail"] = _bound_stderr_tail(stderr, max_chars=stderr_max_chars)
    if metadata:
        record["metadata"] = dict(metadata)

    from fractalpus.octopus_ledger.ledger_schema_v2 import locked_append_jsonl_line

    locked_append_jsonl_line(receipt_path, record)
    return record
