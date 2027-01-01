"""Deterministic telemetry schema normalizers for Discussion #9117 gaps.

Pure Python 3.10+ stdlib normalizers that cure `'unknown'` categorization gaps
across:
- ``.ops/runtime/friction_candidates.jsonl`` (friction categories)
- ``.ops/post_tool_use_telemetry.jsonl`` (tool status: ``ok`` / ``error`` / ``denied``)
- ``.ops/rsi/events.jsonl`` (RSI event types)
- ``.ops/bus_inbox/_rotation_journal.jsonl`` (rotation journal schema & valid shift handoff counts)

Never silently drops `'unknown'` or empty ``{}`` rows — every row is
deterministically classified or flagged with explicit schema fields.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

_UNKNOWN_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "",
        "unknown",
        "none",
        "null",
        "n/a",
        "na",
        "unset",
        "unspecified",
        "undefined",
        "-",
    }
)

_FRICTION_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "hook_guard_denial",
        (
            "hook",
            "guard",
            "denied",
            "denial",
            "blocked",
            "preinvocation",
            "l1-exec",
            "topology guard",
            "immutable rail",
            "policy_denied",
        ),
    ),
    (
        "lock_contention",
        (
            "lock",
            "contention",
            "flock",
            "mutex",
            "sqlite",
            "busy",
            "database is locked",
            "permissionerror",
        ),
    ),
    (
        "timeout_stall",
        (
            "timeout",
            "timed out",
            "deadline",
            "hung",
            "stall",
            "canary",
            "latency",
            "slow",
        ),
    ),
    (
        "shell_quoting_encoding",
        (
            "powershell",
            "pwsh",
            "quoting",
            "quote",
            "&&",
            "cp1252",
            "encoding",
            "crlf",
            "cmd.exe",
            "unicodeencodeerror",
            "unicodedecodeerror",
        ),
    ),
    (
        "worktree_git_hygiene",
        (
            "worktree",
            "git ",
            "branch",
            "merge conflict",
            "rebase",
            "detached",
            "dirty",
            "checkout",
        ),
    ),
    (
        "board_done_sync",
        (
            "done.json",
            "board",
            "drift",
            "gh_issue_updated",
            "in-review",
            "sub-issue",
            "issue sync",
        ),
    ),
    (
        "test_ci_failure",
        (
            "pytest",
            "ruff",
            "mypy",
            "lint",
            "assertionerror",
            "ci failure",
            "test_",
            "exit_code",
        ),
    ),
    (
        "import_dependency_error",
        (
            "importerror",
            "modulenotfounderror",
            "syntaxerror",
            "attributeerror",
            "typeerror",
            "keyerror",
            "nameerror",
        ),
    ),
    (
        "network_api_error",
        (
            "http ",
            "429",
            "500",
            "502",
            "503",
            "401",
            "403",
            "connection",
            "rate limit",
            "retry-after",
            "ssl",
        ),
    ),
    (
        "filesystem_io_error",
        (
            "filenotfounderror",
            "oserror",
            "ioerror",
            "enoent",
            "eacces",
            "no such file",
            "disk full",
        ),
    ),
)

_DENIED_STATUS_VALUES: frozenset[str] = frozenset(
    {
        "denied",
        "deny",
        "blocked",
        "block",
        "rejected",
        "reject",
        "forbidden",
        "guard_denied",
        "policy_denied",
        "disallowed",
    }
)

_ERROR_STATUS_VALUES: frozenset[str] = frozenset(
    {
        "error",
        "errored",
        "fail",
        "failed",
        "failure",
        "crash",
        "crashed",
        "exception",
        "timeout",
        "timed_out",
        "broken",
    }
)

_OK_STATUS_VALUES: frozenset[str] = frozenset(
    {
        "ok",
        "success",
        "succeeded",
        "pass",
        "passed",
        "allow",
        "allowed",
        "completed",
        "complete",
        "done",
    }
)

_DENIED_TEXT_MARKERS: tuple[str, ...] = (
    "denied",
    "blocked",
    "forbidden",
    "permission denied",
    "policy_denied",
    "guard_denied",
    "l1-exec",
    "immutable rail",
)

_ERROR_TEXT_MARKERS: tuple[str, ...] = (
    "traceback",
    "exception",
    "error:",
    "failed",
    "fatal",
    "timed out",
    "timeout",
    "crash",
)

_RSI_EVENT_TYPE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("scar_recorded", ("scar", "graveyard", "antibody")),
    ("friction_harvested", ("friction", "harvest", "candidate")),
    ("guard_denial", ("guard", "denied", "blocked", "preinvocation", "rail")),
    ("proposal_evaluated", ("proposal", "challenger", "shadow", "mutator", "verdict")),
    ("pr_lifecycle", ("pr_number", "pull_request", "merge", "in-review", "ci_receipt")),
    ("shift_rotation", ("rotation", "handoff", "compaction", "shift", "checkpoint")),
    ("organ_health_transition", ("organ", "degraded", "recovered", "healthy", "canary", "watchdog", "heartbeat")),
    ("telemetry_snapshot", ("metric", "telemetry", "snapshot", "summary", "audit", "ledger")),
)

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _slugify_token(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in _UNKNOWN_PLACEHOLDERS:
        return ""
    slug = _NON_ALNUM_RE.sub("_", raw).strip("_")
    if slug in _UNKNOWN_PLACEHOLDERS:
        return ""
    return slug


def _collect_text_blob(row: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    parts: list[str] = []
    for key in keys:
        val = row.get(key)
        if val is None:
            continue
        if isinstance(val, (list, tuple, set)):
            parts.extend(str(item) for item in val if item is not None)
        else:
            parts.append(str(val))
    return " ".join(parts).lower()


def classify_friction_category(row: Mapping[str, Any]) -> str:
    """Deterministically categorize a friction candidate row.

    Never returns ``'unknown'`` or an empty string.
    """
    if not isinstance(row, Mapping):
        return "runtime_unclassified_friction"

    explicit = _slugify_token(row.get("category"))
    if explicit:
        return explicit

    blob = _collect_text_blob(
        row,
        (
            "kind",
            "type",
            "event",
            "hook",
            "tool_name",
            "command_skeleton",
            "signature",
            "symptom",
            "title",
            "summary",
            "error",
            "reason",
            "message",
            "observed_evidence",
            "detail",
            "tags",
        ),
    )
    for category, keywords in _FRICTION_CATEGORY_RULES:
        if any(kw in blob for kw in keywords):
            return category

    if str(row.get("tool_name") or row.get("command_skeleton") or "").strip():
        return "tool_execution_friction"

    return "runtime_unclassified_friction"


def normalize_tool_telemetry_status(row: Mapping[str, Any]) -> str:
    """Normalize a post-tool-use telemetry row into ``'ok'``, ``'error'``, or ``'denied'``.

    Never returns ``'unknown'``.
    """
    if not isinstance(row, Mapping):
        return "error"

    for key in ("status", "outcome", "result", "verdict", "decision", "action"):
        raw = str(row.get(key) or "").strip().lower()
        if not raw or raw in _UNKNOWN_PLACEHOLDERS:
            continue
        if raw in _DENIED_STATUS_VALUES:
            return "denied"
        if raw in _ERROR_STATUS_VALUES:
            return "error"
        if raw in _OK_STATUS_VALUES:
            return "ok"

    for deny_flag in ("denied", "blocked", "guard_denied", "policy_denied"):
        if row.get(deny_flag) is True:
            return "denied"

    text_blob = _collect_text_blob(row, ("reason", "error", "message", "detail", "stderr", "guard_reason"))
    if any(marker in text_blob for marker in _DENIED_TEXT_MARKERS):
        return "denied"

    for ok_flag in ("ok", "success", "passed"):
        val = row.get(ok_flag)
        if val is False:
            return "error"

    for code_key in ("exit_code", "returncode", "return_code"):
        code = row.get(code_key)
        if isinstance(code, int) and not isinstance(code, bool) and code != 0:
            return "error"

    for err_key in ("error", "exception", "traceback"):
        err_val = row.get(err_key)
        if isinstance(err_val, str) and err_val.strip() and err_val.strip().lower() not in _UNKNOWN_PLACEHOLDERS:
            return "error"

    if any(marker in text_blob for marker in _ERROR_TEXT_MARKERS):
        return "error"

    return "ok"


def classify_rsi_event_type(row: Mapping[str, Any]) -> str:
    """Deterministically classify an RSI event row into a real non-``'unknown'`` type."""
    if not isinstance(row, Mapping):
        return "rsi_general_event"

    for key in ("type", "event_type", "event", "kind"):
        explicit = _slugify_token(row.get(key))
        if explicit:
            return explicit

    key_blob = " ".join(str(k) for k in row).lower()
    text_blob = _collect_text_blob(
        row,
        (
            "action",
            "phase",
            "stage",
            "status",
            "outcome",
            "reason",
            "message",
            "summary",
            "title",
            "organ",
            "detail",
        ),
    )
    combined = f"{key_blob} {text_blob}"
    for event_type, keywords in _RSI_EVENT_TYPE_RULES:
        if any(kw in combined for kw in keywords):
            return event_type

    return "rsi_general_event"


def _extract_non_empty_str(row: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = row.get(key)
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and cleaned.lower() not in _UNKNOWN_PLACEHOLDERS:
                return cleaned
    return ""


def normalize_rotation_journal_entry(
    row: Mapping[str, Any],
    *,
    default_timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Flag and normalize a rotation journal record into canonical schema fields.

    Canonical fields: ``from_cid``, ``to_cid``, ``level``, ``slot``, ``reason``,
    ``timestamp_utc``, plus diagnostic flags ``is_empty_placeholder`` and
    ``is_valid_handoff``.
    """
    raw_map = dict(row) if isinstance(row, Mapping) else {}
    is_empty = len(raw_map) == 0

    from_cid = _extract_non_empty_str(raw_map, ("from_cid", "source_cid", "parent_cid", "old_cid", "cid"))
    to_cid = _extract_non_empty_str(raw_map, ("to_cid", "target_cid", "child_cid", "new_cid", "next_cid"))
    level = _extract_non_empty_str(raw_map, ("level", "tier"))
    slot = _extract_non_empty_str(raw_map, ("slot", "role", "lane"))
    reason = _extract_non_empty_str(raw_map, ("reason", "trigger", "cause"))
    timestamp_utc = _extract_non_empty_str(
        raw_map,
        ("timestamp_utc", "utc", "timestamp", "ts", "recorded_at"),
    )

    is_valid_handoff = bool(from_cid and to_cid and from_cid != to_cid)
    fallback_ts = default_timestamp_utc or datetime.now(timezone.utc).isoformat()

    return {
        "from_cid": from_cid or "missing_from_cid",
        "to_cid": to_cid or "missing_to_cid",
        "level": level or "unknown_level",
        "slot": slot or "unassigned_slot",
        "reason": reason or ("empty_rotation_record" if is_empty else "unspecified_rotation_reason"),
        "timestamp_utc": timestamp_utc or fallback_ts,
        "is_empty_placeholder": is_empty,
        "is_valid_handoff": is_valid_handoff,
    }


