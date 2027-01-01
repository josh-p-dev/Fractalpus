"""Cross-repo living-memory SHA-384 index freshness & orphan-entry verifier (HB-1 #9235).

Pure Python 3.10+ standard-library verifier that computes canonical SHA-384
digests for living-memory records and compares indexed digests against live
source records. Fails closed (``fresh=False``) on any stale digest, orphan
index entry, or missing live record.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

DIGEST_ALGORITHM: str = "sha384"
_HEX_SHA384_RE: re.Pattern[str] = re.compile(r"^[0-9a-f]{96}$")
_ID_KEYS: tuple[str, ...] = ("issue_id", "id", "record_id")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_record_id(value: Any) -> str:
    """Normalize a record identifier via ``.strip().lstrip('#').lower()``."""
    if value is None:
        return ""
    return str(value).strip().lstrip("#").strip().lower()


def _is_sha384_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX_SHA384_RE.fullmatch(value.strip().lower()))


def compute_record_sha384(record: Any) -> str:
    """Compute a canonical SHA-384 hex digest for a living-memory record.

    Handles objects exposing ``to_dict()`` (e.g. :class:`LivingMemoryDocument`),
    mappings, ``str``, and ``bytes``. Dict/mapping payloads are serialized with
    canonical JSON (``sort_keys=True, separators=(",", ":"), ensure_ascii=False``).
    """
    if isinstance(record, bytes):
        raw_bytes = record
    elif isinstance(record, str):
        raw_bytes = record.encode("utf-8")
    elif hasattr(record, "to_dict") and callable(record.to_dict):
        payload = record.to_dict()
        raw_bytes = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    elif isinstance(record, Mapping):
        raw_bytes = json.dumps(
            dict(record),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    else:
        raw_bytes = json.dumps(
            record,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
    return hashlib.sha384(raw_bytes).hexdigest()


def _extract_record_id(record: Any) -> str:
    for key in _ID_KEYS:
        if isinstance(record, Mapping):
            val = record.get(key)
        else:
            val = getattr(record, key, None)
        norm = normalize_record_id(val)
        if norm:
            return norm
    raise ValueError(
        f"Cannot extract record id from {type(record).__name__}; expected one of {_ID_KEYS}"
    )


def _coerce_digest_map(
    records: Mapping[Any, Any] | Iterable[Any],
) -> dict[str, str]:
    result: dict[str, str] = {}
    if isinstance(records, Mapping):
        for raw_id, value in records.items():
            norm_id = normalize_record_id(raw_id)
            if not norm_id:
                raise ValueError(f"Empty record id in mapping: {raw_id!r}")
            if _is_sha384_hex(value):
                result[norm_id] = value.strip().lower()
            else:
                result[norm_id] = compute_record_sha384(value)
        return result

    for record in records:
        norm_id = _extract_record_id(record)
        result[norm_id] = compute_record_sha384(record)
    return result


@dataclass(frozen=True)
class IndexFreshnessReceipt:
    """Immutable receipt describing living-memory index freshness verification."""

    fresh: bool
    checked_count: int
    stale_ids: tuple[str, ...]
    orphan_ids: tuple[str, ...]
    missing_ids: tuple[str, ...]
    checked_at: str
    digest_algorithm: str = DIGEST_ALGORITHM

    def to_dict(self) -> dict[str, Any]:
        return {
            "fresh": self.fresh,
            "checked_count": self.checked_count,
            "stale_ids": list(self.stale_ids),
            "orphan_ids": list(self.orphan_ids),
            "missing_ids": list(self.missing_ids),
            "checked_at": self.checked_at,
            "digest_algorithm": self.digest_algorithm,
        }


def verify_memory_index_freshness(
    indexed_records: Mapping[Any, Any] | Iterable[Any],
    live_records: Mapping[Any, Any] | Iterable[Any],
    *,
    checked_at: str | None = None,
) -> IndexFreshnessReceipt:
    """Compare indexed SHA-384 digests against live source records.

    Reports sorted ``stale_ids`` (digest mismatch), ``orphan_ids`` (present in
    the index but absent from live records), and ``missing_ids`` (present in
    live records but absent from the index). Fails closed (``fresh=False``) on
    any drift.
    """
    indexed_map = _coerce_digest_map(indexed_records)
    live_map = _coerce_digest_map(live_records)

    indexed_keys = set(indexed_map)
    live_keys = set(live_map)

    orphan_ids = tuple(sorted(indexed_keys - live_keys))
    missing_ids = tuple(sorted(live_keys - indexed_keys))
    stale_ids = tuple(
        sorted(
            record_id
            for record_id in (indexed_keys & live_keys)
            if indexed_map[record_id] != live_map[record_id]
        )
    )
    checked_count = len(indexed_keys | live_keys)
    fresh = not (stale_ids or orphan_ids or missing_ids)
    timestamp = checked_at if checked_at is not None else _utc_now_iso()

    return IndexFreshnessReceipt(
        fresh=fresh,
        checked_count=checked_count,
        stale_ids=stale_ids,
        orphan_ids=orphan_ids,
        missing_ids=missing_ids,
        checked_at=timestamp,
        digest_algorithm=DIGEST_ALGORITHM,
    )


__all__ = [
    "DIGEST_ALGORITHM",
    "IndexFreshnessReceipt",
    "compute_record_sha384",
    "normalize_record_id",
    "verify_memory_index_freshness",
]
