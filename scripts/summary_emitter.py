"""Compact single-line JSON summary emitter for CLI ``--summary`` flags.

Provides zero-dependency helpers that serialize arbitrary payloads into
deterministic, single-line UTF-8 JSON bounded strictly below 2048 bytes by
default (``MAX_SUMMARY_BYTES = 2047``). When a serialized payload exceeds the
byte budget, it is deterministically truncated while remaining valid JSON and
marking ``"truncated": true``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from enum import Enum
import json
from pathlib import Path
import sys
from typing import Any, TextIO

MAX_SUMMARY_BYTES = 2047
_COMPACT_SEPARATORS = (",", ":")
_ELLIPSIS = "..."


def _default_serializer(obj: Any) -> Any:
    """Convert common non-JSON stdlib types deterministically."""
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, (set, frozenset)):
        return sorted(obj, key=lambda item: str(item))
    return str(obj)


def _dumps(payload: Any, *, sort_keys: bool) -> str:
    """Serialize *payload* as compact, single-line UTF-8 JSON."""
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=_COMPACT_SEPARATORS,
        sort_keys=sort_keys,
        default=_default_serializer,
    )


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_str(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    if limit <= len(_ELLIPSIS):
        return value[:limit]
    return value[: limit - len(_ELLIPSIS)] + _ELLIPSIS


def _shrink_value(value: Any, *, str_limit: int, list_limit: int) -> Any:
    """Recursively shrink strings and sequences for deterministic truncation."""
    if isinstance(value, str):
        return _truncate_str(value, str_limit)
    if isinstance(value, Mapping):
        return {
            str(k): _shrink_value(v, str_limit=str_limit, list_limit=list_limit)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            _shrink_value(item, str_limit=str_limit, list_limit=list_limit)
            for item in value[:list_limit]
        ]
    if isinstance(value, tuple):
        return [
            _shrink_value(item, str_limit=str_limit, list_limit=list_limit)
            for item in value[:list_limit]
        ]
    return value


def _truncate_payload(
    payload: Any,
    *,
    max_bytes: int,
    sort_keys: bool,
    original_bytes: int,
) -> str:
    """Deterministically truncate *payload* to fit within *max_bytes*."""
    # First pass: normalize via JSON round-trip so custom types are concrete.
    normalized = json.loads(_dumps(payload, sort_keys=sort_keys))

    for str_limit, list_limit in (
        (256, 32),
        (128, 16),
        (64, 8),
        (32, 4),
        (16, 2),
        (8, 1),
        (4, 0),
    ):
        if isinstance(normalized, Mapping):
            candidate_obj: Any = _shrink_value(
                normalized, str_limit=str_limit, list_limit=list_limit
            )
            candidate_obj["truncated"] = True
        else:
            candidate_obj = {
                "truncated": True,
                "original_bytes": original_bytes,
                "preview": _shrink_value(
                    normalized, str_limit=str_limit, list_limit=list_limit
                ),
            }
        candidate = _dumps(candidate_obj, sort_keys=sort_keys)
        if _utf8_len(candidate) <= max_bytes:
            return candidate

    # Fallback: minimal metadata object.
    minimal_candidates: list[dict[str, Any]] = [
        {
            "truncated": True,
            "original_bytes": original_bytes,
            "keys": sorted(str(k) for k in normalized.keys())[:8],
        }
        if isinstance(normalized, Mapping)
        else {"truncated": True, "original_bytes": original_bytes},
        {"truncated": True, "original_bytes": original_bytes},
        {"truncated": True},
    ]
    for obj in minimal_candidates:
        candidate = _dumps(obj, sort_keys=sort_keys)
        if _utf8_len(candidate) <= max_bytes:
            return candidate

    # Extreme case where max_bytes is smaller than '{"truncated":true}'.
    return _dumps({}, sort_keys=sort_keys)


def format_summary(
    payload: Mapping[str, Any] | Any,
    *,
    max_bytes: int = MAX_SUMMARY_BYTES,
    sort_keys: bool = True,
) -> str:
    """Format *payload* as compact, single-line JSON within *max_bytes* UTF-8 bytes.

    Args:
        payload: JSON-serializable mapping or value. Common stdlib types
            (``Path``, ``Enum``, ``datetime``/``date``, ``set``/``frozenset``)
            are converted deterministically.
        max_bytes: Maximum UTF-8 byte length of the returned string. Defaults
            to ``MAX_SUMMARY_BYTES`` (2047, strictly ``< 2048``).
        sort_keys: Whether to emit mapping keys in deterministic sorted order.

    Returns:
        A single-line valid JSON string with no unescaped newlines.
    """
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")

    serialized = _dumps(payload, sort_keys=sort_keys)
    original_bytes = _utf8_len(serialized)
    if original_bytes <= max_bytes:
        return serialized

    return _truncate_payload(
        payload,
        max_bytes=max_bytes,
        sort_keys=sort_keys,
        original_bytes=original_bytes,
    )


def emit_summary(
    payload: Mapping[str, Any] | Any,
    *,
    stream: TextIO | None = None,
    max_bytes: int = MAX_SUMMARY_BYTES,
    sort_keys: bool = True,
) -> str:
    """Format *payload* and write a single JSON line to *stream*.

    Args:
        payload: JSON-serializable mapping or value.
        stream: Output text stream. Defaults to ``sys.stdout``.
        max_bytes: Maximum UTF-8 byte length of the emitted JSON line (excluding
            the trailing newline). Defaults to ``MAX_SUMMARY_BYTES`` (2047).
        sort_keys: Whether to emit mapping keys in deterministic sorted order.

    Returns:
        The emitted single-line JSON string (without trailing newline).
    """
    line = format_summary(payload, max_bytes=max_bytes, sort_keys=sort_keys)
    target = sys.stdout if stream is None else stream
    target.write(line + "\n")
    flush = getattr(target, "flush", None)
    if callable(flush):
        flush()
    return line


__all__ = [
    "MAX_SUMMARY_BYTES",
    "emit_summary",
    "format_summary",
]
