"""Deterministic RSI scar-pattern deduplication, TTL decay, and syntax verifier.

Pure Python 3.10+ stdlib verifier that:
1. Computes canonical deduplication keys over scar-pattern records (normalizing
   ``kind``, ``language``, whitespace/case in ``pattern_or_ast_predicate``, and
   sorted normalized ``affected_globs``).
2. Enforces ``Reason+Expiry`` TTL metadata using aware UTC ISO-8601 timestamps.
3. Validates pattern syntax and AST predicates by reusing
   ``scar_pattern_cell._invalid_pattern``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fractalpus.rsi.scar_pattern_cell import _globs, _invalid_pattern

SCHEMA_VERSION = "1.0"
EXPIRY_KEYS: tuple[str, ...] = ("expiry", "expires_at", "expiry_utc")
_WS_RE = re.compile(r"\s+")


def _utc_now_iso(now: datetime | None = None) -> str:
    dt = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _extract_scar_id(record: Any) -> str:
    for key in ("scar_id", "id"):
        raw = _get_field(record, key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def _extract_globs(record: Any, *, repo_root: Path | None = None) -> list[str]:
    if isinstance(record, Mapping):
        return _globs(record, repo_root=repo_root)
    raw = _get_field(record, "affected_globs") or _get_field(record, "affected_paths") or []
    return _globs({"affected_globs": raw}, repo_root=repo_root)


def canonical_scar_pattern_key(
    rule_or_mapping: Any,
    *,
    repo_root: Path | None = None,
) -> str:
    """Return a deterministic canonical deduplication key for a scar pattern."""
    kind = str(_get_field(rule_or_mapping, "kind", "") or "").strip().lower()
    language = str(_get_field(rule_or_mapping, "language", "") or "").strip().lower()
    raw_pattern = str(
        _get_field(rule_or_mapping, "pattern_or_ast_predicate", "") or ""
    )
    pattern = _WS_RE.sub(" ", raw_pattern).strip().lower()
    globs = _extract_globs(rule_or_mapping, repo_root=repo_root)
    payload = {
        "affected_globs": globs,
        "kind": kind,
        "language": language,
        "pattern_or_ast_predicate": pattern,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def detect_duplicate_scar_patterns(
    records: Sequence[Any],
    *,
    repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Detect duplicate scar patterns by canonical key."""
    seen: dict[str, int] = {}
    duplicates: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        key = canonical_scar_pattern_key(rec, repo_root=repo_root)
        first_idx = seen.get(key)
        if first_idx is not None:
            duplicates.append(
                {
                    "index": idx,
                    "first_index": first_idx,
                    "canonical_key": key,
                    "scar_id": _extract_scar_id(rec),
                    "reason": "duplicate_canonical_pattern",
                }
            )
            continue
        seen[key] = idx
    return duplicates


def parse_utc_timestamp(raw: Any) -> datetime | None:
    """Parse an aware ISO-8601 timestamp or aware ``datetime`` into UTC.

    Returns ``None`` for missing, malformed, or naive timestamps.
    """
    if isinstance(raw, datetime):
        if raw.tzinfo is None or raw.utcoffset() is None:
            return None
        return raw.astimezone(timezone.utc)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _extract_expiry_raw(record: Any) -> tuple[str | None, Any]:
    for key in EXPIRY_KEYS:
        val = _get_field(record, key)
        if val is not None:
            return key, val
    return None, None