def count_valid_shift_handoffs(rows: Sequence[Mapping[str, Any]]) -> int:
    """Return the exact count of valid shift handoffs in rotation journal rows."""
    count = 0
    for row in rows:
        normalized = normalize_rotation_journal_entry(row)
        if normalized["is_valid_handoff"]:
            count += 1
    return count


def normalize_friction_candidate(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of a friction candidate row with a deterministic non-unknown ``category``."""
    out = dict(row) if isinstance(row, Mapping) else {}
    out["category"] = classify_friction_category(out)
    return out


def normalize_tool_telemetry_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of a tool telemetry row with normalized ``status`` in ``{ok, error, denied}``."""
    out = dict(row) if isinstance(row, Mapping) else {}
    out["status"] = normalize_tool_telemetry_status(out)
    return out


def normalize_rsi_event(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of an RSI event row with a deterministic non-unknown ``type``."""
    out = dict(row) if isinstance(row, Mapping) else {}
    out["type"] = classify_rsi_event_type(out)
    return out


__all__ = [
    "classify_friction_category",
    "classify_rsi_event_type",
    "count_valid_shift_handoffs",
    "normalize_friction_candidate",
    "normalize_rotation_journal_entry",
    "normalize_rsi_event",
    "normalize_tool_telemetry_row",
    "normalize_tool_telemetry_status",
]
