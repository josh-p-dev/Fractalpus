"""Deterministic RSI causal-chain collector integrity verifier.

Pure Python 3.10+ stdlib verifier that validates canonical SHA-384 evidence
digests on causal-chain records, detects broken/dangling ``parent_id`` links,
and detects self-cycles, 2-node cycles, and multi-node cycles deterministically.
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
DEFAULT_PARENT_KEY = "parent_id"
DEFAULT_ID_KEYS: tuple[str, ...] = (
    "evidence_id",
    "scar_id",
    "id",
)
_SHA384_HEX_LEN = len(hashlib.sha384(b"").hexdigest())
_SHA384_HEX_RE = re.compile(rf"^[0-9a-f]{{{_SHA384_HEX_LEN}}}$")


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
    """Return the lowercase SHA-384 hex digest of canonical JSON."""
    return hashlib.sha384(canonical_json_bytes(payload)).hexdigest()


def format_sha384_digest(hex_digest: str) -> str:
    """Format a validated SHA-384 hex digest as ``sha384:<hex>``."""
    norm = hex_digest.strip().lower().removeprefix("sha384:")
    if not _SHA384_HEX_RE.match(norm):
        raise ValueError(f"invalid_sha384_hex: {hex_digest!r}")
    return f"sha384:{norm}"


def _parse_sha384_digest(raw: Any) -> tuple[str | None, str]:
    """Return ``(normalized_hex_or_none, status)`` for a raw digest field."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, "missing"
    if not isinstance(raw, str):
        return None, "malformed"
    text = raw.strip().lower().removeprefix("sha384:")
    if not _SHA384_HEX_RE.match(text):
        return None, "malformed"
    return text, "ok"


def is_valid_sha384_digest(raw: Any) -> bool:
    """Return True if *raw* is a valid ``sha384:<hex>`` or bare SHA-384 hex string."""
    _, status = _parse_sha384_digest(raw)
    return status == "ok"


def compute_evidence_digest(
    record: Mapping[str, Any],
    *,
    exclude_fields: tuple[str, ...] = (DEFAULT_DIGEST_FIELD,),
) -> str:
    """Compute canonical ``sha384:<hex>`` digest for a single causal-chain record."""
    excluded = set(exclude_fields)
    body = {k: v for k, v in record.items() if k not in excluded}
    return f"sha384:{sha384_canonical_json(body)}"


def verify_evidence_digest(
    record: Mapping[str, Any],
    *,
    digest_field: str = DEFAULT_DIGEST_FIELD,
    payload: Any = None,
    exclude_fields: tuple[str, ...] | None = None,
    index: int | None = None,
) -> dict[str, Any]:
    """Verify the SHA-384 digest stored on *record*.

    When *payload* is provided, compares the digest against ``payload``;
    otherwise compares against the canonical JSON body of *record* excluding
    ``digest_field`` (or ``exclude_fields``).
    """
    if payload is not None:
        expected_full = f"sha384:{sha384_canonical_json(payload)}"
    else:
        eff_exclude = (digest_field,) if exclude_fields is None else exclude_fields
        expected_full = compute_evidence_digest(record, exclude_fields=eff_exclude)
    expected_hex = expected_full[len("sha384:") :]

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


def _extract_node_id(
    record: Mapping[str, Any],
    id_keys: tuple[str, ...],
) -> str | None:
    """Return the first non-empty string identifier found in *id_keys*."""
    for key in id_keys:
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return str(val)
    return None


def _extract_parent_id(
    record: Mapping[str, Any],
    parent_key: str,
) -> str | None:
    """Return normalized parent ID string, or ``None`` if absent/blank."""
    val = record.get(parent_key)
    if isinstance(val, str) and val.strip():
        return val.strip()
    if isinstance(val, int) and not isinstance(val, bool) and val > 0:
        return str(val)
    return None


