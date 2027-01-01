"""Shared grounding cache tracker and tamper-evident receipt helpers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION = "1.0"
HOSTED_JEV_MODEL = "jev-1.16.0"
ALLOWED_HONESTY_TIERS = ("simulated", "live_verified")


class ReceiptValidationError(ValueError):
    """Raised when a shared grounding receipt or its evidence fails validation."""


@dataclass(frozen=True)
class GroundingLookupEvent:
    """Single tile grounding lookup performed by a seat."""

    seat_id: str
    tile_id: str
    tile_digest: str
    cache_hit: bool
    dirty_invalidated: bool = False
    vision_call_executed: bool = False
    vision_request_id: str | None = None
    vision_cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "tile_id": self.tile_id,
            "tile_digest": self.tile_digest,
            "cache_hit": self.cache_hit,
            "dirty_invalidated": self.dirty_invalidated,
            "vision_call_executed": self.vision_call_executed,
            "vision_request_id": self.vision_request_id,
            "vision_cost_usd": self.vision_cost_usd,
        }


@dataclass(frozen=True)
class LiveCaptureEvidence:
    """Evidence tying a receipt to a live-verified capture."""

    capture_receipt_id: str
    captured_at_utc: str
    frame_digest: str
    hosted_request_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "capture_receipt_id": self.capture_receipt_id,
            "captured_at_utc": self.captured_at_utc,
            "frame_digest": self.frame_digest,
            "hosted_request_ids": list(self.hosted_request_ids),
        }


@dataclass(frozen=True)
class HostedJevAttribution:
    """Hosted Jev billing and execution attribution for vision calls."""

    model: str = HOSTED_JEV_MODEL
    execution_mode: str = "hosted"
    billed_calls: int = 0
    attributed_cost_usd: float = 0.0
    request_ids: tuple[str, ...] = ()
    is_local_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "execution_mode": self.execution_mode,
            "billed_calls": self.billed_calls,
            "attributed_cost_usd": self.attributed_cost_usd,
            "request_ids": list(self.request_ids),
            "is_local_only": self.is_local_only,
        }


@dataclass(frozen=True)
class SharedGroundingReceipt:
    """Canonical summary receipt for shared grounding cache activity."""

    schema_version: str
    honesty_tier: str
    total_lookups: int
    cache_hits: int
    cache_misses: int
    dirty_invalidations: int
    clean_reuses: int
    unique_seats: int
    unique_tiles: int
    vision_calls_executed: int
    vision_calls_saved: int
    cache_hit_ratio: float
    dirty_reuse_ratio: float
    superlinear_reuse_factor: float
    roi_ratio: float
    jev_attribution: dict[str, Any]
    live_evidence: dict[str, Any] | None
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "honesty_tier": self.honesty_tier,
            "total_lookups": self.total_lookups,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "dirty_invalidations": self.dirty_invalidations,
            "clean_reuses": self.clean_reuses,
            "unique_seats": self.unique_seats,
            "unique_tiles": self.unique_tiles,
            "vision_calls_executed": self.vision_calls_executed,
            "vision_calls_saved": self.vision_calls_saved,
            "cache_hit_ratio": self.cache_hit_ratio,
            "dirty_reuse_ratio": self.dirty_reuse_ratio,
            "superlinear_reuse_factor": self.superlinear_reuse_factor,
            "roi_ratio": self.roi_ratio,
            "jev_attribution": self.jev_attribution,
            "live_evidence": self.live_evidence,
            "receipt_sha256": self.receipt_sha256,
        }


def _compact_sorted_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), sort_keys=True, separators=(",", ":"))


def _require_non_blank_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReceiptValidationError(f"{field_name} must be a non-empty string")
    return value


def canonical_receipt_digest(payload: Mapping[str, Any]) -> str:
    """Compute SHA-256 hex digest of sorted-key compact JSON excluding receipt_sha256."""
    filtered = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    encoded = _compact_sorted_json(filtered).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_live_evidence(
    evidence: LiveCaptureEvidence | Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Validate live capture evidence required for live_verified receipts."""
    if evidence is None:
        raise ReceiptValidationError("live_evidence is required for live_verified receipts")

    raw = evidence.to_dict() if isinstance(evidence, LiveCaptureEvidence) else dict(evidence)
    capture_receipt_id = _require_non_blank_str(
        raw.get("capture_receipt_id"), "live_evidence.capture_receipt_id"
    )
    captured_at_utc = _require_non_blank_str(
        raw.get("captured_at_utc"), "live_evidence.captured_at_utc"
    )
    frame_digest = _require_non_blank_str(raw.get("frame_digest"), "live_evidence.frame_digest")
    raw_ids = raw.get("hosted_request_ids", ())
    hosted_request_ids = list(raw_ids) if isinstance(raw_ids, (list, tuple)) else []
    return {
        "capture_receipt_id": capture_receipt_id,
        "captured_at_utc": captured_at_utc,
        "frame_digest": frame_digest,
        "hosted_request_ids": hosted_request_ids,
    }


