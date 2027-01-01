"""Warm-start grounding cache hydration and cold-boot amortization receipts.

Pure Python 3.10+ stdlib implementation built on ``PersistentGroundingIndex``
and ``fractalpus.fs_atomic``. Pre-loads verified, non-expired grounding
entries into newly spawned seats and emits honest, receipt-backed metrics
for avoided cold-boot hosted ``jev-1.16.0`` vision calls.

Zero invented concurrency or entry-count caps. Fail-closed on corrupt,
tampered, missing-integrity, or expired entries.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus.fs_atomic import atomic_write_json

if TYPE_CHECKING:
    from fractalpus.world_fabric.persistent_grounding_index import (
        PersistentGroundingEntry,
        PersistentGroundingIndex,
    )

__all__ = [
    "DEFAULT_ESTIMATED_CALL_LATENCY_MS",
    "DEFAULT_SOURCE_MODEL",
    "RECEIPT_SCHEMA_VERSION",
    "WarmStartReceipt",
    "load_warm_start_receipt",
    "warm_seat_grounding_cache",
]

RECEIPT_SCHEMA_VERSION = 1
DEFAULT_SOURCE_MODEL = "jev-1.16.0"
DEFAULT_ESTIMATED_CALL_LATENCY_MS = 350.0


def _is_finite_non_negative(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    num = float(value)
    return math.isfinite(num) and num >= 0.0


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True)
class WarmStartReceipt:
    """Honest receipt documenting a single seat grounding warm-start pass."""

    requested_entries: int
    hydrated_entries: int
    rejected_expired: int
    rejected_corrupt: int
    rejected_integrity: int
    hit_rate: float
    avoided_cold_boot_calls: int
    estimated_latency_saved_ms: float
    source_model: str = DEFAULT_SOURCE_MODEL
    seat_id: str = ""
    warmed_at: float = 0.0
    integrity_ok: bool = True
    reason: str = "ok"
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-safe dictionary."""
        return {
            "schema_version": RECEIPT_SCHEMA_VERSION,
            "requested_entries": int(self.requested_entries),
            "hydrated_entries": int(self.hydrated_entries),
            "rejected_expired": int(self.rejected_expired),
            "rejected_corrupt": int(self.rejected_corrupt),
            "rejected_integrity": int(self.rejected_integrity),
            "hit_rate": float(self.hit_rate),
            "avoided_cold_boot_calls": int(self.avoided_cold_boot_calls),
            "estimated_latency_saved_ms": float(self.estimated_latency_saved_ms),
            "source_model": self.source_model,
            "seat_id": self.seat_id,
            "warmed_at": float(self.warmed_at),
            "integrity_ok": bool(self.integrity_ok),
            "reason": self.reason,
            "receipt_path": self.receipt_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WarmStartReceipt:
        """Validate and deserialize a warm-start receipt fail-closed."""
        if not isinstance(data, dict):
            raise TypeError("receipt payload must be a dict")
        if data.get("schema_version") != RECEIPT_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported receipt schema_version: {data.get('schema_version')!r}"
            )

        int_fields = (
            "requested_entries",
            "hydrated_entries",
            "rejected_expired",
            "rejected_corrupt",
            "rejected_integrity",
            "avoided_cold_boot_calls",
        )
        for name in int_fields:
            if not _is_non_negative_int(data.get(name)):
                raise ValueError(f"invalid {name}: {data.get(name)!r}")

        hit_rate = data.get("hit_rate")
        if not _is_finite_non_negative(hit_rate) or float(hit_rate) > 1.0:
            raise ValueError(f"invalid hit_rate: {hit_rate!r}")

        estimated_latency_saved_ms = data.get("estimated_latency_saved_ms")
        if not _is_finite_non_negative(estimated_latency_saved_ms):
            raise ValueError(
                f"invalid estimated_latency_saved_ms: {estimated_latency_saved_ms!r}"
            )

        warmed_at = data.get("warmed_at")
        if isinstance(warmed_at, bool) or not isinstance(warmed_at, (int, float)):
            raise TypeError(f"invalid warmed_at: {warmed_at!r}")

        source_model = data.get("source_model")
        if not isinstance(source_model, str) or not source_model.strip():
            raise ValueError(f"invalid source_model: {source_model!r}")

        seat_id = data.get("seat_id", "")
        if not isinstance(seat_id, str):
            raise TypeError(f"invalid seat_id: {seat_id!r}")

        integrity_ok = data.get("integrity_ok")
        if not isinstance(integrity_ok, bool):
            raise TypeError(f"invalid integrity_ok: {integrity_ok!r}")

        reason = data.get("reason", "ok")
        if not isinstance(reason, str):
            raise TypeError(f"invalid reason: {reason!r}")

        receipt_path = data.get("receipt_path")
        if receipt_path is not None and not isinstance(receipt_path, str):
            raise TypeError(f"invalid receipt_path: {receipt_path!r}")

        return cls(
            requested_entries=int(data["requested_entries"]),
            hydrated_entries=int(data["hydrated_entries"]),
            rejected_expired=int(data["rejected_expired"]),
            rejected_corrupt=int(data["rejected_corrupt"]),
            rejected_integrity=int(data["rejected_integrity"]),
            hit_rate=float(hit_rate),
            avoided_cold_boot_calls=int(data["avoided_cold_boot_calls"]),
            estimated_latency_saved_ms=float(estimated_latency_saved_ms),
            source_model=source_model.strip(),
            seat_id=seat_id,
            warmed_at=float(warmed_at),
            integrity_ok=integrity_ok,
            reason=reason,
            receipt_path=receipt_path,
        )


