"""Deterministic RSI harvest deduplication and SHA-384 evidence verifier.

Pure Python 3.10+ stdlib verifier that computes canonical SHA-384 digests over
harvest records and wave snapshots, detects duplicate records, flags missing /
malformed / tampered digests, and reports out-of-order record sequences.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_DIGEST_FIELD = "evidence_sha384"
DEFAULT_SORT_KEY = "ts_utc"
DEFAULT_TIE_BREAKER = "snapshot_id"
DEFAULT_IDENTITY_KEYS: tuple[str, ...] = (
    "snapshot_id",
    "scar_id",
    "id",
    "receipt_digest",
)
_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize *payload* to canonical UTF-8 JSON bytes.

    Uses sorted keys, compact separators, ``ensure_ascii=False``, and
    ``allow_nan=False`` so non-finite floats fail fast.
    """
    text = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return text.encode("utf-8")


def sha384_canonical_json(payload: Any) -> str:
    """Return the lowercase 96-char SHA-384 hex digest of canonical JSON."""
    return hashlib.sha384(canonical_json_bytes(payload)).hexdigest()


def format_sha384_digest(hex_digest: str) -> str:
    """Format a validated 96-char hex digest as ``sha384:<hex>``."""
    norm = hex_digest.strip().lower()
    norm = norm.removeprefix("sha384:")
    if not _SHA384_HEX_RE.match(norm):
        raise ValueError(f"invalid_sha384_hex: {hex_digest!r}")
    return f"sha384:{norm}"