def validate_jev_attribution(
    attribution: HostedJevAttribution | Mapping[str, Any],
    *,
    vision_calls_executed: int,
) -> dict[str, Any]:
    """Validate hosted Jev attribution invariants."""
    raw = (
        attribution.to_dict()
        if isinstance(attribution, HostedJevAttribution)
        else dict(attribution)
    )
    is_local_only = bool(raw.get("is_local_only", False))
    if is_local_only:
        raise ReceiptValidationError("is_local_only must be False for hosted Jev attribution")

    execution_mode = raw.get("execution_mode")
    if execution_mode != "hosted":
        raise ReceiptValidationError(f"execution_mode must be 'hosted', got {execution_mode!r}")

    model = raw.get("model")
    if model != HOSTED_JEV_MODEL:
        raise ReceiptValidationError(f"model must be {HOSTED_JEV_MODEL!r}, got {model!r}")

    billed_calls = int(raw.get("billed_calls", 0))
    attributed_cost_usd = float(raw.get("attributed_cost_usd", 0.0))
    if vision_calls_executed > 0 and (billed_calls <= 0 or attributed_cost_usd <= 0.0):
        raise ReceiptValidationError(
            "vision_calls_executed > 0 requires billed_calls > 0 and attributed_cost_usd > 0.0"
        )

    raw_ids = raw.get("request_ids", ())
    request_ids = list(raw_ids) if isinstance(raw_ids, (list, tuple)) else []
    return {
        "model": model,
        "execution_mode": execution_mode,
        "billed_calls": billed_calls,
        "attributed_cost_usd": attributed_cost_usd,
        "request_ids": request_ids,
        "is_local_only": is_local_only,
    }


def export_receipt_json(receipt: SharedGroundingReceipt | Mapping[str, Any]) -> str:
    """Export a receipt to deterministic compact sorted-key JSON."""
    payload = receipt.to_dict() if isinstance(receipt, SharedGroundingReceipt) else receipt
    return _compact_sorted_json(payload)


def verify_receipt(receipt_or_json: SharedGroundingReceipt | Mapping[str, Any] | str) -> bool:
    """Verify schema, honesty tier, evidence, Jev attribution, and SHA-256 digest."""
    if isinstance(receipt_or_json, str):
        try:
            payload = json.loads(receipt_or_json)
        except json.JSONDecodeError as exc:
            raise ReceiptValidationError(f"Invalid receipt JSON: {exc}") from exc
        if not isinstance(payload, Mapping):
            raise ReceiptValidationError("Receipt JSON must decode to an object")
    elif isinstance(receipt_or_json, SharedGroundingReceipt):
        payload = receipt_or_json.to_dict()
    else:
        payload = dict(receipt_or_json)

    schema_version = payload.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        raise ReceiptValidationError(
            f"Unsupported schema_version: expected {SCHEMA_VERSION!r}, got {schema_version!r}"
        )

    honesty_tier = payload.get("honesty_tier")
    if honesty_tier not in ALLOWED_HONESTY_TIERS:
        raise ReceiptValidationError(
            f"Invalid honesty_tier: expected one of {ALLOWED_HONESTY_TIERS}, got {honesty_tier!r}"
        )

    if honesty_tier == "live_verified":
        validate_live_evidence(payload.get("live_evidence"))

    jev_attribution = payload.get("jev_attribution")
    if not isinstance(jev_attribution, Mapping):
        raise ReceiptValidationError("jev_attribution must be a mapping")
    vision_calls_executed = int(payload.get("vision_calls_executed", 0))
    validate_jev_attribution(jev_attribution, vision_calls_executed=vision_calls_executed)

    recorded_digest = payload.get("receipt_sha256")
    expected_digest = canonical_receipt_digest(payload)
    if not isinstance(recorded_digest, str) or recorded_digest != expected_digest:
        raise ReceiptValidationError("receipt_sha256 does not match canonical receipt digest")

    return True