def detect_broken_parent_links(
    records: Sequence[Mapping[str, Any]],
    *,
    id_keys: tuple[str, ...] = DEFAULT_ID_KEYS,
    parent_key: str = DEFAULT_PARENT_KEY,
) -> list[dict[str, Any]]:
    """Flag records whose ``parent_key`` references an ID not present in *records*."""
    known_ids: set[str] = set()
    for rec in records:
        node_id = _extract_node_id(rec, id_keys)
        if node_id is not None:
            known_ids.add(node_id)

    broken: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        parent_id = _extract_parent_id(rec, parent_key)
        if parent_id is None:
            continue
        if parent_id not in known_ids:
            broken.append(
                {
                    "index": idx,
                    "node_id": _extract_node_id(rec, id_keys),
                    "parent_key": parent_key,
                    "parent_id": parent_id,
                    "reason": "missing_parent_reference",
                }
            )
    return broken


def _canonical_cycle(nodes: list[str]) -> tuple[str, ...]:
    """Rotate a cycle tuple so its lexicographically smallest node comes first."""
    if not nodes:
        return ()
    min_idx = min(range(len(nodes)), key=lambda i: nodes[i])
    return tuple(nodes[min_idx:] + nodes[:min_idx])


def detect_parent_cycles(
    records: Sequence[Mapping[str, Any]],
    *,
    id_keys: tuple[str, ...] = DEFAULT_ID_KEYS,
    parent_key: str = DEFAULT_PARENT_KEY,
) -> list[list[str]]:
    """Detect self-cycles, 2-cycles, and multi-node cycles deterministically.

    Returns a sorted list of deduplicated canonical cycles (each cycle rotated
    so its lexicographically smallest node ID appears first).
    """
    parent_of: dict[str, str] = {}
    for rec in records:
        node_id = _extract_node_id(rec, id_keys)
        parent_id = _extract_parent_id(rec, parent_key)
        if node_id is not None and parent_id is not None:
            parent_of[node_id] = parent_id

    found: set[tuple[str, ...]] = set()
    for start in sorted(parent_of):
        path: list[str] = []
        pos: dict[str, int] = {}
        cur: str | None = start
        while cur is not None and cur in parent_of:
            if cur in pos:
                cycle = _canonical_cycle(path[pos[cur] :])
                if cycle:
                    found.add(cycle)
                break
            pos[cur] = len(path)
            path.append(cur)
            cur = parent_of.get(cur)

    return [list(cycle) for cycle in sorted(found)]


def verify_causal_chain_integrity(
    records: Sequence[Mapping[str, Any]],
    *,
    digest_field: str = DEFAULT_DIGEST_FIELD,
    parent_key: str = DEFAULT_PARENT_KEY,
    id_keys: tuple[str, ...] = DEFAULT_ID_KEYS,
    require_digests: bool = True,
) -> dict[str, Any]:
    """Run full broken-parent, cycle, and SHA-384 evidence digest verification."""
    broken_parents = detect_broken_parent_links(
        records,
        id_keys=id_keys,
        parent_key=parent_key,
    )
    cycles = detect_parent_cycles(
        records,
        id_keys=id_keys,
        parent_key=parent_key,
    )

    digest_issues: list[dict[str, Any]] = []
    if require_digests:
        for idx, rec in enumerate(records):
            check = verify_evidence_digest(
                rec,
                digest_field=digest_field,
                index=idx,
            )
            if not check["ok"]:
                digest_issues.append(check)

    ok = (
        len(broken_parents) == 0
        and len(cycles) == 0
        and len(digest_issues) == 0
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "total_records": len(records),
        "broken_parent_count": len(broken_parents),
        "broken_parents": broken_parents,
        "cycle_count": len(cycles),
        "cycles": cycles,
        "digest_issue_count": len(digest_issues),
        "digest_issues": digest_issues,
        "checked_utc": _utc_now_iso(),
    }


__all__ = [
    "DEFAULT_DIGEST_FIELD",
    "DEFAULT_ID_KEYS",
    "DEFAULT_PARENT_KEY",
    "SCHEMA_VERSION",
    "canonical_json_bytes",
    "compute_evidence_digest",
    "detect_broken_parent_links",
    "detect_parent_cycles",
    "format_sha384_digest",
    "is_valid_sha384_digest",
    "sha384_canonical_json",
    "verify_causal_chain_integrity",
    "verify_evidence_digest",
]
