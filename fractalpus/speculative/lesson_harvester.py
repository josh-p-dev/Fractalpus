"""Reduce, Reuse, Recycle lesson harvesting for speculative tournaments.

Extracts sanitized failure scars and runner-up insights from losing speculative
arms BEFORE their git worktrees are cleaned up, persisting them to an
airlock-safe JSONL store for future tournaments.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "speculative_lesson.v1"
DEFAULT_LESSONS_PATH = ".ops/speculative/lessons.jsonl"

# Airlock sanitization patterns (order matters for overlapping matches).
_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s\"'<>]+")
_WIN_DRIVE_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'<>]+")
_POSIX_USER_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s\"'<>]+")

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_PEM_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")

_ENV_SECRET_RE = re.compile(
    r"(\b(?:[A-Z0-9_]*_)?(?:API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY)\s*=\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s'\"#,;]+)",
    re.IGNORECASE,
)

_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)

_TOKEN_RE = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{4,}"
    r"|AIza[A-Za-z0-9_-]{6,}"
    r"|ghp_[A-Za-z0-9]{6,}"
    r"|github_pat_[A-Za-z0-9_]{6,}"
    r"|glpat-[A-Za-z0-9_-]{6,}"
    r"|hf_[A-Za-z0-9]{6,}"
    r"|AKIA[0-9A-Z]{8,}"
    r"|xox[baprs]-[A-Za-z0-9-]{6,}"
    r")"
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _get_field(candidate: Any, key: str, default: Any = None) -> Any:
    """Read a field from either a dict mapping or an object/dataclass instance."""
    if candidate is None:
        return default
    if isinstance(candidate, dict):
        return candidate.get(key, default)
    return getattr(candidate, key, default)


def sanitize_airlock_text(text: str) -> str:
    """Strip local paths, credentials, tokens, private keys, and emails."""
    if not text:
        return text

    sanitized = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    sanitized = _PEM_HEADER_RE.sub("[REDACTED_PRIVATE_KEY]", sanitized)
    sanitized = _ENV_SECRET_RE.sub(r"\1[REDACTED_ENV]", sanitized)
    sanitized = _BEARER_RE.sub("Bearer [REDACTED]", sanitized)
    sanitized = _TOKEN_RE.sub("[REDACTED_TOKEN]", sanitized)
    sanitized = _EMAIL_RE.sub("[REDACTED_EMAIL]", sanitized)

    # Replace user home directories before generic Windows drive paths.
    sanitized = _WIN_USER_PATH_RE.sub("<USER_HOME>", sanitized)
    sanitized = _POSIX_USER_PATH_RE.sub("<USER_HOME>", sanitized)
    sanitized = _WIN_DRIVE_PATH_RE.sub("<LOCAL_PATH>", sanitized)
    return sanitized


def _sanitize_obj(obj: Any) -> Any:
    """Recursively sanitize strings inside dicts, lists, and tuples."""
    if isinstance(obj, str):
        return sanitize_airlock_text(obj)
    if isinstance(obj, dict):
        return {
            (sanitize_airlock_text(k) if isinstance(k, str) else k): _sanitize_obj(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_sanitize_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_sanitize_obj(item) for item in obj)
    return obj


def _reject_non_finite_json_constant(token: str) -> Any:
    """Reject NaN/Infinity/-Infinity tokens during JSON decoding."""
    raise ValueError(f"Non-finite JSON constant rejected: {token!r}")


def _to_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise TypeError(f"Boolean is not a valid integer metric: {value!r}")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float is not a valid integer metric: {value!r}")
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Malformed integer metric: {value!r}") from exc


def _extract_files_changed(candidate: Any) -> list[str]:
    raw = _get_field(candidate, "files_changed", [])
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(item) for item in raw if item is not None]
    return [str(raw)]


def _extract_failed_gates(status: str, receipt: dict[str, Any] | None) -> list[str]:
    failed: list[str] = []

    def _add(name: str) -> None:
        if name and name not in failed:
            failed.append(name)

    if status != "completed":
        _add("status")

    if not isinstance(receipt, dict):
        return failed

    explicit = receipt.get("failed_gates")
    if isinstance(explicit, (list, tuple)):
        for gate in explicit:
            _add(str(gate))

    for gate in ("pytest", "ruff", "airlock"):
        if receipt.get(f"{gate}_passed") is False:
            _add(gate)
            continue
        gate_val = receipt.get(gate)
        if gate_val is False or (isinstance(gate_val, dict) and gate_val.get("passed") is False):
            _add(gate)

    gates_map = receipt.get("gates")
    if isinstance(gates_map, dict):
        for gate_name, gate_state in gates_map.items():
            if gate_state is False or (
                isinstance(gate_state, dict) and gate_state.get("passed") is False
            ):
                _add(str(gate_name))

    return failed


def _build_failure_scar(
    loser: Any,
    *,
    status: str,
    receipt: dict[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    loser_arm_id = str(_get_field(loser, "arm_id", "unknown"))
    error = _get_field(loser, "error")
    failed_gates = _extract_failed_gates(status, receipt)

    reason_parts: list[str] = []
    if failed_gates:
        reason_parts.append(f"failed gates: {', '.join(failed_gates)}")
    elif status != "completed":
        reason_parts.append(f"arm status={status}")

    if isinstance(receipt, dict):
        for key in ("reason", "failure_reason", "summary", "error"):
            val = receipt.get(key)
            if val:
                reason_parts.append(str(val))
                break

    if error:
        reason_parts.append(str(error))

    root_cause_summary = (
        "; ".join(reason_parts)
        if reason_parts
        else "Eliminated during S0 verification without detailed error."
    )
    summary = f"Arm {loser_arm_id} eliminated ({root_cause_summary})"

    details: dict[str, Any] = {
        "failed_gates": failed_gates,
        "root_cause_summary": root_cause_summary,
        "status": status,
    }
    if error is not None and str(error):
        details["error"] = str(error)

    return summary, details


def _build_runner_up_insight(
    winner: Any,
    loser: Any,
    *,
    adversarial_critique: dict[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    loser_arm_id = str(_get_field(loser, "arm_id", "unknown"))
    winner_arm_id = _get_field(winner, "arm_id")

    winner_insertions = _to_int(_get_field(winner, "insertions", 0))
    winner_deletions = _to_int(_get_field(winner, "deletions", 0))
    loser_insertions = _to_int(_get_field(loser, "insertions", 0))
    loser_deletions = _to_int(_get_field(loser, "deletions", 0))

    winner_net_loc = _to_int(
        _get_field(winner, "net_loc_delta"),
        default=winner_insertions - winner_deletions,
    )
    loser_net_loc = _to_int(
        _get_field(loser, "net_loc_delta"),
        default=loser_insertions - loser_deletions,
    )

    winner_churn = winner_insertions + winner_deletions
    loser_churn = loser_insertions + loser_deletions

    comparison_parts: list[str] = []
    if winner_arm_id is not None:
        if winner_net_loc < loser_net_loc:
            comparison_parts.append(
                f"winner had smaller net LOC delta ({winner_net_loc} vs {loser_net_loc})"
            )
        elif winner_net_loc > loser_net_loc:
            comparison_parts.append(
                f"runner-up had smaller net LOC delta ({loser_net_loc} vs {winner_net_loc})"
            )
        if winner_churn < loser_churn:
            comparison_parts.append(
                f"winner had lower diff churn ({winner_churn} vs {loser_churn})"
            )
        elif winner_churn > loser_churn:
            comparison_parts.append(
                f"runner-up had lower diff churn ({loser_churn} vs {winner_churn})"
            )

    critique_rationale: str | None = None
    reusable_insight: str | None = None
    if isinstance(adversarial_critique, dict):
        runner_up_map = adversarial_critique.get("runner_up_insights")
        if isinstance(runner_up_map, dict) and loser_arm_id in runner_up_map:
            raw_insight = runner_up_map[loser_arm_id]
            if isinstance(raw_insight, dict):
                reusable_insight = (
                    str(raw_insight.get("reusable_idea") or raw_insight.get("insight") or "")
                    or None
                )
                critique_rationale = (
                    str(raw_insight.get("rationale") or raw_insight.get("reason") or "")
                    or None
                )
            elif raw_insight is not None:
                reusable_insight = str(raw_insight)

        if critique_rationale is None:
            for key in ("rationale", "reason", "summary"):
                val = adversarial_critique.get(key)
                if val:
                    critique_rationale = str(val)
                    break

    metadata = _get_field(loser, "metadata")
    if reusable_insight is None and isinstance(metadata, dict):
        for key in ("reusable_insight", "reusable_pattern", "insight"):
            val = metadata.get(key)
            if val:
                reusable_insight = str(val)
                break

    comparison = (
        "; ".join(comparison_parts)
        if comparison_parts
        else "comparable diff size; winner preferred on overall tournament score"
    )

    summary_parts = [f"Runner-up {loser_arm_id} passed S0 ({comparison})"]
    if critique_rationale:
        summary_parts.append(f"critique: {critique_rationale}")
    if reusable_insight:
        summary_parts.append(f"reusable: {reusable_insight}")
    summary = "; ".join(summary_parts)

    details: dict[str, Any] = {
        "winner_net_loc_delta": winner_net_loc,
        "loser_net_loc_delta": loser_net_loc,
        "winner_churn": winner_churn,
        "loser_churn": loser_churn,
        "comparison": comparison,
    }
    if critique_rationale:
        details["critique_rationale"] = critique_rationale
    if reusable_insight:
        details["reusable_insight"] = reusable_insight

    return summary, details


def _resolve_safe_output_path(output_path: Path | str) -> Path:
    """Validate output_path containment before writing lesson artifacts.

    Relative paths must stay strictly inside ``.ops/`` with zero ``..`` traversal.
    Absolute paths (such as test ``tmp_path`` targets) are allowed only without ``..`` parts.
    """
    out_path = Path(output_path)
    if ".." in out_path.parts:
        raise ValueError(f"Unsafe lesson output path traversal rejected: {output_path!r}")
    if not out_path.is_absolute():
        if not out_path.parts or out_path.parts[0] != ".ops":
            raise ValueError(
                f"Relative lesson output path must stay inside .ops/: {output_path!r}"
            )
        ops_root = Path(".ops").resolve()
        resolved = out_path.resolve()
        if ops_root not in resolved.parents and resolved != ops_root:
            raise ValueError(
                f"Relative lesson output path escapes .ops/: {output_path!r}"
            )
    return out_path


def harvest_loser_lessons(
    winner: Any,
    losers: Sequence[Any],
    *,
    s0_receipts: dict[str, Any] | None = None,
    adversarial_critique: dict[str, Any] | None = None,
    output_path: Path | str = DEFAULT_LESSONS_PATH,
    tournament_id: str | None = None,
) -> list[dict[str, Any]]:
    """Harvest airlock-sanitized lessons from losing speculative arms and append JSONL."""
    resolved_tournament_id = tournament_id or f"tourn-{uuid.uuid4().hex[:12]}"
    timestamp_utc = datetime.now(timezone.utc).isoformat()
    winner_arm_id_raw = _get_field(winner, "arm_id")
    winner_arm_id = str(winner_arm_id_raw) if winner_arm_id_raw is not None else None

    records: list[dict[str, Any]] = []
    for loser in losers:
        loser_arm_id = str(_get_field(loser, "arm_id", "unknown"))
        model_family = str(_get_field(loser, "model_family", "unknown"))
        status = str(_get_field(loser, "status", "unknown"))
        offending_files = _extract_files_changed(loser)

        receipt = (s0_receipts or {}).get(loser_arm_id)
        receipt_dict = receipt if isinstance(receipt, dict) else None
        is_eliminated = (status != "completed") or (
            receipt_dict is not None and receipt_dict.get("s0_passed") is False
        )

        if is_eliminated:
            lesson_type = "failure_scar"
            summary, details = _build_failure_scar(
                loser,
                status=status,
                receipt=receipt_dict,
            )
        else:
            lesson_type = "runner_up_insight"
            summary, details = _build_runner_up_insight(
                winner,
                loser,
                adversarial_critique=adversarial_critique,
            )

        record: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "tournament_id": resolved_tournament_id,
            "timestamp_utc": timestamp_utc,
            "winner_arm_id": winner_arm_id,
            "loser_arm_id": loser_arm_id,
            "model_family": model_family,
            "lesson_type": lesson_type,
            "summary": summary,
            "details": details,
            "offending_files": offending_files,
        }
        records.append(_sanitize_obj(record))

    if records:
        out_path = _resolve_safe_output_path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("a", encoding="utf-8", newline="\n") as handle:
            for rec in records:
                handle.write(json.dumps(rec, ensure_ascii=True, allow_nan=False) + "\n")

    return records


def load_recent_lessons(
    path: Path | str = DEFAULT_LESSONS_PATH,
    limit: int = 20,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Load up to ``limit`` most recent valid JSONL dict records from ``path``.

    Non-finite JSON constants (``NaN``, ``Infinity``, ``-Infinity``) are always rejected.
    When ``strict=True``, malformed JSON lines or non-dict records raise ``ValueError``.
    """
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TypeError(f"limit must be an int (not bool): {limit!r}")
    if limit <= 0:
        return []

    target = Path(path)
    if not target.is_file():
        return []

    records: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped, parse_constant=_reject_non_finite_json_constant)
            except (json.JSONDecodeError, ValueError) as exc:
                if strict:
                    raise ValueError(f"Malformed lesson JSONL at line {line_no}: {exc}") from exc
                continue
            if not isinstance(parsed, dict):
                if strict:
                    raise ValueError(
                        f"Lesson JSONL at line {line_no} must be an object, got {type(parsed).__name__}"
                    )
                continue
            records.append(parsed)

    return records[-limit:]


__all__ = [
    "DEFAULT_LESSONS_PATH",
    "SCHEMA_VERSION",
    "harvest_loser_lessons",
    "load_recent_lessons",
    "sanitize_airlock_text",
]