class SharedGroundingCacheTracker:
    """Tracks shared tile grounding lookups and builds verifiable receipts."""

    def __init__(self) -> None:
        self._tile_digests: dict[str, str] = {}
        self._events: list[GroundingLookupEvent] = []

    def record_lookup(
        self,
        seat_id: str,
        tile_id: str,
        tile_digest: str,
        *,
        vision_request_id: str | None = None,
        vision_cost_usd: float = 0.0,
    ) -> GroundingLookupEvent:
        """Record a seat's grounding lookup for a tile digest."""
        if tile_id not in self._tile_digests:
            self._tile_digests[tile_id] = tile_digest
            event = GroundingLookupEvent(
                seat_id=seat_id,
                tile_id=tile_id,
                tile_digest=tile_digest,
                cache_hit=False,
                dirty_invalidated=False,
                vision_call_executed=True,
                vision_request_id=vision_request_id,
                vision_cost_usd=vision_cost_usd,
            )
        elif self._tile_digests[tile_id] != tile_digest:
            self._tile_digests[tile_id] = tile_digest
            event = GroundingLookupEvent(
                seat_id=seat_id,
                tile_id=tile_id,
                tile_digest=tile_digest,
                cache_hit=False,
                dirty_invalidated=True,
                vision_call_executed=True,
                vision_request_id=vision_request_id,
                vision_cost_usd=vision_cost_usd,
            )
        else:
            event = GroundingLookupEvent(
                seat_id=seat_id,
                tile_id=tile_id,
                tile_digest=tile_digest,
                cache_hit=True,
                dirty_invalidated=False,
                vision_call_executed=False,
                vision_request_id=None,
                vision_cost_usd=0.0,
            )

        self._events.append(event)
        return event

    def build_receipt(
        self,
        *,
        honesty_tier: str = "simulated",
        live_evidence: LiveCaptureEvidence | None = None,
        jev_model: str = HOSTED_JEV_MODEL,
        execution_mode: str = "hosted",
        is_local_only: bool = False,
        attributed_cost_usd: float | None = None,
    ) -> SharedGroundingReceipt:
        """Build and validate a tamper-evident SharedGroundingReceipt."""
        if honesty_tier not in ALLOWED_HONESTY_TIERS:
            raise ReceiptValidationError(
                f"Invalid honesty_tier: expected one of {ALLOWED_HONESTY_TIERS}, got {honesty_tier!r}"
            )

        validated_live_evidence: dict[str, Any] | None = None
        if honesty_tier == "live_verified" or live_evidence is not None:
            validated_live_evidence = validate_live_evidence(live_evidence)

        total_lookups = len(self._events)
        cache_hits = sum(1 for e in self._events if e.cache_hit)
        cache_misses = total_lookups - cache_hits
        dirty_invalidations = sum(1 for e in self._events if e.dirty_invalidated)
        clean_reuses = cache_hits
        unique_seats = len({e.seat_id for e in self._events})
        unique_tiles = len({e.tile_id for e in self._events})
        executed_events = [e for e in self._events if e.vision_call_executed]
        vision_calls_executed = len(executed_events)
        vision_calls_saved = cache_hits

        cache_hit_ratio = (cache_hits / total_lookups) if total_lookups else 0.0
        reuse_denom = clean_reuses + dirty_invalidations
        dirty_reuse_ratio = (clean_reuses / reuse_denom) if reuse_denom else 0.0
        superlinear_reuse_factor = (
            (total_lookups / vision_calls_executed) if vision_calls_executed else 0.0
        )
        roi_ratio = (vision_calls_saved / vision_calls_executed) if vision_calls_executed else 0.0

        computed_cost = (
            sum(e.vision_cost_usd for e in executed_events)
            if attributed_cost_usd is None
            else attributed_cost_usd
        )
        request_ids = tuple(
            e.vision_request_id for e in executed_events if e.vision_request_id is not None
        )
        attribution = HostedJevAttribution(
            model=jev_model,
            execution_mode=execution_mode,
            billed_calls=vision_calls_executed,
            attributed_cost_usd=computed_cost,
            request_ids=request_ids,
            is_local_only=is_local_only,
        )
        validated_attribution = validate_jev_attribution(
            attribution, vision_calls_executed=vision_calls_executed
        )

        unsigned_payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "honesty_tier": honesty_tier,
            "total_lookups": total_lookups,
            "cache_hits": cache_hits,
            "cache_misses": cache_misses,
            "dirty_invalidations": dirty_invalidations,
            "clean_reuses": clean_reuses,
            "unique_seats": unique_seats,
            "unique_tiles": unique_tiles,
            "vision_calls_executed": vision_calls_executed,
            "vision_calls_saved": vision_calls_saved,
            "cache_hit_ratio": cache_hit_ratio,
            "dirty_reuse_ratio": dirty_reuse_ratio,
            "superlinear_reuse_factor": superlinear_reuse_factor,
            "roi_ratio": roi_ratio,
            "jev_attribution": validated_attribution,
            "live_evidence": validated_live_evidence,
        }
        receipt_sha256 = canonical_receipt_digest(unsigned_payload)

        return SharedGroundingReceipt(
            schema_version=SCHEMA_VERSION,
            honesty_tier=honesty_tier,
            total_lookups=total_lookups,
            cache_hits=cache_hits,
            cache_misses=cache_misses,
            dirty_invalidations=dirty_invalidations,
            clean_reuses=clean_reuses,
            unique_seats=unique_seats,
            unique_tiles=unique_tiles,
            vision_calls_executed=vision_calls_executed,
            vision_calls_saved=vision_calls_saved,
            cache_hit_ratio=cache_hit_ratio,
            dirty_reuse_ratio=dirty_reuse_ratio,
            superlinear_reuse_factor=superlinear_reuse_factor,
            roi_ratio=roi_ratio,
            jev_attribution=validated_attribution,
            live_evidence=validated_live_evidence,
            receipt_sha256=receipt_sha256,
        )