def _persist_receipt(receipt: WarmStartReceipt, receipt_path: Path | None) -> WarmStartReceipt:
    if receipt_path is None:
        return receipt
    target = Path(receipt_path)
    final_receipt = WarmStartReceipt(
        requested_entries=receipt.requested_entries,
        hydrated_entries=receipt.hydrated_entries,
        rejected_expired=receipt.rejected_expired,
        rejected_corrupt=receipt.rejected_corrupt,
        rejected_integrity=receipt.rejected_integrity,
        hit_rate=receipt.hit_rate,
        avoided_cold_boot_calls=receipt.avoided_cold_boot_calls,
        estimated_latency_saved_ms=receipt.estimated_latency_saved_ms,
        source_model=receipt.source_model,
        seat_id=receipt.seat_id,
        warmed_at=receipt.warmed_at,
        integrity_ok=receipt.integrity_ok,
        reason=receipt.reason,
        receipt_path=str(target),
    )
    atomic_write_json(target, final_receipt.to_dict())
    return final_receipt


def load_warm_start_receipt(path: str | Path) -> WarmStartReceipt:
    """Read and validate a persisted ``WarmStartReceipt`` JSON file."""
    target = Path(path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    return WarmStartReceipt.from_dict(raw)


def _insert_entry(
    target_cache: Any,
    entry: PersistentGroundingEntry,
) -> None:
    put_fn = getattr(target_cache, "put", None)
    if callable(put_fn):
        put_fn(entry)
    else:
        target_cache[(entry.surface_id, entry.box_id)] = entry


def warm_seat_grounding_cache(
    index: PersistentGroundingIndex,
    seat_id: str,
    target_cache: Any | None = None,
    *,
    surface_ids: Iterable[str] | None = None,
    receipt_path: str | Path | None = None,
    now_ts: float | None = None,
    source_model: str = DEFAULT_SOURCE_MODEL,
    estimated_call_latency_ms: float = DEFAULT_ESTIMATED_CALL_LATENCY_MS,
) -> tuple[Any, WarmStartReceipt]:
    """Hydrate verified grounding entries from ``index`` into a seat cache.

    Returns ``(hydrated_cache, receipt)``. Fails closed when the persisted
    envelope is corrupt, missing integrity, or tampered with; rejects expired
    entries strictly according to TTL. Avoided cold-boot calls are derived
    exclusively from actually hydrated verified entries.
    """
    if not isinstance(seat_id, str) or not seat_id.strip():
        raise ValueError(f"seat_id must be a non-empty string, got {seat_id!r}")
    if not isinstance(source_model, str) or not source_model.strip():
        raise ValueError(f"source_model must be a non-empty string, got {source_model!r}")
    if not _is_finite_non_negative(estimated_call_latency_ms):
        raise ValueError(
            "estimated_call_latency_ms must be a finite non-negative number, "
            f"got {estimated_call_latency_ms!r}"
        )

    cache = {} if target_cache is None else target_cache
    ts = time.time() if now_ts is None else float(now_ts)
    allowed_surfaces = (
        frozenset(s.strip() for s in surface_ids if isinstance(s, str) and s.strip())
        if surface_ids is not None
        else None
    )
    out_path = Path(receipt_path) if receipt_path is not None else None

    if index.index_path.exists():
        verify_ok, verify_reason = index.verify_file()
        if not verify_ok:
            receipt = WarmStartReceipt(
                requested_entries=1,
                hydrated_entries=0,
                rejected_expired=0,
                rejected_corrupt=0,
                rejected_integrity=1,
                hit_rate=0.0,
                avoided_cold_boot_calls=0,
                estimated_latency_saved_ms=0.0,
                source_model=source_model.strip(),
                seat_id=seat_id.strip(),
                warmed_at=ts,
                integrity_ok=False,
                reason=verify_reason,
            )
            return (cache, _persist_receipt(receipt, out_path))

        load_result = index.load(now_ts=ts)
        if not load_result.integrity_ok:
            rejected_integrity = max(1, load_result.rejected_corrupt)
            receipt = WarmStartReceipt(
                requested_entries=rejected_integrity,
                hydrated_entries=0,
                rejected_expired=load_result.rejected_expired,
                rejected_corrupt=0,
                rejected_integrity=rejected_integrity,
                hit_rate=0.0,
                avoided_cold_boot_calls=0,
                estimated_latency_saved_ms=0.0,
                source_model=source_model.strip(),
                seat_id=seat_id.strip(),
                warmed_at=ts,
                integrity_ok=False,
                reason=load_result.reason,
            )
            return (cache, _persist_receipt(receipt, out_path))

        rejected_expired = load_result.rejected_expired
        rejected_corrupt = load_result.rejected_corrupt
        base_reason = load_result.reason
    else:
        rejected_expired = 0
        rejected_corrupt = 0
        base_reason = "missing"

    candidates = index.list_valid(now_ts=ts)
    hydrated_entries = 0
    for entry in candidates:
        if allowed_surfaces is not None and entry.surface_id not in allowed_surfaces:
            continue
        _insert_entry(cache, entry)
        hydrated_entries += 1

    requested_entries = hydrated_entries + rejected_expired + rejected_corrupt
    hit_rate = (hydrated_entries / requested_entries) if requested_entries > 0 else 0.0
    avoided_cold_boot_calls = hydrated_entries
    estimated_latency_saved_ms = round(
        avoided_cold_boot_calls * float(estimated_call_latency_ms),
        3,
    )

    reason = base_reason if base_reason != "ok" or hydrated_entries > 0 else "empty"
    if base_reason == "ok" and hydrated_entries == 0 and rejected_expired > 0:
        reason = "all_expired"

    receipt = WarmStartReceipt(
        requested_entries=requested_entries,
        hydrated_entries=hydrated_entries,
        rejected_expired=rejected_expired,
        rejected_corrupt=rejected_corrupt,
        rejected_integrity=0,
        hit_rate=hit_rate,
        avoided_cold_boot_calls=avoided_cold_boot_calls,
        estimated_latency_saved_ms=estimated_latency_saved_ms,
        source_model=source_model.strip(),
        seat_id=seat_id.strip(),
        warmed_at=ts,
        integrity_ok=True,
        reason=reason,
    )
    return (cache, _persist_receipt(receipt, out_path))
