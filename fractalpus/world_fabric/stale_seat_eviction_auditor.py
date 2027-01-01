"""Stale-seat snapshot eviction audit ledger and dangling tile reference verifier.

Audits evicted stale-seat snapshots produced by ``SeatFreshnessReaper.reap_stale``
to verify zero dangling tile references remain across live seat snapshots.
Persists immutable SHA-256-sealed audit receipts atomically via
``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.world_fabric.freshness_decay import MODEL_SLUG_JEV_1_16_0

EXECUTION_MODE_HOSTED_API = "hosted_api"
AUDIT_LEDGER_SCHEMA_VERSION = "1.0"

_TILE_REF_ATTRS: tuple[str, ...] = (
    "tile_refs",
    "references",
    "ref_ids",
)
_SINGLE_REF_ATTRS: tuple[str, ...] = (
    "tile_id",
    "parent_entry_id",
)


def _validate_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip()


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int >= 0, got {value!r}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return value


def _validate_optional_ts(ts: Any) -> float | None:
    if ts is None:
        return None
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        raise TypeError(
            f"reap_timestamp must be a finite non-negative float or None, got {ts!r}"
        )
    numeric = float(ts)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(
            f"reap_timestamp must be finite and >= 0.0, got {ts!r}"
        )
    return numeric


def _validate_honesty(execution_mode: str, is_local: bool) -> None:
    if not isinstance(is_local, bool):
        raise TypeError(f"is_local must be a bool, got {is_local!r}")
    if is_local:
        raise ValueError(
            "Hosted Jev honesty violation: jev-1.16.0 runs via hosted API only "
            "(is_local=True is forbidden)"
        )
    if execution_mode != EXECUTION_MODE_HOSTED_API:
        raise ValueError(
            f"execution_mode must be {EXECUTION_MODE_HOSTED_API!r}, "
            f"got {execution_mode!r}"
        )


def compute_audit_digest(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest for a canonical JSON payload."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _extract_tile_refs(entry: Any) -> tuple[str, ...]:
    """Extract referenced tile/entry IDs from a live snapshot entry."""
    refs: list[str] = []

    def _collect_from_value(val: Any) -> None:
        if isinstance(val, str) and val.strip():
            refs.append(val.strip())
        elif isinstance(val, (list, tuple, set, frozenset)):
            for item in val:
                if isinstance(item, str) and item.strip():
                    refs.append(item.strip())

    if isinstance(entry, Mapping):
        for attr in _SINGLE_REF_ATTRS:
            _collect_from_value(entry.get(attr))
        for attr in _TILE_REF_ATTRS:
            _collect_from_value(entry.get(attr))
        meta = entry.get("metadata")
        if isinstance(meta, Mapping):
            for attr in _SINGLE_REF_ATTRS + _TILE_REF_ATTRS:
                _collect_from_value(meta.get(attr))
    else:
        for attr in _SINGLE_REF_ATTRS:
            _collect_from_value(getattr(entry, attr, None))
        for attr in _TILE_REF_ATTRS:
            _collect_from_value(getattr(entry, attr, None))
        meta = getattr(entry, "metadata", None)
        if isinstance(meta, Mapping):
            for attr in _SINGLE_REF_ATTRS + _TILE_REF_ATTRS:
                _collect_from_value(meta.get(attr))

    return tuple(sorted(set(refs)))


@dataclass(frozen=True)
class DanglingTileRef:
    """Describes a dangling tile or entry reference discovered during audit."""

    seat_id: str
    entry_id: str
    tile_ref: str
    reason: str = "evicted_entry_reference"

    def __post_init__(self) -> None:
        _validate_non_empty_str(self.seat_id, "seat_id")
        _validate_non_empty_str(self.entry_id, "entry_id")
        _validate_non_empty_str(self.tile_ref, "tile_ref")
        _validate_non_empty_str(self.reason, "reason")

    def to_dict(self) -> dict[str, str]:
        """Serialize this dangling reference to a JSON-safe dictionary."""
        return {
            "seat_id": self.seat_id,
            "entry_id": self.entry_id,
            "tile_ref": self.tile_ref,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class EvictionAuditReceipt:
    """Immutable SHA-256-sealed receipt of a stale-seat eviction audit pass."""

    audited_at_utc: str
    reap_timestamp: float | None
    total_evaluated: int
    evicted_count: int
    live_entry_count: int
    evicted_entry_ids: tuple[str, ...]
    evicted_by_seat: dict[str, tuple[str, ...]]
    dangling_refs: tuple[DanglingTileRef, ...]
    is_clean: bool
    integrity_sha256: str
    schema_version: str = AUDIT_LEDGER_SCHEMA_VERSION
    model_slug: str = MODEL_SLUG_JEV_1_16_0
    execution_mode: str = EXECUTION_MODE_HOSTED_API
    is_local: bool = False

    def __post_init__(self) -> None:
        _validate_honesty(self.execution_mode, self.is_local)
        _validate_non_empty_str(self.schema_version, "schema_version")
        _validate_non_empty_str(self.audited_at_utc, "audited_at_utc")
        _validate_non_empty_str(self.model_slug, "model_slug")
        _validate_non_empty_str(self.integrity_sha256, "integrity_sha256")
        _validate_optional_ts(self.reap_timestamp)
        _validate_non_negative_int(self.total_evaluated, "total_evaluated")
        _validate_non_negative_int(self.evicted_count, "evicted_count")
        _validate_non_negative_int(self.live_entry_count, "live_entry_count")
        expected_clean = len(self.dangling_refs) == 0
        if self.is_clean != expected_clean:
            raise ValueError(
                f"is_clean ({self.is_clean}) does not match "
                f"len(dangling_refs)==0 ({expected_clean})"
            )

    def canonical_payload(self) -> dict[str, Any]:
        """Return the canonical dictionary covered by ``integrity_sha256``."""
        return {
            "schema_version": self.schema_version,
            "audited_at_utc": self.audited_at_utc,
            "reap_timestamp": self.reap_timestamp,
            "total_evaluated": self.total_evaluated,
            "evicted_count": self.evicted_count,
            "live_entry_count": self.live_entry_count,
            "evicted_entry_ids": list(self.evicted_entry_ids),
            "evicted_by_seat": {
                k: list(v) for k, v in sorted(self.evicted_by_seat.items())
            },
            "dangling_refs": [ref.to_dict() for ref in self.dangling_refs],
            "is_clean": self.is_clean,
            "model_slug": self.model_slug,
            "execution_mode": self.execution_mode,
            "is_local": self.is_local,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize this audit receipt to a JSON-safe dictionary."""
        payload = self.canonical_payload()
        payload["integrity_sha256"] = self.integrity_sha256
        return payload