def _parse_sha384_digest(raw: Any) -> tuple[str | None, str]:
    """Return ``(normalized_hex_or_none, status)`` for a raw digest field."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, "missing"
    if not isinstance(raw, str):
        return None, "malformed"
    text = raw.strip().lower()
    text = text.removeprefix("sha384:")
    if not _SHA384_HEX_RE.match(text):
        return None, "malformed"
    return text, "ok"


def is_valid_sha384_digest(raw: Any) -> bool:
    """Return True if *raw* is a valid ``sha384:<96-hex>`` or bare 96-hex string."""
    _, status = _parse_sha384_digest(raw)
    return status == "ok"


def compute_record_digest(
    record: Mapping[str, Any],
    *,
    exclude_fields: tuple[str, ...] = (DEFAULT_DIGEST_FIELD,),
) -> str:
    """Compute canonical ``sha384:<hex>`` digest for a single harvest record."""
    excluded = set(exclude_fields)
    body = {k: v for k, v in record.items() if k not in excluded}
    return f"sha384:{sha384_canonical_json(body)}"


def verify_record_digest(
    record: Mapping[str, Any],
    *,
    digest_field: str = DEFAULT_DIGEST_FIELD,
    exclude_fields: tuple[str, ...] | None = None,
    index: int | None = None,
) -> dict[str, Any]:
    """Verify the SHA-384 digest stored on *record*."""
    eff_exclude = (digest_field,) if exclude_fields is None else exclude_fields
    expected_full = compute_record_digest(record, exclude_fields=eff_exclude)
    expected_hex = expected_full[7:]

    raw_actual = record.get(digest_field)
    actual_hex, parse_status = _parse_sha384_digest(raw_actual)
    if parse_status != "ok":
        status = parse_status
        ok = False
    elif actual_hex != expected_hex:
        status = "mismatch"
        ok = False
    else:
        status = "ok"
        ok = True

    result: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "digest_field": digest_field,
        "expected_digest": expected_full,
        "actual_digest": f"sha384:{actual_hex}" if actual_hex is not None else raw_actual,
    }
    if index is not None:
        result["index"] = index
    return result


def _extract_record_identity(
    record: Mapping[str, Any],
    identity_keys: tuple[str, ...],
) -> tuple[str, str]:
    """Return ``(kind, key)`` identifying *record* for deduplication."""
    for key in identity_keys:
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return key, val.strip()
    return "canonical_sha384", compute_record_digest(record)


def detect_duplicate_records(
    records: Sequence[Mapping[str, Any]],
    *,
    identity_keys: tuple[str, ...] = DEFAULT_IDENTITY_KEYS,
    digest_field: str = DEFAULT_DIGEST_FIELD,
) -> list[dict[str, Any]]:
    """Detect duplicate harvest records by identity key or canonical SHA-384 digest."""
    seen_identity: dict[tuple[str, str], int] = {}
    seen_digest: dict[str, int] = {}
    duplicates: list[dict[str, Any]] = []

    for idx, rec in enumerate(records):
        id_kind, id_val = _extract_record_identity(rec, identity_keys)
        digest = compute_record_digest(rec, exclude_fields=(digest_field,))

        first_id_idx = seen_identity.get((id_kind, id_val))
        first_digest_idx = seen_digest.get(digest)

        if first_id_idx is not None:
            duplicates.append(
                {
                    "index": idx,
                    "first_index": first_id_idx,
                    "reason": f"duplicate_{id_kind}",
                    "identity": id_val,
                    "digest": digest,
                }
            )
            continue

        if first_digest_idx is not None:
            duplicates.append(
                {
                    "index": idx,
                    "first_index": first_digest_idx,
                    "reason": "duplicate_canonical_sha384",
                    "identity": id_val,
                    "digest": digest,
                }
            )
            continue

        seen_identity[(id_kind, id_val)] = idx
        seen_digest[digest] = idx

    return duplicates


def _sort_tuple(
    record: Mapping[str, Any],
    *,
    sort_key: str,
    tie_breaker: str,
) -> tuple[str, str]:
    primary = str(record.get(sort_key) or "").strip()
    secondary = str(record.get(tie_breaker) or "").strip()
    return primary, secondary


def detect_ordering_violations(
    records: Sequence[Mapping[str, Any]],
    *,
    sort_key: str = DEFAULT_SORT_KEY,
    tie_breaker: str = DEFAULT_TIE_BREAKER,
) -> list[dict[str, Any]]:
    """Detect out-of-order consecutive pairs by ``(sort_key, tie_breaker)``."""
    violations: list[dict[str, Any]] = []
    prev_tuple: tuple[str, str] | None = None
    for idx, rec in enumerate(records):
        cur_tuple = _sort_tuple(rec, sort_key=sort_key, tie_breaker=tie_breaker)
        if prev_tuple is not None and cur_tuple < prev_tuple:
            violations.append(
                {
                    "index": idx,
                    "previous_index": idx - 1,
                    "sort_key": sort_key,
                    "tie_breaker": tie_breaker,
                    "previous_key": list(prev_tuple),
                    "current_key": list(cur_tuple),
                }
            )
        prev_tuple = cur_tuple
    return violations


def compute_stream_sha384(
    records: Sequence[Mapping[str, Any]],
    *,
    digest_field: str = DEFAULT_DIGEST_FIELD,
) -> str:
    """Compute a deterministic SHA-384 digest over an ordered sequence of records."""
    per_record = [
        compute_record_digest(rec, exclude_fields=(digest_field,)) for rec in records
    ]
    return f"sha384:{sha384_canonical_json(per_record)}"


def verify_harvest_evidence(
    records: Sequence[Mapping[str, Any]],
    *,
    digest_field: str = DEFAULT_DIGEST_FIELD,
    sort_key: str = DEFAULT_SORT_KEY,
    tie_breaker: str = DEFAULT_TIE_BREAKER,
    identity_keys: tuple[str, ...] = DEFAULT_IDENTITY_KEYS,
    require_digests: bool = True,
) -> dict[str, Any]:
    """Run full deduplication, SHA-384 digest, and ordering verification."""
    duplicates = detect_duplicate_records(
        records,
        identity_keys=identity_keys,
        digest_field=digest_field,
    )
    ordering_violations = detect_ordering_violations(
        records,
        sort_key=sort_key,
        tie_breaker=tie_breaker,
    )

    digest_issues: list[dict[str, Any]] = []
    if require_digests:
        for idx, rec in enumerate(records):
            check = verify_record_digest(
                rec,
                digest_field=digest_field,
                index=idx,
            )
            if not check["ok"]:
                digest_issues.append(check)

    stream_sha384 = compute_stream_sha384(records, digest_field=digest_field)
    ok = (
        len(duplicates) == 0
        and len(digest_issues) == 0
        and len(ordering_violations) == 0
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "total_records": len(records),
        "unique_records": len(records) - len(duplicates),
        "duplicate_count": len(duplicates),
        "duplicates": duplicates,
        "digest_issue_count": len(digest_issues),
        "digest_issues": digest_issues,
        "ordering_violation_count": len(ordering_violations),
        "ordering_violations": ordering_violations,
        "stream_sha384": stream_sha384,
        "checked_utc": _utc_now_iso(),
    }


__all__ = [
    "DEFAULT_DIGEST_FIELD",
    "DEFAULT_IDENTITY_KEYS",
    "DEFAULT_SORT_KEY",
    "DEFAULT_TIE_BREAKER",
    "SCHEMA_VERSION",
    "canonical_json_bytes",
    "compute_record_digest",
    "compute_stream_sha384",
    "detect_duplicate_records",
    "detect_ordering_violations",
    "format_sha384_digest",
    "is_valid_sha384_digest",
    "sha384_canonical_json",
    "verify_harvest_evidence",
    "verify_record_digest",
]
