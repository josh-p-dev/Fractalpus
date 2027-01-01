"""Project Roadmap Sync & SHA-384 Snapshot Parity Verifier (HN-2).

Pure Python 3.10+ stdlib standalone deterministic verifier (``rail=False``)
for comparing source and synced roadmap snapshots without mutating any state.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

_DIGEST_PREFIX = "sha384:"
_DIGEST_HEX_LEN = 96
_EMBEDDED_DIGEST_KEYS = ("digest_sha384", "sha384", "digest")
_ITEM_CONTAINER_KEYS = ("items", "issues", "nodes", "entries")
_ID_KEYS = ("id", "item_id", "number", "node_id", "key")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_digest(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Digest must be a string, got {type(value).__name__}.")  # noqa: TRY004
    raw = value.strip().lower()
    if not raw:
        return None
    if raw.startswith(_DIGEST_PREFIX):
        hex_part = raw[len(_DIGEST_PREFIX) :]
    else:
        hex_part = raw
    if len(hex_part) != _DIGEST_HEX_LEN or any(ch not in "0123456789abcdef" for ch in hex_part):
        return f"invalid:{raw}"
    return f"{_DIGEST_PREFIX}{hex_part}"


def _extract_embedded_digest(snapshot: object) -> str | None:
    if not isinstance(snapshot, Mapping):
        return None
    for key in _EMBEDDED_DIGEST_KEYS:
        value = snapshot.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_item_id(entry: Mapping[str, Any]) -> str:
    for key in _ID_KEYS:
        value = entry.get(key)
        if value is not None and not isinstance(value, bool):
            text = str(value).strip()
            if text:
                return text
    return ""


def _extract_status(entry: Mapping[str, Any]) -> str:
    for key in ("status", "state"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    labels = entry.get("labels")
    if isinstance(labels, Sequence) and not isinstance(labels, (str, bytes)):
        for label in labels:
            name: str | None = None
            if isinstance(label, str):
                name = label
            elif isinstance(label, Mapping) and isinstance(label.get("name"), str):
                name = label["name"]
            if name is not None:
                stripped = name.strip().lower()
                if stripped.startswith("status:"):
                    return stripped[len("status:") :].strip()
    return ""


def _extract_items_list(snapshot: object) -> tuple[list[Any] | None, str | None]:
    if isinstance(snapshot, list):
        return snapshot, None
    if isinstance(snapshot, tuple):
        return list(snapshot), None
    if isinstance(snapshot, Mapping):
        for key in _ITEM_CONTAINER_KEYS:
            if key in snapshot:
                value = snapshot[key]
                if isinstance(value, list):
                    return value, None
                if isinstance(value, tuple):
                    return list(value), None
                return None, f"Malformed container field {key!r}: expected list, got {type(value).__name__}."
        return None, (
            f"Malformed snapshot mapping: expected one of {_ITEM_CONTAINER_KEYS!r} containing a list."
        )
    return None, f"Malformed snapshot: expected list or mapping, got {type(snapshot).__name__}."


def _parse_snapshot(
    snapshot: object,
    *,
    label: str,
) -> tuple[list[dict[str, str]], list[str]]:
    raw_items, container_err = _extract_items_list(snapshot)
    if container_err is not None:
        return [], [f"{label}: {container_err}"]
    assert raw_items is not None

    items: list[dict[str, str]] = []
    issues: list[str] = []
    seen_ids: set[str] = set()

    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, Mapping):
            issues.append(
                f"{label}[{idx}]: malformed entry, expected mapping, got {type(entry).__name__}."
            )
            continue
        item_id = _extract_item_id(entry)
        if not item_id:
            issues.append(f"{label}[{idx}]: missing required item identifier.")
            continue
        if item_id in seen_ids:
            issues.append(f"{label}: duplicate item_id {item_id!r}.")
            continue
        seen_ids.add(item_id)
        title_raw = entry.get("title")
        title = title_raw.strip() if isinstance(title_raw, str) else ""
        status = _extract_status(entry)
        items.append(
            {
                "id": item_id,
                "status": status,
                "title": title,
            }
        )

    items.sort(key=lambda item: item["id"])
    return items, issues


def canonicalize_roadmap_items(snapshot: object) -> list[dict[str, str]]:
    """Return canonical, ID-sorted roadmap item dicts from a snapshot."""
    items, _issues = _parse_snapshot(snapshot, label="snapshot")
    return items


def compute_roadmap_digest(snapshot: object) -> str:
    """Compute a deterministic ``sha384:<96-hex>`` digest over canonical roadmap items."""
    items = canonicalize_roadmap_items(snapshot)
    payload = json.dumps(items, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return f"{_DIGEST_PREFIX}{hashlib.sha384(payload).hexdigest()}"


def verify_snapshot_digest(snapshot: object, expected_digest: str) -> bool:
    """Verify that ``snapshot`` matches ``expected_digest`` (raw hex or ``sha384:`` prefixed)."""
    normalized_expected = _normalize_digest(expected_digest)
    if normalized_expected is None or normalized_expected.startswith("invalid:"):
        return False
    actual = compute_roadmap_digest(snapshot)
    return actual == normalized_expected


@dataclass(frozen=True)
class StatusDrift:
    """Represents a status mismatch for an item present in both snapshots."""

    item_id: str
    source_status: str
    synced_status: str
    title: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "item_id": self.item_id,
            "source_status": self.source_status,
            "synced_status": self.synced_status,
            "title": self.title,
        }


@dataclass(frozen=True)
class RoadmapSyncVerificationResult:
    """Immutable result of comparing a source and synced roadmap snapshot."""

    ok: bool
    dropped_items: tuple[str, ...]
    extra_items: tuple[str, ...]
    status_drifts: tuple[StatusDrift, ...]
    source_digest: str
    synced_digest: str
    expected_digest: str | None
    digest_match: bool
    source_count: int
    synced_count: int
    issues: tuple[str, ...] = field(default_factory=tuple)
    verified_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "dropped_items": list(self.dropped_items),
            "extra_items": list(self.extra_items),
            "status_drifts": [drift.to_dict() for drift in self.status_drifts],
            "source_digest": self.source_digest,
            "synced_digest": self.synced_digest,
            "expected_digest": self.expected_digest,
            "digest_match": self.digest_match,
            "source_count": self.source_count,
            "synced_count": self.synced_count,
            "issues": list(self.issues),
            "verified_at": self.verified_at,
        }


def verify_project_roadmap_sync(
    source_snapshot: object,
    synced_snapshot: object,
    *,
    expected_digest: str | None = None,
) -> RoadmapSyncVerificationResult:
    """Verify full parity and SHA-384 digest agreement between two roadmap snapshots."""
    source_items, source_issues = _parse_snapshot(source_snapshot, label="source")
    synced_items, synced_issues = _parse_snapshot(synced_snapshot, label="synced")
    issues: list[str] = [*source_issues, *synced_issues]

    source_map = {item["id"]: item for item in source_items}
    synced_map = {item["id"]: item for item in synced_items}

    dropped_items = tuple(sorted(set(source_map) - set(synced_map)))
    extra_items = tuple(sorted(set(synced_map) - set(source_map)))

    status_drifts_list: list[StatusDrift] = []
    for item_id in sorted(set(source_map) & set(synced_map)):
        src_item = source_map[item_id]
        syn_item = synced_map[item_id]
        if src_item["status"] != syn_item["status"]:
            status_drifts_list.append(
                StatusDrift(
                    item_id=item_id,
                    source_status=src_item["status"],
                    synced_status=syn_item["status"],
                    title=src_item["title"] or syn_item["title"],
                )
            )
    status_drifts = tuple(status_drifts_list)

    source_payload = json.dumps(
        source_items, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    synced_payload = json.dumps(
        synced_items, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    source_digest = f"{_DIGEST_PREFIX}{hashlib.sha384(source_payload).hexdigest()}"
    synced_digest = f"{_DIGEST_PREFIX}{hashlib.sha384(synced_payload).hexdigest()}"

    normalized_expected: str | None = None
    digest_match = source_digest == synced_digest

    if expected_digest is not None:
        normalized_expected = _normalize_digest(expected_digest)
        if normalized_expected is None or normalized_expected.startswith("invalid:"):
            digest_match = False
            issues.append(f"Invalid expected_digest format: {expected_digest!r}.")
        else:
            if source_digest != normalized_expected or synced_digest != normalized_expected:
                digest_match = False
                issues.append(
                    f"expected_digest mismatch: expected {normalized_expected}, "
                    f"got source={source_digest}, synced={synced_digest}."
                )

    embedded_raw = _extract_embedded_digest(synced_snapshot)
    if embedded_raw is not None:
        normalized_embedded = _normalize_digest(embedded_raw)
        if normalized_embedded is None or normalized_embedded.startswith("invalid:"):
            digest_match = False
            issues.append(f"Invalid embedded digest on synced_snapshot: {embedded_raw!r}.")
        elif normalized_embedded != synced_digest:
            digest_match = False
            issues.append(
                f"Embedded digest mismatch on synced_snapshot: declared {normalized_embedded}, "
                f"computed {synced_digest}."
            )

    ok = (
        not issues
        and not dropped_items
        and not extra_items
        and not status_drifts
        and digest_match
    )

    return RoadmapSyncVerificationResult(
        ok=ok,
        dropped_items=dropped_items,
        extra_items=extra_items,
        status_drifts=status_drifts,
        source_digest=source_digest,
        synced_digest=synced_digest,
        expected_digest=normalized_expected,
        digest_match=digest_match,
        source_count=len(source_items),
        synced_count=len(synced_items),
        issues=tuple(issues),
    )


__all__ = [
    "RoadmapSyncVerificationResult",
    "StatusDrift",
    "canonicalize_roadmap_items",
    "compute_roadmap_digest",
    "verify_project_roadmap_sync",
    "verify_snapshot_digest",
]