def audit_eviction_snapshot(
    *,
    evicted_by_seat: Mapping[str, Sequence[str]],
    live_entries_by_seat: Mapping[str, Mapping[str, Any]],
    total_evaluated: int = 0,
    reap_timestamp: float | None = None,
    model_slug: str = MODEL_SLUG_JEV_1_16_0,
    execution_mode: str = EXECUTION_MODE_HOSTED_API,
    is_local: bool = False,
    audited_at_utc: str | None = None,
) -> EvictionAuditReceipt:
    """Audit evicted snapshot IDs against remaining live seat snapshots.

    Flags any live entry whose own ID was reported evicted, or whose tile/entry
    references still point to an evicted entry ID.
    """
    _validate_honesty(execution_mode, is_local)
    validated_total = _validate_non_negative_int(total_evaluated, "total_evaluated")
    validated_ts = _validate_optional_ts(reap_timestamp)
    validated_model = _validate_non_empty_str(model_slug, "model_slug")
    if not isinstance(evicted_by_seat, Mapping):
        raise TypeError(
            f"evicted_by_seat must be a Mapping, got {type(evicted_by_seat).__name__}"
        )
    if not isinstance(live_entries_by_seat, Mapping):
        raise TypeError(
            "live_entries_by_seat must be a Mapping, "
            f"got {type(live_entries_by_seat).__name__}"
        )

    normalized_evicted: dict[str, tuple[str, ...]] = {}
    all_evicted_ids: set[str] = set()
    for seat_id, entry_ids in sorted(evicted_by_seat.items()):
        valid_seat = _validate_non_empty_str(seat_id, "seat_id")
        if not isinstance(entry_ids, Sequence) or isinstance(entry_ids, (str, bytes)):
            raise TypeError(
                f"evicted entry_ids for seat {valid_seat!r} must be a sequence of strings"
            )
        cleaned = sorted(
            {_validate_non_empty_str(eid, "entry_id") for eid in entry_ids}
        )
        normalized_evicted[valid_seat] = tuple(cleaned)
        all_evicted_ids.update(cleaned)

    dangling: list[DanglingTileRef] = []
    live_count = 0
    for seat_id, entries in sorted(live_entries_by_seat.items()):
        valid_seat = _validate_non_empty_str(seat_id, "seat_id")
        if not isinstance(entries, Mapping):
            raise TypeError(
                f"live entries for seat {valid_seat!r} must be a Mapping"
            )
        for entry_id, entry in sorted(entries.items()):
            valid_entry_id = _validate_non_empty_str(entry_id, "entry_id")
            live_count += 1
            if valid_entry_id in all_evicted_ids:
                dangling.append(
                    DanglingTileRef(
                        seat_id=valid_seat,
                        entry_id=valid_entry_id,
                        tile_ref=valid_entry_id,
                        reason="evicted_entry_still_live",
                    )
                )
            for ref in _extract_tile_refs(entry):
                if ref in all_evicted_ids:
                    dangling.append(
                        DanglingTileRef(
                            seat_id=valid_seat,
                            entry_id=valid_entry_id,
                            tile_ref=ref,
                            reason="evicted_entry_reference",
                        )
                    )

    dangling_sorted = tuple(
        sorted(
            dangling,
            key=lambda r: (r.seat_id, r.entry_id, r.tile_ref, r.reason),
        )
    )
    evicted_sorted = tuple(sorted(all_evicted_ids))
    ts_utc = (
        _validate_non_empty_str(audited_at_utc, "audited_at_utc")
        if audited_at_utc is not None
        else datetime.now(timezone.utc).isoformat()
    )
    is_clean = len(dangling_sorted) == 0

    canonical = {
        "schema_version": AUDIT_LEDGER_SCHEMA_VERSION,
        "audited_at_utc": ts_utc,
        "reap_timestamp": validated_ts,
        "total_evaluated": validated_total,
        "evicted_count": len(evicted_sorted),
        "live_entry_count": live_count,
        "evicted_entry_ids": list(evicted_sorted),
        "evicted_by_seat": {k: list(v) for k, v in sorted(normalized_evicted.items())},
        "dangling_refs": [ref.to_dict() for ref in dangling_sorted],
        "is_clean": is_clean,
        "model_slug": validated_model,
        "execution_mode": execution_mode,
        "is_local": is_local,
    }
    digest = compute_audit_digest(canonical)

    return EvictionAuditReceipt(
        audited_at_utc=ts_utc,
        reap_timestamp=validated_ts,
        total_evaluated=validated_total,
        evicted_count=len(evicted_sorted),
        live_entry_count=live_count,
        evicted_entry_ids=evicted_sorted,
        evicted_by_seat=normalized_evicted,
        dangling_refs=dangling_sorted,
        is_clean=is_clean,
        integrity_sha256=digest,
        schema_version=AUDIT_LEDGER_SCHEMA_VERSION,
        model_slug=validated_model,
        execution_mode=execution_mode,
        is_local=is_local,
    )