def check_reason_expiry(
    record: Any,
    *,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Validate ``Reason+Expiry`` metadata and TTL decay for a single scar record."""
    if now is None:
        now_dt = datetime.now(timezone.utc)
    else:
        parsed_now = parse_utc_timestamp(now)
        if parsed_now is None:
            raise ValueError(f"invalid_now_timestamp: {now!r}")
        now_dt = parsed_now

    raw_reason = _get_field(record, "reason")
    reason_text = raw_reason.strip() if isinstance(raw_reason, str) else ""
    reason_ok = bool(reason_text)

    expiry_key, raw_expiry = _extract_expiry_raw(record)
    expiry_dt = parse_utc_timestamp(raw_expiry)
    expiry_ok = expiry_dt is not None
    expired = bool(expiry_dt is not None and expiry_dt <= now_dt)

    issues: list[str] = []
    if not reason_ok:
        issues.append("missing_or_blank_reason")
    if expiry_key is None or (isinstance(raw_expiry, str) and not raw_expiry.strip()):
        issues.append("missing_expiry")
    elif not expiry_ok:
        issues.append("invalid_or_naive_expiry")
    elif expired:
        issues.append("expired_scar")

    ok = reason_ok and expiry_ok and not expired
    return {
        "ok": ok,
        "status": "ok" if ok else issues[0],
        "scar_id": _extract_scar_id(record),
        "reason_ok": reason_ok,
        "expiry_ok": expiry_ok,
        "expired": expired,
        "expiry_key": expiry_key,
        "expiry_utc": _utc_now_iso(expiry_dt) if expiry_dt is not None else None,
        "issues": issues,
    }


def detect_ttl_violations(
    records: Sequence[Any],
    *,
    now: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Return TTL / ``Reason+Expiry`` violations across *records*."""
    if now is None:
        now_dt = datetime.now(timezone.utc)
    else:
        parsed_now = parse_utc_timestamp(now)
        if parsed_now is None:
            raise ValueError(f"invalid_now_timestamp: {now!r}")
        now_dt = parsed_now

    violations: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        check = check_reason_expiry(rec, now=now_dt)
        if not check["ok"]:
            check["index"] = idx
            violations.append(check)
    return violations


def validate_scar_pattern(
    record: Any,
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Validate scar pattern syntax and AST predicate integrity."""
    kind = str(_get_field(record, "kind", "") or "").strip()
    language = str(_get_field(record, "language", "") or "").strip()
    severity = str(_get_field(record, "severity", "") or "").strip()
    pattern = str(_get_field(record, "pattern_or_ast_predicate", "") or "")
    globs = _extract_globs(record, repo_root=repo_root)

    adapter = SimpleNamespace(
        kind=kind,
        language=language,
        severity=severity,
        pattern_or_ast_predicate=pattern,
        affected_globs=globs,
    )
    error = _invalid_pattern(adapter)
    return {
        "ok": error == "",
        "error": error,
        "scar_id": _extract_scar_id(record),
        "kind": kind,
        "language": language,
        "severity": severity,
        "pattern_or_ast_predicate": pattern,
        "affected_globs": globs,
    }


def detect_pattern_issues(
    records: Sequence[Any],
    *,
    repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Return pattern syntax and AST predicate integrity issues across *records*."""
    issues: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        check = validate_scar_pattern(rec, repo_root=repo_root)
        if not check["ok"]:
            check["index"] = idx
            issues.append(check)
    return issues


def verify_scar_pattern_integrity(
    records: Sequence[Any],
    *,
    now: datetime | str | None = None,
    repo_root: Path | None = None,
    require_reason_expiry: bool = True,
) -> dict[str, Any]:
    """Run full deduplication, TTL decay, and pattern integrity verification."""
    if now is None:
        now_dt = datetime.now(timezone.utc)
    else:
        parsed_now = parse_utc_timestamp(now)
        if parsed_now is None:
            raise ValueError(f"invalid_now_timestamp: {now!r}")
        now_dt = parsed_now

    duplicates = detect_duplicate_scar_patterns(records, repo_root=repo_root)
    ttl_violations = (
        detect_ttl_violations(records, now=now_dt) if require_reason_expiry else []
    )
    pattern_issues = detect_pattern_issues(records, repo_root=repo_root)

    ok = (
        len(duplicates) == 0
        and len(ttl_violations) == 0
        and len(pattern_issues) == 0
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "total_records": len(records),
        "unique_records": len(records) - len(duplicates),
        "duplicate_count": len(duplicates),
        "duplicates": duplicates,
        "ttl_violation_count": len(ttl_violations),
        "ttl_violations": ttl_violations,
        "pattern_issue_count": len(pattern_issues),
        "pattern_issues": pattern_issues,
        "checked_utc": _utc_now_iso(now_dt),
    }


__all__ = [
    "EXPIRY_KEYS",
    "SCHEMA_VERSION",
    "canonical_scar_pattern_key",
    "check_reason_expiry",
    "detect_duplicate_scar_patterns",
    "detect_pattern_issues",
    "detect_ttl_violations",
    "parse_utc_timestamp",
    "validate_scar_pattern",
    "verify_scar_pattern_integrity",
]