def persist_audit_receipt(receipt: EvictionAuditReceipt, path: Path | str) -> Path:
    """Atomically write an ``EvictionAuditReceipt`` as JSON to ``path``."""
    if not isinstance(receipt, EvictionAuditReceipt):
        raise TypeError(
            f"receipt must be EvictionAuditReceipt, got {type(receipt).__name__}"
        )
    target = Path(path)
    atomic_write_json(target, receipt.to_dict())
    return target


def load_audit_receipt(path: Path | str) -> dict[str, Any]:
    """Load an audit receipt JSON file and verify its SHA-256 integrity digest."""
    target = Path(path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError("audit receipt JSON root must be an object")
    recorded_digest = raw.get("integrity_sha256")
    if not isinstance(recorded_digest, str) or not recorded_digest.strip():
        raise ValueError("audit receipt missing integrity_sha256")
    canonical = {k: v for k, v in raw.items() if k != "integrity_sha256"}
    expected_digest = compute_audit_digest(canonical)
    if recorded_digest != expected_digest:
        raise ValueError(
            f"integrity_sha256 mismatch: expected {expected_digest}, "
            f"got {recorded_digest}"
        )
    return raw


__all__ = [
    "AUDIT_LEDGER_SCHEMA_VERSION",
    "EXECUTION_MODE_HOSTED_API",
    "DanglingTileRef",
    "EvictionAuditReceipt",
    "audit_eviction_snapshot",
    "compute_audit_digest",
    "load_audit_receipt",
    "persist_audit_receipt",
]
