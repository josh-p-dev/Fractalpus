"""F4 Spatial UI Memory Graph & Fail-Closed Action Gateway.

Pure Python 3.10+ stdlib-first implementation composing over:
- ``fractalpus.ghost_hands.standing_authority``: ``StandingAuthorityEnvelope``,
  ``IMMUTABLE_HARD_WALLS``, ``BUCKET_A_IMMUTABLE_HARD_WALLS``
- ``fractalpus.ghost_hands.tier_policy``: ``fence_untrusted_web_content``
- ``fractalpus.ghost_hands.gta1_grounding_judge``: ``RoiNormMilli``,
  ``verify_redacted_regions_black``

Design invariants:
- Append-only, TTL-bounded, event-sourced UI element anchor graph.
- NEVER caches raw screenshot bytes, base64 image payloads, or pixel buffers.
- Zero-TOCTOU anchor binding verification: fails closed with ``needs_reobserve``
  on missing, expired, occluded, or drifted anchors.
- Checks all 5 immutable hard walls fail-closed on action, target, context, and
  raw/decoded ``ui_text`` before allowing actuation or vision egress.
- Prompt-injection text wrapped in ``ui_text`` is always fenced via
  ``fence_untrusted_web_content`` and never overrides authority decisions.
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import math
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.gta1_grounding_judge import (
    RoiNormMilli,
    verify_redacted_regions_black,
)
from fractalpus.ghost_hands.standing_authority import (
    BUCKET_A_IMMUTABLE_HARD_WALLS,
    IMMUTABLE_HARD_WALLS,
    StandingAuthorityEnvelope,
)
from fractalpus.ghost_hands.tier_policy import fence_untrusted_web_content

ALLOWED_VISION_PROVENANCES: frozenset[str] = frozenset(
    {
        "isolated_hdesk_hwnd",
        "sandbox_browser_tab",
        "repo_static_asset",
    }
)

VALID_MODALITIES: frozenset[str] = frozenset({"still", "video", "audio"})

FIVE_IMMUTABLE_HARD_WALLS: frozenset[str] = frozenset(
    {
        "captcha_or_turnstile",
        "missing_login_or_mfa",
        "kyc_identity_verification",
        "outbound_financial_spend",
        "secret_keystore_or_private_key_access",
    }
)

if not FIVE_IMMUTABLE_HARD_WALLS.issubset(IMMUTABLE_HARD_WALLS):
    raise RuntimeError(
        "FIVE_IMMUTABLE_HARD_WALLS must be a subset of standing_authority.IMMUTABLE_HARD_WALLS"
    )

_BANNED_IMAGE_KEYS: frozenset[str] = frozenset(
    {
        "screenshot_bytes",
        "raw_screenshot",
        "image_bytes",
        "frame_bytes",
        "png_base64",
        "jpeg_base64",
        "screenshot_b64",
        "raw_image",
        "bitmap_bytes",
        "pixel_buffer",
    }
)

_BANNED_IMAGE_SUBSTRINGS_CASE_SENSITIVE: tuple[str, ...] = (
    "iVBORw0KGgo",
    "/9j/",
    "UklGR",
)

_BANNED_IMAGE_SUBSTRINGS_LOWER: tuple[str, ...] = ("data:image/",)

GatewayStatus = Literal[
    "verified",
    "needs_reobserve",
    "needs_authority",
    "blocked_privacy",
    "rolled_back",
]

__all__ = [
    "ALLOWED_VISION_PROVENANCES",
    "VALID_MODALITIES",
    "FIVE_IMMUTABLE_HARD_WALLS",
    "SpatialElementAnchor",
    "SpatialObservationEvent",
    "OcclusionLayer",
    "ActionAnchorBinding",
    "AnchorQueryResult",
    "ActionGatewayDecision",
    "SpatialUIMemoryGraph",
    "ActionGateway",
    "ATLAS_DESCRIPTOR_LEN",
    "ATLAS_DHASH_HEX_LEN",
    "compute_atlas_anchor_seal",
    "verify_atlas_anchor_seal",
    "AtlasAnchor",
    "AtlasMatchResult",
    "match_atlas_anchor",
    "SpatialVisualAtlas",
    "AtlasHealResult",
    "heal_atlas_anchor",
    "AtlasDecoyStressResult",
    "stress_test_atlas_decoys",
    "compute_grounding_cache_key",
    "compute_cc0_asset_sha256",
    "SharedGroundingEntry",
    "SharedCC0AssetEntry",
    "SharedCacheReuseReceipt",
    "SharedGroundingAssetCache",
]


# ---------------------------------------------------------------------------
# Internal validation & geometry helpers
# ---------------------------------------------------------------------------


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"{name} must be an int (not bool), got {type(value).__name__}: {value!r}"
        )
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _require_positive_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"{name} must be a finite float > 0, got {type(value).__name__}: {value!r}"
        )
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be finite and > 0, got {value!r}")
    return fval


def _require_unit_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"{name} must be a finite float in [0.0, 1.0], got {value!r}"
        )
    fval = float(value)
    if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
        raise ValueError(f"{name} must be finite and in [0.0, 1.0], got {value!r}")
    return fval


def _require_modality(value: Any, name: str = "modality") -> str:
    if not isinstance(value, str) or value not in VALID_MODALITIES:
        raise ValueError(
            f"{name} must be one of {sorted(VALID_MODALITIES)}, got {value!r}"
        )
    return value


def _validate_roi(raw: Any) -> tuple[int, int, int, int]:
    if isinstance(raw, RoiNormMilli):
        return raw.to_tuple()
    return RoiNormMilli.from_tuple(raw).to_tuple()


def _validate_scroll_offset(raw: Any) -> tuple[int, int]:
    if not isinstance(raw, (tuple, list)) or len(raw) != 2:
        raise ValueError(f"scroll_offset must be a 2-tuple/list of ints, got {raw!r}")
    sx = _require_int(raw[0], "scroll_offset[0]")
    sy = _require_int(raw[1], "scroll_offset[1]")
    return (sx, sy)


def _reject_raw_image_payload(value: Any, *, path: str = "root") -> None:
    """Recursively reject raw image bytes, base64 image data, and screenshot keys."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise ValueError(
            f"Raw binary image/buffer payload is forbidden in SpatialUIMemoryGraph at {path}"
        )
    if isinstance(value, str):
        for marker in _BANNED_IMAGE_SUBSTRINGS_CASE_SENSITIVE:
            if marker in value:
                raise ValueError(
                    f"Encoded raw image signature '{marker}' is forbidden at {path}"
                )
        lowered = value.lower()
        for marker in _BANNED_IMAGE_SUBSTRINGS_LOWER:
            if marker in lowered:
                raise ValueError(
                    f"Encoded image data URL '{marker}' is forbidden at {path}"
                )
        return
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key_str = str(raw_key)
            key_norm = key_str.strip().lower()
            if key_norm in _BANNED_IMAGE_KEYS:
                raise ValueError(
                    f"Forbidden raw screenshot key '{key_str}' at {path}.{key_str}"
                )
            _reject_raw_image_payload(raw_key, path=f"{path}.<key:{key_str}>")
            _reject_raw_image_payload(item, path=f"{path}.{key_str}")
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _reject_raw_image_payload(item, path=f"{path}[{idx}]")


def _roi_center(roi: tuple[int, int, int, int]) -> tuple[int, int]:
    return ((roi[0] + roi[2]) // 2, (roi[1] + roi[3]) // 2)


def _roi_intersects(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _default_element_fingerprint(
    window_id: str,
    semantic_object_id: str,
    roi_norm_milli: tuple[int, int, int, int],
    layout_version: int,
    frame_hash: str,
) -> str:
    seed = json.dumps(
        {
            "window_id": window_id,
            "semantic_object_id": semantic_object_id,
            "roi_norm_milli": list(roi_norm_milli),
            "layout_version": layout_version,
            "frame_hash": frame_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _compute_receipt_hash(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _now_monotonic_ms(now_ms: int | None) -> int:
    if now_ms is None:
        return int(time.monotonic() * 1000)
    return _require_int(now_ms, "now_ms", min_value=0)


# ---------------------------------------------------------------------------
# Public immutable data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SpatialElementAnchor:
    """TTL-bounded spatial anchor for a semantic UI element."""

    semantic_object_id: str
    element_fingerprint: str
    window_id: str
    observation_id: str
    layout_version: int
    frame_hash: str
    modality: str
    roi_norm_milli: tuple[int, int, int, int]
    dpi_scale: float
    scroll_offset: tuple[int, int]
    displacement_dx: int
    displacement_dy: int
    landmark_stability: float
    occluded: bool
    modal_depth: int
    created_monotonic_ms: int
    ttl_ms: int
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "semantic_object_id",
            _require_non_empty_str(self.semantic_object_id, "semantic_object_id"),
        )
        object.__setattr__(
            self,
            "element_fingerprint",
            _require_non_empty_str(self.element_fingerprint, "element_fingerprint"),
        )
        object.__setattr__(
            self,
            "window_id",
            _require_non_empty_str(self.window_id, "window_id"),
        )
        object.__setattr__(
            self,
            "observation_id",
            _require_non_empty_str(self.observation_id, "observation_id"),
        )
        object.__setattr__(
            self,
            "layout_version",
            _require_int(self.layout_version, "layout_version", min_value=0),
        )
        object.__setattr__(
            self,
            "frame_hash",
            _require_non_empty_str(self.frame_hash, "frame_hash"),
        )
        object.__setattr__(self, "modality", _require_modality(self.modality))
        object.__setattr__(
            self, "roi_norm_milli", _validate_roi(self.roi_norm_milli)
        )
        object.__setattr__(
            self,
            "dpi_scale",
            _require_positive_finite_float(self.dpi_scale, "dpi_scale"),
        )
        object.__setattr__(
            self,
            "scroll_offset",
            _validate_scroll_offset(self.scroll_offset),
        )
        object.__setattr__(
            self,
            "displacement_dx",
            _require_int(self.displacement_dx, "displacement_dx"),
        )
        object.__setattr__(
            self,
            "displacement_dy",
            _require_int(self.displacement_dy, "displacement_dy"),
        )
        object.__setattr__(
            self,
            "landmark_stability",
            _require_unit_float(self.landmark_stability, "landmark_stability"),
        )
        if not isinstance(self.occluded, bool):
            raise ValueError(f"occluded must be a bool, got {self.occluded!r}")
        object.__setattr__(
            self,
            "modal_depth",
            _require_int(self.modal_depth, "modal_depth", min_value=0),
        )
        object.__setattr__(
            self,
            "created_monotonic_ms",
            _require_int(self.created_monotonic_ms, "created_monotonic_ms", min_value=0),
        )
        object.__setattr__(
            self,
            "ttl_ms",
            _require_int(self.ttl_ms, "ttl_ms", min_value=1),
        )
        if not isinstance(self.metadata, Mapping):
            raise TypeError(
                f"metadata must be a mapping, got {type(self.metadata).__name__}"
            )
        meta_copy = dict(self.metadata)
        _reject_raw_image_payload(meta_copy, path="SpatialElementAnchor.metadata")
        object.__setattr__(self, "metadata", meta_copy)

    def to_dict(self) -> dict[str, Any]:
        return {
            "semantic_object_id": self.semantic_object_id,
            "element_fingerprint": self.element_fingerprint,
            "window_id": self.window_id,
            "observation_id": self.observation_id,
            "layout_version": self.layout_version,
            "frame_hash": self.frame_hash,
            "modality": self.modality,
            "roi_norm_milli": list(self.roi_norm_milli),
            "dpi_scale": self.dpi_scale,
            "scroll_offset": list(self.scroll_offset),
            "displacement_dx": self.displacement_dx,
            "displacement_dy": self.displacement_dy,
            "landmark_stability": self.landmark_stability,
            "occluded": self.occluded,
            "modal_depth": self.modal_depth,
            "created_monotonic_ms": self.created_monotonic_ms,
            "ttl_ms": self.ttl_ms,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SpatialObservationEvent:
    """Immutable append-only event record for the spatial memory graph."""

    event_id: str
    event_kind: str
    observation_id: str
    window_id: str
    layout_version: int
    frame_hash: str
    timestamp_ms: int
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "event_id", _require_non_empty_str(self.event_id, "event_id")
        )
        object.__setattr__(
            self, "event_kind", _require_non_empty_str(self.event_kind, "event_kind")
        )
        object.__setattr__(
            self,
            "observation_id",
            _require_non_empty_str(self.observation_id, "observation_id"),
        )
        object.__setattr__(
            self, "window_id", _require_non_empty_str(self.window_id, "window_id")
        )
        object.__setattr__(
            self,
            "layout_version",
            _require_int(self.layout_version, "layout_version", min_value=0),
        )
        object.__setattr__(
            self, "frame_hash", _require_non_empty_str(self.frame_hash, "frame_hash")
        )
        object.__setattr__(
            self,
            "timestamp_ms",
            _require_int(self.timestamp_ms, "timestamp_ms", min_value=0),
        )
        if not isinstance(self.payload, Mapping):
            raise ValueError(
                f"payload must be a mapping, got {type(self.payload).__name__}"
            )
        payload_copy = dict(self.payload)
        _reject_raw_image_payload(payload_copy, path="SpatialObservationEvent.payload")
        object.__setattr__(self, "payload", payload_copy)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_kind": self.event_kind,
            "observation_id": self.observation_id,
            "window_id": self.window_id,
            "layout_version": self.layout_version,
            "frame_hash": self.frame_hash,
            "timestamp_ms": self.timestamp_ms,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class OcclusionLayer:
    """Modal/popup occlusion layer bound to a window."""

    layer_id: str
    window_id: str
    roi_norm_milli: tuple[int, int, int, int]
    z_index: int = 1
    active: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "layer_id", _require_non_empty_str(self.layer_id, "layer_id")
        )
        object.__setattr__(
            self, "window_id", _require_non_empty_str(self.window_id, "window_id")
        )
        object.__setattr__(
            self, "roi_norm_milli", _validate_roi(self.roi_norm_milli)
        )
        object.__setattr__(
            self, "z_index", _require_int(self.z_index, "z_index")
        )
        if not isinstance(self.active, bool):
            raise ValueError(f"active must be a bool, got {self.active!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "window_id": self.window_id,
            "roi_norm_milli": list(self.roi_norm_milli),
            "z_index": self.z_index,
            "active": self.active,
        }


@dataclass(frozen=True)
class ActionAnchorBinding:
    """Zero-TOCTOU binding checked before authorizing any UI actuation."""

    semantic_object_id: str
    window_id: str
    layout_version: int
    frame_hash: str
    modality: str
    expected_roi_norm_milli: tuple[int, int, int, int] | None = None
    expected_dpi_scale: float | None = None
    expected_scroll_offset: tuple[int, int] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "semantic_object_id",
            _require_non_empty_str(self.semantic_object_id, "semantic_object_id"),
        )
        object.__setattr__(
            self, "window_id", _require_non_empty_str(self.window_id, "window_id")
        )
        object.__setattr__(
            self,
            "layout_version",
            _require_int(self.layout_version, "layout_version", min_value=0),
        )
        object.__setattr__(
            self, "frame_hash", _require_non_empty_str(self.frame_hash, "frame_hash")
        )
        object.__setattr__(self, "modality", _require_modality(self.modality))
        if self.expected_roi_norm_milli is not None:
            object.__setattr__(
                self,
                "expected_roi_norm_milli",
                _validate_roi(self.expected_roi_norm_milli),
            )
        if self.expected_dpi_scale is not None:
            object.__setattr__(
                self,
                "expected_dpi_scale",
                _require_positive_finite_float(
                    self.expected_dpi_scale, "expected_dpi_scale"
                ),
            )
        if self.expected_scroll_offset is not None:
            object.__setattr__(
                self,
                "expected_scroll_offset",
                _validate_scroll_offset(self.expected_scroll_offset),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "semantic_object_id": self.semantic_object_id,
            "window_id": self.window_id,
            "layout_version": self.layout_version,
            "frame_hash": self.frame_hash,
            "modality": self.modality,
            "expected_roi_norm_milli": (
                list(self.expected_roi_norm_milli)
                if self.expected_roi_norm_milli is not None
                else None
            ),
            "expected_dpi_scale": self.expected_dpi_scale,
            "expected_scroll_offset": (
                list(self.expected_scroll_offset)
                if self.expected_scroll_offset is not None
                else None
            ),
        }


@dataclass(frozen=True)
class AnchorQueryResult:
    """Result of querying or verifying a spatial UI anchor."""

    found: bool
    fresh: bool
    status: str
    reason: str
    anchor: SpatialElementAnchor | None
    displacement: tuple[int, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "fresh": self.fresh,
            "status": self.status,
            "reason": self.reason,
            "anchor": self.anchor.to_dict() if self.anchor is not None else None,
            "displacement": list(self.displacement),
        }


@dataclass(frozen=True)
class ActionGatewayDecision:
    """Decision returned by :class:`ActionGateway`."""

    status: GatewayStatus
    allowed: bool
    next_action: str
    hard_wall_triggered: str | None
    reason: str
    receipt_hash: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "allowed": self.allowed,
            "next_action": self.next_action,
            "hard_wall_triggered": self.hard_wall_triggered,
            "reason": self.reason,
            "receipt_hash": self.receipt_hash,
            "details": dict(self.details),
        }


# ---------------------------------------------------------------------------
# Spatial UI Memory Graph
# ---------------------------------------------------------------------------


class SpatialUIMemoryGraph:
    """Append-only, TTL-bounded, event-sourced UI element anchor graph.

    Never stores raw screenshots, image byte buffers, or base64 image payloads.
    """

    def __init__(
        self,
        *,
        default_ttl_ms: int = 30_000,
        max_events: int = 500,
        max_roi_drift_milli: int = 0,
    ) -> None:
        self.default_ttl_ms = _require_int(
            default_ttl_ms, "default_ttl_ms", min_value=1
        )
        self.max_events = _require_int(max_events, "max_events", min_value=1)
        self.max_roi_drift_milli = _require_int(
            max_roi_drift_milli, "max_roi_drift_milli", min_value=0
        )
        self._anchors: dict[tuple[str, str], SpatialElementAnchor] = {}
        self._window_state: dict[str, dict[str, Any]] = {}
        self._overlays: dict[str, dict[str, OcclusionLayer]] = {}
        self._events: list[SpatialObservationEvent] = []
        self._event_seq: int = 0

    @property
    def events(self) -> tuple[SpatialObservationEvent, ...]:
        """Read-only tuple of recorded observation events."""
        return tuple(self._events)

    @property
    def active_overlays(self) -> dict[str, tuple[OcclusionLayer, ...]]:
        """Read-only snapshot of active occlusion overlays keyed by ``window_id``."""
        result: dict[str, tuple[OcclusionLayer, ...]] = {}
        for window_id, layers in self._overlays.items():
            active_layers = tuple(
                layer for layer in layers.values() if layer.active
            )
            if active_layers:
                result[window_id] = active_layers
        return result

    def _append_event(
        self,
        *,
        event_kind: str,
        observation_id: str,
        window_id: str,
        layout_version: int,
        frame_hash: str,
        timestamp_ms: int,
        payload: Mapping[str, Any],
    ) -> SpatialObservationEvent:
        self._event_seq += 1
        event = SpatialObservationEvent(
            event_id=f"evt_{self._event_seq:08d}",
            event_kind=event_kind,
            observation_id=observation_id,
            window_id=window_id,
            layout_version=layout_version,
            frame_hash=frame_hash,
            timestamp_ms=timestamp_ms,
            payload=dict(payload),
        )
        self._events.append(event)
        if len(self._events) > self.max_events:
            del self._events[: len(self._events) - self.max_events]
        return event

    def _compute_occlusion(
        self,
        window_id: str,
        roi_norm_milli: tuple[int, int, int, int],
    ) -> tuple[bool, int]:
        layers = self._overlays.get(window_id)
        if not layers:
            return (False, 0)
        depth = 0
        for layer in layers.values():
            if layer.active and _roi_intersects(roi_norm_milli, layer.roi_norm_milli):
                depth += 1
        return (depth > 0, depth)

    def _parse_overlay_entry(
        self,
        window_id: str,
        entry: OcclusionLayer | Mapping[str, Any],
    ) -> OcclusionLayer:
        if isinstance(entry, OcclusionLayer):
            if entry.window_id != window_id:
                return OcclusionLayer(
                    layer_id=entry.layer_id,
                    window_id=window_id,
                    roi_norm_milli=entry.roi_norm_milli,
                    z_index=entry.z_index,
                    active=entry.active,
                )
            return entry
        if not isinstance(entry, Mapping):
            raise ValueError(
                f"modal_overlay entry must be OcclusionLayer or mapping, got {type(entry).__name__}"
            )
        _reject_raw_image_payload(entry, path="modal_overlay")
        return OcclusionLayer(
            layer_id=entry["layer_id"],
            window_id=window_id,
            roi_norm_milli=entry["roi_norm_milli"],
            z_index=entry.get("z_index", 1),
            active=entry.get("active", True),
        )

    def _refresh_window_anchors_after_overlay_change(
        self,
        window_id: str,
        new_layout_version: int,
    ) -> int:
        updated_count = 0
        for key, anchor in list(self._anchors.items()):
            if key[0] != window_id:
                continue
            occluded, modal_depth = self._compute_occlusion(
                window_id, anchor.roi_norm_milli
            )
            self._anchors[key] = SpatialElementAnchor(
                semantic_object_id=anchor.semantic_object_id,
                element_fingerprint=anchor.element_fingerprint,
                window_id=anchor.window_id,
                observation_id=anchor.observation_id,
                layout_version=new_layout_version,
                frame_hash=anchor.frame_hash,
                modality=anchor.modality,
                roi_norm_milli=anchor.roi_norm_milli,
                dpi_scale=anchor.dpi_scale,
                scroll_offset=anchor.scroll_offset,
                displacement_dx=anchor.displacement_dx,
                displacement_dy=anchor.displacement_dy,
                landmark_stability=anchor.landmark_stability,
                occluded=occluded,
                modal_depth=modal_depth,
                created_monotonic_ms=anchor.created_monotonic_ms,
                ttl_ms=anchor.ttl_ms,
                metadata=dict(anchor.metadata),
            )
            updated_count += 1
        return updated_count

    def upsert_observation(
        self,
        observation_id: str,
        window_id: str,
        frame_hash: str,
        layout_version: int,
        elements: Sequence[Mapping[str, Any]],
        *,
        modal_overlays: Sequence[OcclusionLayer | Mapping[str, Any]] = (),
        dpi_scale: float = 1.0,
        scroll_offset: tuple[int, int] = (0, 0),
        modality: str = "still",
        ttl_ms: int | None = None,
        now_ms: int | None = None,
    ) -> list[SpatialElementAnchor]:
        """Record a new UI observation and update semantic element anchors."""
        obs_id = _require_non_empty_str(observation_id, "observation_id")
        win_id = _require_non_empty_str(window_id, "window_id")
        fhash = _require_non_empty_str(frame_hash, "frame_hash")
        lver = _require_int(layout_version, "layout_version", min_value=0)
        eff_dpi = _require_positive_finite_float(dpi_scale, "dpi_scale")
        eff_scroll = _validate_scroll_offset(scroll_offset)
        eff_modality = _require_modality(modality)
        eff_ttl = (
            self.default_ttl_ms
            if ttl_ms is None
            else _require_int(ttl_ms, "ttl_ms", min_value=1)
        )
        eff_now = _now_monotonic_ms(now_ms)

        _reject_raw_image_payload(elements, path="elements")
        _reject_raw_image_payload(modal_overlays, path="modal_overlays")

        if modal_overlays:
            new_layers: dict[str, OcclusionLayer] = {}
            for raw_overlay in modal_overlays:
                layer = self._parse_overlay_entry(win_id, raw_overlay)
                new_layers[layer.layer_id] = layer
            self._overlays[win_id] = new_layers

        prev_state = self._window_state.get(win_id)
        window_shifted = prev_state is not None and (
            prev_state["frame_hash"] != fhash
            or prev_state["layout_version"] != lver
            or not math.isclose(prev_state["dpi_scale"], eff_dpi, rel_tol=0.0, abs_tol=1e-9)
            or tuple(prev_state["scroll_offset"]) != eff_scroll
        )

        observed_ids: set[str] = set()
        upserted: list[SpatialElementAnchor] = []

        for idx, elem in enumerate(elements):
            if not isinstance(elem, Mapping):
                raise ValueError(
                    f"elements[{idx}] must be a mapping, got {type(elem).__name__}"
                )
            sem_id = _require_non_empty_str(
                elem.get("semantic_object_id"), f"elements[{idx}].semantic_object_id"
            )
            roi = _validate_roi(elem.get("roi_norm_milli"))
            raw_fp = elem.get("element_fingerprint")
            fingerprint = (
                raw_fp.strip()
                if isinstance(raw_fp, str) and raw_fp.strip()
                else _default_element_fingerprint(win_id, sem_id, roi, lver, fhash)
            )
            raw_meta = elem.get("metadata")
            metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
            _reject_raw_image_payload(metadata, path=f"elements[{idx}].metadata")

            prior = self._anchors.get((win_id, sem_id))
            if prior is not None:
                old_cx, old_cy = _roi_center(prior.roi_norm_milli)
                new_cx, new_cy = _roi_center(roi)
                dx = new_cx - old_cx
                dy = new_cy - old_cy
                dist = max(abs(dx), abs(dy))
                if lver == prior.layout_version and dist <= 10:
                    stability = min(1.0, round(prior.landmark_stability + 0.1, 4))
                elif lver != prior.layout_version or dist > 50:
                    stability = max(0.0, round(prior.landmark_stability - 0.15, 4))
                else:
                    stability = max(0.0, min(1.0, round(prior.landmark_stability - 0.05, 4)))
            else:
                dx = 0
                dy = 0
                stability = 0.7

            occluded, modal_depth = self._compute_occlusion(win_id, roi)

            anchor = SpatialElementAnchor(
                semantic_object_id=sem_id,
                element_fingerprint=fingerprint,
                window_id=win_id,
                observation_id=obs_id,
                layout_version=lver,
                frame_hash=fhash,
                modality=eff_modality,
                roi_norm_milli=roi,
                dpi_scale=eff_dpi,
                scroll_offset=eff_scroll,
                displacement_dx=dx,
                displacement_dy=dy,
                landmark_stability=stability,
                occluded=occluded,
                modal_depth=modal_depth,
                created_monotonic_ms=eff_now,
                ttl_ms=eff_ttl,
                metadata=metadata,
            )
            self._anchors[(win_id, sem_id)] = anchor
            observed_ids.add(sem_id)
            upserted.append(anchor)

        evicted_count = 0
        if window_shifted:
            for key in list(self._anchors.keys()):
                if key[0] == win_id and key[1] not in observed_ids:
                    del self._anchors[key]
                    evicted_count += 1

        self._window_state[win_id] = {
            "frame_hash": fhash,
            "layout_version": lver,
            "dpi_scale": eff_dpi,
            "scroll_offset": list(eff_scroll),
            "modality": eff_modality,
            "last_observation_id": obs_id,
            "last_timestamp_ms": eff_now,
        }

        self._append_event(
            event_kind="observation_upsert",
            observation_id=obs_id,
            window_id=win_id,
            layout_version=lver,
            frame_hash=fhash,
            timestamp_ms=eff_now,
            payload={
                "element_count": len(upserted),
                "evicted_count": evicted_count,
                "window_shifted": window_shifted,
                "dpi_scale": eff_dpi,
                "scroll_offset": list(eff_scroll),
                "modality": eff_modality,
                "active_overlay_count": sum(
                    1
                    for layer in self._overlays.get(win_id, {}).values()
                    if layer.active
                ),
            },
        )
        return upserted

    def push_modal_overlay(
        self,
        window_id: str,
        layer_id: str,
        roi_norm_milli: tuple[int, int, int, int],
        *,
        z_index: int = 1,
        now_ms: int | None = None,
    ) -> OcclusionLayer:
        """Push or update an active modal occlusion overlay for ``window_id``."""
        win_id = _require_non_empty_str(window_id, "window_id")
        eff_now = _now_monotonic_ms(now_ms)
        layer = OcclusionLayer(
            layer_id=layer_id,
            window_id=win_id,
            roi_norm_milli=roi_norm_milli,
            z_index=z_index,
            active=True,
        )
        self._overlays.setdefault(win_id, {})[layer.layer_id] = layer

        state = self._window_state.setdefault(
            win_id,
            {
                "frame_hash": "overlay_init",
                "layout_version": 0,
                "dpi_scale": 1.0,
                "scroll_offset": [0, 0],
                "modality": "still",
                "last_observation_id": f"overlay_{layer.layer_id}",
                "last_timestamp_ms": eff_now,
            },
        )
        new_lver = int(state["layout_version"]) + 1
        state["layout_version"] = new_lver
        state["last_timestamp_ms"] = eff_now

        updated_count = self._refresh_window_anchors_after_overlay_change(
            win_id, new_lver
        )
        self._append_event(
            event_kind="modal_overlay_push",
            observation_id=f"overlay_push_{layer.layer_id}_{new_lver}",
            window_id=win_id,
            layout_version=new_lver,
            frame_hash=str(state["frame_hash"]),
            timestamp_ms=eff_now,
            payload={
                "layer_id": layer.layer_id,
                "roi_norm_milli": list(layer.roi_norm_milli),
                "z_index": layer.z_index,
                "updated_anchor_count": updated_count,
            },
        )
        return layer

    def pop_modal_overlay(
        self,
        window_id: str,
        layer_id: str,
        *,
        now_ms: int | None = None,
    ) -> OcclusionLayer | None:
        """Remove an active modal occlusion overlay for ``window_id``."""
        win_id = _require_non_empty_str(window_id, "window_id")
        lid = _require_non_empty_str(layer_id, "layer_id")
        layers = self._overlays.get(win_id)
        if not layers or lid not in layers:
            return None

        removed = layers.pop(lid)
        if not layers:
            self._overlays.pop(win_id, None)
        inactive_layer = OcclusionLayer(
            layer_id=removed.layer_id,
            window_id=removed.window_id,
            roi_norm_milli=removed.roi_norm_milli,
            z_index=removed.z_index,
            active=False,
        )

        eff_now = _now_monotonic_ms(now_ms)
        state = self._window_state.setdefault(
            win_id,
            {
                "frame_hash": "overlay_init",
                "layout_version": 0,
                "dpi_scale": 1.0,
                "scroll_offset": [0, 0],
                "modality": "still",
                "last_observation_id": f"overlay_pop_{lid}",
                "last_timestamp_ms": eff_now,
            },
        )
        new_lver = int(state["layout_version"]) + 1
        state["layout_version"] = new_lver
        state["last_timestamp_ms"] = eff_now

        updated_count = self._refresh_window_anchors_after_overlay_change(
            win_id, new_lver
        )
        self._append_event(
            event_kind="modal_overlay_pop",
            observation_id=f"overlay_pop_{lid}_{new_lver}",
            window_id=win_id,
            layout_version=new_lver,
            frame_hash=str(state["frame_hash"]),
            timestamp_ms=eff_now,
            payload={
                "layer_id": lid,
                "updated_anchor_count": updated_count,
            },
        )
        return inactive_layer

    def query_anchor(
        self,
        semantic_object_id: str,
        *,
        window_id: str | None = None,
        expected_layout_version: int | None = None,
        expected_frame_hash: str | None = None,
        expected_modality: str | None = None,
        now_ms: int | None = None,
    ) -> AnchorQueryResult:
        """Query an anchor fail-closed: stale/expired/mismatched/occluded -> ``needs_reobserve``."""
        sem_id = _require_non_empty_str(semantic_object_id, "semantic_object_id")
        eff_now = _now_monotonic_ms(now_ms)

        anchor: SpatialElementAnchor | None = None
        if window_id is not None:
            anchor = self._anchors.get((window_id, sem_id))
        else:
            candidates = [
                a for (_, sid), a in self._anchors.items() if sid == sem_id
            ]
            if candidates:
                candidates.sort(
                    key=lambda a: (a.created_monotonic_ms, a.layout_version),
                    reverse=True,
                )
                anchor = candidates[0]

        if anchor is None:
            return AnchorQueryResult(
                found=False,
                fresh=False,
                status="needs_reobserve",
                reason="anchor_not_found",
                anchor=None,
                displacement=(0, 0),
            )

        disp = (anchor.displacement_dx, anchor.displacement_dy)

        if (eff_now - anchor.created_monotonic_ms) >= anchor.ttl_ms:
            return AnchorQueryResult(
                found=True,
                fresh=False,
                status="needs_reobserve",
                reason="anchor_expired",
                anchor=anchor,
                displacement=disp,
            )
        if expected_layout_version is not None and anchor.layout_version != expected_layout_version:
            return AnchorQueryResult(
                found=True,
                fresh=False,
                status="needs_reobserve",
                reason="layout_version_mismatch",
                anchor=anchor,
                displacement=disp,
            )
        if expected_frame_hash is not None and anchor.frame_hash != expected_frame_hash:
            return AnchorQueryResult(
                found=True,
                fresh=False,
                status="needs_reobserve",
                reason="frame_hash_mismatch",
                anchor=anchor,
                displacement=disp,
            )
        if expected_modality is not None and anchor.modality != expected_modality:
            return AnchorQueryResult(
                found=True,
                fresh=False,
                status="needs_reobserve",
                reason="modality_mismatch",
                anchor=anchor,
                displacement=disp,
            )
        if anchor.occluded:
            return AnchorQueryResult(
                found=True,
                fresh=False,
                status="needs_reobserve",
                reason="anchor_occluded",
                anchor=anchor,
                displacement=disp,
            )

        return AnchorQueryResult(
            found=True,
            fresh=True,
            status="verified",
            reason="verified",
            anchor=anchor,
            displacement=disp,
        )

    def verify_anchor_binding(
        self,
        binding: ActionAnchorBinding,
        *,
        now_ms: int | None = None,
    ) -> AnchorQueryResult:
        """Fail-closed zero-TOCTOU verification of an :class:`ActionAnchorBinding`."""
        result = self.query_anchor(
            binding.semantic_object_id,
            window_id=binding.window_id,
            expected_layout_version=binding.layout_version,
            expected_frame_hash=binding.frame_hash,
            expected_modality=binding.modality,
            now_ms=now_ms,
        )
        if not result.fresh or result.anchor is None:
            return result

        anchor = result.anchor
        if binding.expected_dpi_scale is not None and not math.isclose(
            anchor.dpi_scale, binding.expected_dpi_scale, rel_tol=0.0, abs_tol=1e-6
        ):
            return AnchorQueryResult(
                found=True,
                fresh=False,
                status="needs_reobserve",
                reason="dpi_scale_mismatch",
                anchor=anchor,
                displacement=result.displacement,
            )
        if (
            binding.expected_scroll_offset is not None
            and anchor.scroll_offset != binding.expected_scroll_offset
        ):
            return AnchorQueryResult(
                found=True,
                fresh=False,
                status="needs_reobserve",
                reason="scroll_offset_mismatch",
                anchor=anchor,
                displacement=result.displacement,
            )
        if binding.expected_roi_norm_milli is not None:
            drift = max(
                abs(a - b)
                for a, b in zip(
                    anchor.roi_norm_milli, binding.expected_roi_norm_milli
                )
            )
            if drift > self.max_roi_drift_milli:
                return AnchorQueryResult(
                    found=True,
                    fresh=False,
                    status="needs_reobserve",
                    reason=f"roi_drift_exceeded:{drift}>{self.max_roi_drift_milli}",
                    anchor=anchor,
                    displacement=result.displacement,
                )

        return result

    def apply_drift_heal(
        self,
        *,
        semantic_object_id: str,
        window_id: str,
        new_roi_norm_milli: tuple[int, int, int, int],
        dpi_scale: float,
        drift_receipt: Mapping[str, Any],
        anchor_metadata: Mapping[str, Any] | None = None,
        frame_hash: str | None = None,
        now_ms: int | None = None,
    ) -> SpatialElementAnchor:
        """Atomically update an anchor with a versioned drift-healing receipt."""
        sem_id = _require_non_empty_str(semantic_object_id, "semantic_object_id")
        win_id = _require_non_empty_str(window_id, "window_id")
        roi = _validate_roi(new_roi_norm_milli)
        eff_dpi = _require_positive_finite_float(dpi_scale, "dpi_scale")
        eff_now = _now_monotonic_ms(now_ms)

        receipt_copy = dict(drift_receipt)
        _reject_raw_image_payload(receipt_copy, path="apply_drift_heal.drift_receipt")

        extra_meta = dict(anchor_metadata) if isinstance(anchor_metadata, Mapping) else {}
        _reject_raw_image_payload(extra_meta, path="apply_drift_heal.anchor_metadata")

        prior = self._anchors.get((win_id, sem_id))
        win_state = self._window_state.get(win_id)
        if prior is not None:
            old_cx, old_cy = _roi_center(prior.roi_norm_milli)
            new_cx, new_cy = _roi_center(roi)
            dx = new_cx - old_cx
            dy = new_cy - old_cy
            new_lver = max(
                prior.layout_version + 1,
                int(win_state["layout_version"]) + 1 if win_state else prior.layout_version + 1,
            )
            eff_fhash = frame_hash or prior.frame_hash
            eff_modality = prior.modality
            eff_scroll = prior.scroll_offset
            eff_ttl = prior.ttl_ms
            merged_meta = dict(prior.metadata)
            stability = min(1.0, max(0.5, round(prior.landmark_stability, 4)))
            fingerprint = str(
                extra_meta.get("visual_fingerprint") or prior.element_fingerprint
            )
        else:
            dx = 0
            dy = 0
            new_lver = int(win_state["layout_version"]) + 1 if win_state else 1
            eff_fhash = frame_hash or (
                str(win_state["frame_hash"]) if win_state else "drift_heal_init"
            )
            eff_modality = str(win_state["modality"]) if win_state else "still"
            eff_scroll = (
                tuple(win_state["scroll_offset"]) if win_state else (0, 0)
            )
            eff_ttl = self.default_ttl_ms
            merged_meta = {}
            stability = 0.7
            fingerprint = str(
                extra_meta.get("visual_fingerprint")
                or _default_element_fingerprint(win_id, sem_id, roi, new_lver, eff_fhash)
            )

        merged_meta.update(extra_meta)
        history = list(merged_meta.get("drift_receipt_history", []))
        history.append(receipt_copy)
        merged_meta["last_drift_receipt"] = receipt_copy
        merged_meta["drift_receipt_history"] = history[-16:]
        merged_meta["drift_version"] = int(receipt_copy.get("version", new_lver))

        obs_id = f"drift_heal_{sem_id}_v{merged_meta['drift_version']}"
        occluded, modal_depth = self._compute_occlusion(win_id, roi)

        updated_anchor = SpatialElementAnchor(
            semantic_object_id=sem_id,
            element_fingerprint=fingerprint,
            window_id=win_id,
            observation_id=obs_id,
            layout_version=new_lver,
            frame_hash=eff_fhash,
            modality=eff_modality,
            roi_norm_milli=roi,
            dpi_scale=eff_dpi,
            scroll_offset=eff_scroll,
            displacement_dx=dx,
            displacement_dy=dy,
            landmark_stability=stability,
            occluded=occluded,
            modal_depth=modal_depth,
            created_monotonic_ms=eff_now,
            ttl_ms=eff_ttl,
            metadata=merged_meta,
        )

        # Atomic replacement of anchor + window state + append-only drift event
        self._anchors[(win_id, sem_id)] = updated_anchor
        self._window_state[win_id] = {
            "frame_hash": eff_fhash,
            "layout_version": new_lver,
            "dpi_scale": eff_dpi,
            "scroll_offset": list(eff_scroll),
            "modality": eff_modality,
            "last_observation_id": obs_id,
            "last_timestamp_ms": eff_now,
        }
        self._append_event(
            event_kind="drift_heal",
            observation_id=obs_id,
            window_id=win_id,
            layout_version=new_lver,
            frame_hash=eff_fhash,
            timestamp_ms=eff_now,
            payload={
                "semantic_object_id": sem_id,
                "drift_receipt": receipt_copy,
            },
        )
        return updated_anchor

    def heal_drifted_anchor(
        self,
        *,
        semantic_object_id: str,
        window_id: str,
        current_geometry: Mapping[str, Any] | Any,
        healer: Any | None = None,
        **kwargs: Any,
    ) -> Any:
        """Invoke :class:`LayoutDriftHealer` against this memory graph."""
        from fractalpus.ghost_hands.layout_drift_healer import LayoutDriftHealer

        active_healer = (
            healer if healer is not None else LayoutDriftHealer(memory_graph=self)
        )
        if active_healer.memory_graph is None:
            active_healer.memory_graph = self
        return active_healer.heal(
            semantic_object_id=semantic_object_id,
            window_id=window_id,
            current_geometry=current_geometry,
            **kwargs,
        )

    def export_snapshot(self) -> dict[str, Any]:
        """Export a JSON-serializable, raw-image-free snapshot of the memory graph."""
        snapshot: dict[str, Any] = {
            "schema_version": "SpatialUIMemorySnapshotV1",
            "default_ttl_ms": self.default_ttl_ms,
            "max_events": self.max_events,
            "max_roi_drift_milli": self.max_roi_drift_milli,
            "event_seq": self._event_seq,
            "anchors": [anchor.to_dict() for anchor in self._anchors.values()],
            "window_state": {
                win_id: dict(state) for win_id, state in self._window_state.items()
            },
            "overlays": {
                win_id: [layer.to_dict() for layer in layers.values()]
                for win_id, layers in self._overlays.items()
            },
            "events": [event.to_dict() for event in self._events],
        }
        _reject_raw_image_payload(snapshot, path="export_snapshot")
        return snapshot

    @classmethod
    def from_snapshot(cls, data: Mapping[str, Any]) -> SpatialUIMemoryGraph:
        """Restore a :class:`SpatialUIMemoryGraph` from a validated snapshot dict."""
        if not isinstance(data, Mapping):
            raise ValueError(
                f"Snapshot must be a mapping, got {type(data).__name__}"
            )
        _reject_raw_image_payload(data, path="from_snapshot")

        graph = cls(
            default_ttl_ms=data.get("default_ttl_ms", 30_000),
            max_events=data.get("max_events", 500),
            max_roi_drift_milli=data.get("max_roi_drift_milli", 0),
        )
        graph._event_seq = _require_int(
            data.get("event_seq", 0), "event_seq", min_value=0
        )

        raw_window_state = data.get("window_state", {})
        if not isinstance(raw_window_state, Mapping):
            raise ValueError("snapshot.window_state must be a mapping")
        for win_id, state in raw_window_state.items():
            if not isinstance(state, Mapping):
                raise ValueError(f"snapshot.window_state[{win_id!r}] must be a mapping")
            graph._window_state[str(win_id)] = dict(state)

        raw_overlays = data.get("overlays", {})
        if not isinstance(raw_overlays, Mapping):
            raise ValueError("snapshot.overlays must be a mapping")
        for win_id, layer_list in raw_overlays.items():
            if not isinstance(layer_list, Sequence) or isinstance(
                layer_list, (str, bytes)
            ):
                raise ValueError(
                    f"snapshot.overlays[{win_id!r}] must be a sequence"
                )
            for item in layer_list:
                layer = graph._parse_overlay_entry(str(win_id), item)
                graph._overlays.setdefault(str(win_id), {})[layer.layer_id] = layer

        raw_anchors = data.get("anchors", [])
        if not isinstance(raw_anchors, Sequence) or isinstance(
            raw_anchors, (str, bytes)
        ):
            raise ValueError("snapshot.anchors must be a sequence")
        for idx, item in enumerate(raw_anchors):
            if not isinstance(item, Mapping):
                raise ValueError(f"snapshot.anchors[{idx}] must be a mapping")
            anchor = SpatialElementAnchor(
                semantic_object_id=item["semantic_object_id"],
                element_fingerprint=item["element_fingerprint"],
                window_id=item["window_id"],
                observation_id=item["observation_id"],
                layout_version=item["layout_version"],
                frame_hash=item["frame_hash"],
                modality=item["modality"],
                roi_norm_milli=item["roi_norm_milli"],
                dpi_scale=item["dpi_scale"],
                scroll_offset=item["scroll_offset"],
                displacement_dx=item["displacement_dx"],
                displacement_dy=item["displacement_dy"],
                landmark_stability=item["landmark_stability"],
                occluded=item["occluded"],
                modal_depth=item["modal_depth"],
                created_monotonic_ms=item["created_monotonic_ms"],
                ttl_ms=item["ttl_ms"],
                metadata=item.get("metadata", {}),
            )
            graph._anchors[(anchor.window_id, anchor.semantic_object_id)] = anchor

        raw_events = data.get("events", [])
        if not isinstance(raw_events, Sequence) or isinstance(
            raw_events, (str, bytes)
        ):
            raise ValueError("snapshot.events must be a sequence")
        for idx, item in enumerate(raw_events):
            if not isinstance(item, Mapping):
                raise ValueError(f"snapshot.events[{idx}] must be a mapping")
            event = SpatialObservationEvent(
                event_id=item["event_id"],
                event_kind=item["event_kind"],
                observation_id=item["observation_id"],
                window_id=item["window_id"],
                layout_version=item["layout_version"],
                frame_hash=item["frame_hash"],
                timestamp_ms=item["timestamp_ms"],
                payload=item.get("payload", {}),
            )
            graph._events.append(event)
        if len(graph._events) > graph.max_events:
            del graph._events[: len(graph._events) - graph.max_events]

        return graph


# ---------------------------------------------------------------------------
# Fail-closed Action Gateway
# ---------------------------------------------------------------------------


class ActionGateway:
    """Fail-closed gateway gating UI actuation and vision egress."""

    def __init__(
        self,
        memory_graph: SpatialUIMemoryGraph,
        *,
        standing_authority: StandingAuthorityEnvelope | None = None,
    ) -> None:
        self.memory_graph = memory_graph
        self.standing_authority = (
            standing_authority
            if standing_authority is not None
            else StandingAuthorityEnvelope(enabled=False)
        )

    def _build_decision(
        self,
        *,
        status: GatewayStatus,
        allowed: bool,
        next_action: str,
        hard_wall_triggered: str | None,
        reason: str,
        details: dict[str, Any],
    ) -> ActionGatewayDecision:
        receipt_hash = _compute_receipt_hash(
            {
                "status": status,
                "allowed": allowed,
                "next_action": next_action,
                "hard_wall_triggered": hard_wall_triggered,
                "reason": reason,
                "details": details,
            }
        )
        return ActionGatewayDecision(
            status=status,
            allowed=allowed,
            next_action=next_action,
            hard_wall_triggered=hard_wall_triggered,
            reason=reason,
            receipt_hash=receipt_hash,
            details=details,
        )

    def _check_hard_walls(
        self,
        action_kind: str,
        target: str,
        *,
        ui_text: str = "",
        context: Mapping[str, Any] | None = None,
    ) -> ActionGatewayDecision | None:
        raw_ui_text = "" if ui_text is None else str(ui_text)
        fenced_ui_text = fence_untrusted_web_content(raw_ui_text)

        eval_ctx: dict[str, Any] = dict(context) if isinstance(context, Mapping) else {}
        existing_payload = eval_ctx.get("payload")
        if existing_payload is None:
            eval_ctx["payload"] = raw_ui_text
        else:
            eval_ctx["payload"] = f"{existing_payload} {raw_ui_text}".strip()

        wall = self.standing_authority.check_immutable_hard_walls(
            action_kind, target, eval_ctx
        )
        if not wall.blocked:
            return None

        wall_id = wall.wall_id
        is_secret_wall = wall_id == "secret_keystore_or_private_key_access"
        status: GatewayStatus = "blocked_privacy" if is_secret_wall else "needs_authority"
        next_action = (
            "block_privacy" if is_secret_wall else "request_human_authority"
        )
        details: dict[str, Any] = {
            "action_kind": action_kind,
            "target": target,
            "wall_rule_id": wall.rule_id,
            "bucket_a_class": BUCKET_A_IMMUTABLE_HARD_WALLS.get(wall_id, ""),
            "in_five_immutable_hard_walls": wall_id in FIVE_IMMUTABLE_HARD_WALLS,
            "fenced_ui_text": fenced_ui_text,
        }
        return self._build_decision(
            status=status,
            allowed=False,
            next_action=next_action,
            hard_wall_triggered=wall_id,
            reason=wall.reason,
            details=details,
        )

    def authorize_actuation(
        self,
        action_kind: str,
        target_binding: ActionAnchorBinding,
        *,
        ui_text: str = "",
        context: Mapping[str, Any] | None = None,
        actuator: Callable[[], Any] | None = None,
        rollback_fn: Callable[[], Any] | None = None,
        now_ms: int | None = None,
    ) -> ActionGatewayDecision:
        """Authorize (and optionally execute with rollback) a UI actuation."""
        fenced_ui_text = fence_untrusted_web_content(
            "" if ui_text is None else str(ui_text)
        )
        target_label = f"{target_binding.window_id}:{target_binding.semantic_object_id}"

        # Step 1: All 5 immutable hard walls & privacy rails (fail-closed).
        wall_decision = self._check_hard_walls(
            action_kind,
            target_label,
            ui_text=ui_text,
            context=context,
        )
        if wall_decision is not None:
            return wall_decision

        # Step 2: Zero-TOCTOU spatial anchor binding check.
        anchor_check = self.memory_graph.verify_anchor_binding(
            target_binding, now_ms=now_ms
        )
        if not anchor_check.fresh:
            return self._build_decision(
                status="needs_reobserve",
                allowed=False,
                next_action="reobserve_anchor",
                hard_wall_triggered=None,
                reason=f"Anchor binding stale or invalid: {anchor_check.reason}",
                details={
                    "action_kind": action_kind,
                    "target": target_label,
                    "anchor_reason": anchor_check.reason,
                    "displacement": list(anchor_check.displacement),
                    "fenced_ui_text": fenced_ui_text,
                },
            )

        # Step 3: Optional actuation with fail-closed rollback on error.
        if actuator is not None:
            try:
                actuator_result = actuator()
            except Exception as exc:
                rollback_invoked = False
                rollback_error: str | None = None
                if rollback_fn is not None:
                    rollback_invoked = True
                    try:
                        rollback_fn()
                    except Exception as rb_exc:
                        rollback_error = str(rb_exc)
                details: dict[str, Any] = {
                    "action_kind": action_kind,
                    "target": target_label,
                    "error": str(exc),
                    "rollback_invoked": rollback_invoked,
                    "fenced_ui_text": fenced_ui_text,
                }
                if rollback_error is not None:
                    details["rollback_error"] = rollback_error
                return self._build_decision(
                    status="rolled_back",
                    allowed=False,
                    next_action="reobserve_after_rollback",
                    hard_wall_triggered=None,
                    reason=f"Actuation failed and rolled back: {exc}",
                    details=details,
                )
            return self._build_decision(
                status="verified",
                allowed=True,
                next_action="actuation_complete",
                hard_wall_triggered=None,
                reason="Actuation authorized and completed on verified anchor binding.",
                details={
                    "action_kind": action_kind,
                    "target": target_label,
                    "actuated": True,
                    "result_type": type(actuator_result).__name__,
                    "fenced_ui_text": fenced_ui_text,
                },
            )

        return self._build_decision(
            status="verified",
            allowed=True,
            next_action="proceed_actuation",
            hard_wall_triggered=None,
            reason="Actuation authorized on verified anchor binding.",
            details={
                "action_kind": action_kind,
                "target": target_label,
                "actuated": False,
                "fenced_ui_text": fenced_ui_text,
            },
        )

    def execute(
        self,
        action_kind: str,
        target_binding: ActionAnchorBinding,
        *,
        ui_text: str = "",
        context: Mapping[str, Any] | None = None,
        actuator: Callable[[], Any] | None = None,
        rollback_fn: Callable[[], Any] | None = None,
        now_ms: int | None = None,
    ) -> ActionGatewayDecision:
        """Delegate strictly to :meth:`authorize_actuation`."""
        return self.authorize_actuation(
            action_kind,
            target_binding,
            ui_text=ui_text,
            context=context,
            actuator=actuator,
            rollback_fn=rollback_fn,
            now_ms=now_ms,
        )

    def authorize_vision_egress(
        self,
        capture_provenance: str,
        *,
        sensitive_rois: Sequence[tuple[int, int, int, int]] = (),
        redacted_verified: bool = False,
        ui_text: str = "",
        context: Mapping[str, Any] | None = None,
        png_bytes: bytes | None = None,
    ) -> ActionGatewayDecision:
        """Gate vision egress by immutable hard walls, provenance, and redaction."""
        fenced_ui_text = fence_untrusted_web_content(
            "" if ui_text is None else str(ui_text)
        )

        # Step 1: Hard walls fail-closed first.
        wall_decision = self._check_hard_walls(
            "vision_egress",
            str(capture_provenance),
            ui_text=ui_text,
            context=context,
        )
        if wall_decision is not None:
            return wall_decision

        # Step 2: Provenance allowlist check.
        if capture_provenance not in ALLOWED_VISION_PROVENANCES:
            return self._build_decision(
                status="blocked_privacy",
                allowed=False,
                next_action="block_vision_egress",
                hard_wall_triggered=None,
                reason=f"Disallowed vision capture provenance: {capture_provenance!r}",
                details={
                    "capture_provenance": capture_provenance,
                    "allowed_provenances": sorted(ALLOWED_VISION_PROVENANCES),
                    "fenced_ui_text": fenced_ui_text,
                },
            )

        # Step 3: Sensitive ROI redaction verification.
        if sensitive_rois:
            if png_bytes is not None:
                is_black = verify_redacted_regions_black(png_bytes, sensitive_rois)
                if not is_black:
                    return self._build_decision(
                        status="blocked_privacy",
                        allowed=False,
                        next_action="redact_sensitive_regions",
                        hard_wall_triggered=None,
                        reason="Sensitive ROIs failed strict #000000 pixel redaction check.",
                        details={
                            "capture_provenance": capture_provenance,
                            "sensitive_roi_count": len(sensitive_rois),
                            "redacted_verified": False,
                            "fenced_ui_text": fenced_ui_text,
                        },
                    )
            elif not redacted_verified:
                return self._build_decision(
                    status="blocked_privacy",
                    allowed=False,
                    next_action="redact_sensitive_regions",
                    hard_wall_triggered=None,
                    reason="Sensitive ROIs present without verified redaction.",
                    details={
                        "capture_provenance": capture_provenance,
                        "sensitive_roi_count": len(sensitive_rois),
                        "redacted_verified": False,
                        "fenced_ui_text": fenced_ui_text,
                    },
                )

        return self._build_decision(
            status="verified",
            allowed=True,
            next_action="allow_vision_egress",
            hard_wall_triggered=None,
            reason="Vision egress authorized.",
            details={
                "capture_provenance": capture_provenance,
                "sensitive_roi_count": len(sensitive_rois),
                "redacted_verified": bool(redacted_verified or png_bytes is not None),
                "fenced_ui_text": fenced_ui_text,
            },
        )


# ---------------------------------------------------------------------------
# Compiled Per-App Spatial-Visual Atlas (#4625)
# ---------------------------------------------------------------------------

ATLAS_DESCRIPTOR_LEN: int = 64
ATLAS_DHASH_HEX_LEN: int = 16
_ATLAS_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")
_ATLAS_SEAL_ROUND_DIGITS: int = 8
_ATLAS_FULL_DHASH_MASK: int = (1 << 64) - 1


def _validate_optional_non_empty_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    return _require_non_empty_str(value, name)


def _validate_atlas_coord(raw: Any, name: str = "relative_anchor_norm_milli") -> tuple[int, int]:
    if not isinstance(raw, (tuple, list)) or len(raw) != 2:
        raise ValueError(f"{name} must be a 2-tuple/list of ints in [0, 1000], got {raw!r}")
    x = _require_int(raw[0], f"{name}[0]", min_value=0)
    y = _require_int(raw[1], f"{name}[1]", min_value=0)
    if x > 1000 or y > 1000:
        raise ValueError(f"{name} entries must be in [0, 1000], got ({x}, {y})")
    return (x, y)


def _validate_atlas_descriptor(
    raw: Any,
    name: str = "integral_8x8_descriptor",
) -> tuple[float, ...]:
    if not isinstance(raw, (tuple, list)) or len(raw) != ATLAS_DESCRIPTOR_LEN:
        length = len(raw) if isinstance(raw, (tuple, list)) else type(raw).__name__
        raise ValueError(
            f"{name} must be a sequence of length {ATLAS_DESCRIPTOR_LEN}, got {length!r}"
        )
    out: list[float] = []
    for idx, val in enumerate(raw):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(
                f"{name}[{idx}] must be a finite numeric value (not bool), got {val!r}"
            )
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"{name}[{idx}] must be finite, got {val!r}")
        out.append(fval)
    return tuple(out)


def _validate_dhash_64(value: Any, name: str = "dhash_64") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a {ATLAS_DHASH_HEX_LEN}-char hex string, got {value!r}")
    lowered = value.strip().lower()
    if len(lowered) != ATLAS_DHASH_HEX_LEN or any(ch not in _ATLAS_HEX_CHARS for ch in lowered):
        raise ValueError(
            f"{name} must be exactly {ATLAS_DHASH_HEX_LEN} hex characters, got {value!r}"
        )
    return lowered


def _validate_dpi_scale_pct(value: Any, name: str = "dpi_scale_pct") -> int:
    return _require_int(value, name, min_value=1)


def _hamming_distance_hex64(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


def _descriptor_l2_distance(a: Sequence[float], b: Sequence[float]) -> float:
    total = sum((float(x) - float(y)) ** 2 for x, y in zip(a, b, strict=True))
    return math.sqrt(total / float(ATLAS_DESCRIPTOR_LEN))


def _coord_euclidean_distance(a: tuple[int, int], b: tuple[int, int]) -> float:
    return math.hypot(float(a[0] - b[0]), float(a[1] - b[1]))


def _flip_dhash_bits(dhash_hex: str, count: int) -> str:
    """Deterministically flip ``count`` evenly spaced bits in a 64-bit dhash."""
    val = int(dhash_hex, 16)
    step = max(1, 64 // count)
    flipped = 0
    idx = 0
    seen: set[int] = set()
    while flipped < count and flipped < 64:
        bit = (idx * step + (idx // 64)) % 64
        if bit not in seen:
            seen.add(bit)
            val ^= 1 << bit
            flipped += 1
        idx += 1
    return f"{val & _ATLAS_FULL_DHASH_MASK:016x}"


def _validate_ops_capture_path(path_value: str | Path, name: str) -> Path:
    """Validate that a capture path is strictly contained under ``.ops/captures/``."""
    raw = str(path_value)
    if not raw or not raw.strip():
        raise ValueError(f"{name} must be a non-empty path under .ops/captures/")
    if "\x00" in raw:
        raise ValueError(f"{name} must not contain null bytes")
    raw_parts = raw.replace("\\", "/").split("/")
    if ".." in raw_parts:
        raise ValueError(f"{name} must not contain path traversal segments ('..'): {raw!r}")
    normalized_parts = [p.lower() for p in raw_parts if p and p != "."]
    found_idx: int | None = None
    for i in range(len(normalized_parts) - 2):
        if normalized_parts[i] == ".ops" and normalized_parts[i + 1] == "captures":
            found_idx = i
            break
    if found_idx is None:
        raise ValueError(
            f"{name} must be contained strictly inside '.ops/captures/', got {raw!r}"
        )
    return Path(raw)


def compute_atlas_anchor_seal(
    *,
    control_id: str,
    uia_runtime_id: str | None,
    relative_anchor_norm_milli: tuple[int, int] | Sequence[int],
    integral_8x8_descriptor: Sequence[float],
    dhash_64: str,
    hotkey_or_api_shortcut: str | None,
    dpi_scale_pct: int,
    theme: str,
) -> str:
    """Compute canonical SHA-256 hex digest seal for an :class:`AtlasAnchor`."""
    desc = _validate_atlas_descriptor(integral_8x8_descriptor)
    payload = {
        "control_id": _require_non_empty_str(control_id, "control_id"),
        "uia_runtime_id": _validate_optional_non_empty_str(uia_runtime_id, "uia_runtime_id"),
        "relative_anchor_norm_milli": list(_validate_atlas_coord(relative_anchor_norm_milli)),
        "integral_8x8_descriptor": [round(v, _ATLAS_SEAL_ROUND_DIGITS) for v in desc],
        "dhash_64": _validate_dhash_64(dhash_64),
        "hotkey_or_api_shortcut": _validate_optional_non_empty_str(
            hotkey_or_api_shortcut, "hotkey_or_api_shortcut"
        ),
        "dpi_scale_pct": _validate_dpi_scale_pct(dpi_scale_pct),
        "theme": _require_non_empty_str(theme, "theme"),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_atlas_anchor_seal(anchor: AtlasAnchor) -> bool:
    """Verify an :class:`AtlasAnchor` seal using constant-time digest comparison."""
    if not isinstance(anchor, AtlasAnchor) or not isinstance(anchor.sha256_seal, str):
        return False
    expected = compute_atlas_anchor_seal(
        control_id=anchor.control_id,
        uia_runtime_id=anchor.uia_runtime_id,
        relative_anchor_norm_milli=anchor.relative_anchor_norm_milli,
        integral_8x8_descriptor=anchor.integral_8x8_descriptor,
        dhash_64=anchor.dhash_64,
        hotkey_or_api_shortcut=anchor.hotkey_or_api_shortcut,
        dpi_scale_pct=anchor.dpi_scale_pct,
        theme=anchor.theme,
    )
    return hmac.compare_digest(anchor.sha256_seal, expected)


@dataclass(frozen=True)
class AtlasAnchor:
    """Immutable, SHA-256-sealed spatial-visual UI anchor (no raw image bytes)."""

    control_id: str
    uia_runtime_id: str | None
    relative_anchor_norm_milli: tuple[int, int]
    integral_8x8_descriptor: tuple[float, ...]
    dhash_64: str
    hotkey_or_api_shortcut: str | None
    dpi_scale_pct: int
    theme: str
    sha256_seal: str = ""

    def __post_init__(self) -> None:
        control_id = _require_non_empty_str(self.control_id, "control_id")
        uia_runtime_id = _validate_optional_non_empty_str(
            self.uia_runtime_id, "uia_runtime_id"
        )
        coord = _validate_atlas_coord(self.relative_anchor_norm_milli)
        descriptor = _validate_atlas_descriptor(self.integral_8x8_descriptor)
        dhash = _validate_dhash_64(self.dhash_64)
        hotkey = _validate_optional_non_empty_str(
            self.hotkey_or_api_shortcut, "hotkey_or_api_shortcut"
        )
        dpi_pct = _validate_dpi_scale_pct(self.dpi_scale_pct)
        theme = _require_non_empty_str(self.theme, "theme")

        _reject_raw_image_payload(
            {
                "control_id": control_id,
                "uia_runtime_id": uia_runtime_id,
                "hotkey_or_api_shortcut": hotkey,
                "theme": theme,
                "dhash_64": dhash,
                "sha256_seal": self.sha256_seal,
            },
            path="AtlasAnchor",
        )

        object.__setattr__(self, "control_id", control_id)
        object.__setattr__(self, "uia_runtime_id", uia_runtime_id)
        object.__setattr__(self, "relative_anchor_norm_milli", coord)
        object.__setattr__(self, "integral_8x8_descriptor", descriptor)
        object.__setattr__(self, "dhash_64", dhash)
        object.__setattr__(self, "hotkey_or_api_shortcut", hotkey)
        object.__setattr__(self, "dpi_scale_pct", dpi_pct)
        object.__setattr__(self, "theme", theme)

        if not isinstance(self.sha256_seal, str):
            raise ValueError(f"sha256_seal must be a str, got {type(self.sha256_seal).__name__}")
        if self.sha256_seal == "":
            seal = compute_atlas_anchor_seal(
                control_id=control_id,
                uia_runtime_id=uia_runtime_id,
                relative_anchor_norm_milli=coord,
                integral_8x8_descriptor=descriptor,
                dhash_64=dhash,
                hotkey_or_api_shortcut=hotkey,
                dpi_scale_pct=dpi_pct,
                theme=theme,
            )
            object.__setattr__(self, "sha256_seal", seal)

    def verify_seal(self) -> bool:
        """Return True iff ``self.sha256_seal`` matches the recomputed canonical seal."""
        return verify_atlas_anchor_seal(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_id": self.control_id,
            "uia_runtime_id": self.uia_runtime_id,
            "relative_anchor_norm_milli": list(self.relative_anchor_norm_milli),
            "integral_8x8_descriptor": list(self.integral_8x8_descriptor),
            "dhash_64": self.dhash_64,
            "hotkey_or_api_shortcut": self.hotkey_or_api_shortcut,
            "dpi_scale_pct": self.dpi_scale_pct,
            "theme": self.theme,
            "sha256_seal": self.sha256_seal,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AtlasAnchor:
        if not isinstance(data, Mapping):
            raise ValueError(f"AtlasAnchor.from_dict expects a mapping, got {type(data).__name__}")
        _reject_raw_image_payload(data, path="AtlasAnchor.from_dict")
        return cls(
            control_id=data["control_id"],
            uia_runtime_id=data.get("uia_runtime_id"),
            relative_anchor_norm_milli=data["relative_anchor_norm_milli"],
            integral_8x8_descriptor=data["integral_8x8_descriptor"],
            dhash_64=data["dhash_64"],
            hotkey_or_api_shortcut=data.get("hotkey_or_api_shortcut"),
            dpi_scale_pct=data["dpi_scale_pct"],
            theme=data["theme"],
            sha256_seal=data.get("sha256_seal", ""),
        )


@dataclass(frozen=True)
class AtlasMatchResult:
    """Result of matching a candidate observation against an :class:`AtlasAnchor`."""

    matched: bool
    confidence: float
    drift_detected: bool
    reason: str
    control_id: str
    descriptor_l2_distance: float
    dhash_hamming_distance: int
    coord_delta_milli: float
    seal_valid: bool
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched": self.matched,
            "confidence": self.confidence,
            "drift_detected": self.drift_detected,
            "reason": self.reason,
            "control_id": self.control_id,
            "descriptor_l2_distance": self.descriptor_l2_distance,
            "dhash_hamming_distance": self.dhash_hamming_distance,
            "coord_delta_milli": self.coord_delta_milli,
            "seal_valid": self.seal_valid,
            "details": dict(self.details),
        }


def match_atlas_anchor(
    reference: AtlasAnchor,
    candidate: AtlasAnchor | Mapping[str, Any],
    *,
    max_descriptor_l2: float = 0.25,
    max_dhash_hamming: int = 12,
    max_coord_delta_milli: float = 40.0,
    require_same_dpi: bool = False,
    require_same_theme: bool = False,
) -> AtlasMatchResult:
    """Fail-closed matcher comparing a candidate observation against a sealed reference anchor."""
    if not verify_atlas_anchor_seal(reference):
        return AtlasMatchResult(
            matched=False,
            confidence=0.0,
            drift_detected=True,
            reason="invalid_anchor_seal",
            control_id=reference.control_id,
            descriptor_l2_distance=float("inf"),
            dhash_hamming_distance=64,
            coord_delta_milli=float("inf"),
            seal_valid=False,
            details={"reference_seal": reference.sha256_seal},
        )

    cand_anchor = (
        candidate if isinstance(candidate, AtlasAnchor) else AtlasAnchor.from_dict(candidate)
    )

    desc_l2 = _descriptor_l2_distance(
        reference.integral_8x8_descriptor, cand_anchor.integral_8x8_descriptor
    )
    dhash_dist = _hamming_distance_hex64(reference.dhash_64, cand_anchor.dhash_64)
    coord_delta = _coord_euclidean_distance(
        reference.relative_anchor_norm_milli, cand_anchor.relative_anchor_norm_milli
    )

    desc_sim = max(0.0, 1.0 - (desc_l2 / max(max_descriptor_l2 * 2.0, 1e-9)))
    dhash_sim = max(0.0, 1.0 - (float(dhash_dist) / 64.0))
    coord_sim = max(0.0, 1.0 - (coord_delta / max(max_coord_delta_milli * 2.0, 1e-9)))
    confidence = max(0.0, min(1.0, (0.45 * desc_sim) + (0.35 * dhash_sim) + (0.20 * coord_sim)))

    details: dict[str, Any] = {
        "max_descriptor_l2": max_descriptor_l2,
        "max_dhash_hamming": max_dhash_hamming,
        "max_coord_delta_milli": max_coord_delta_milli,
        "reference_dpi_scale_pct": reference.dpi_scale_pct,
        "candidate_dpi_scale_pct": cand_anchor.dpi_scale_pct,
        "reference_theme": reference.theme,
        "candidate_theme": cand_anchor.theme,
    }

    if require_same_dpi and reference.dpi_scale_pct != cand_anchor.dpi_scale_pct:
        return AtlasMatchResult(
            matched=False,
            confidence=confidence,
            drift_detected=True,
            reason="dpi_mismatch",
            control_id=reference.control_id,
            descriptor_l2_distance=desc_l2,
            dhash_hamming_distance=dhash_dist,
            coord_delta_milli=coord_delta,
            seal_valid=True,
            details=details,
        )

    if require_same_theme and reference.theme != cand_anchor.theme:
        return AtlasMatchResult(
            matched=False,
            confidence=confidence,
            drift_detected=True,
            reason="theme_mismatch",
            control_id=reference.control_id,
            descriptor_l2_distance=desc_l2,
            dhash_hamming_distance=dhash_dist,
            coord_delta_milli=coord_delta,
            seal_valid=True,
            details=details,
        )

    if desc_l2 > max_descriptor_l2:
        return AtlasMatchResult(
            matched=False,
            confidence=confidence,
            drift_detected=True,
            reason="descriptor_drift",
            control_id=reference.control_id,
            descriptor_l2_distance=desc_l2,
            dhash_hamming_distance=dhash_dist,
            coord_delta_milli=coord_delta,
            seal_valid=True,
            details=details,
        )

    if dhash_dist > max_dhash_hamming:
        return AtlasMatchResult(
            matched=False,
            confidence=confidence,
            drift_detected=True,
            reason="dhash_drift",
            control_id=reference.control_id,
            descriptor_l2_distance=desc_l2,
            dhash_hamming_distance=dhash_dist,
            coord_delta_milli=coord_delta,
            seal_valid=True,
            details=details,
        )

    if coord_delta > max_coord_delta_milli:
        return AtlasMatchResult(
            matched=False,
            confidence=confidence,
            drift_detected=True,
            reason="coord_drift",
            control_id=reference.control_id,
            descriptor_l2_distance=desc_l2,
            dhash_hamming_distance=dhash_dist,
            coord_delta_milli=coord_delta,
            seal_valid=True,
            details=details,
        )

    return AtlasMatchResult(
        matched=True,
        confidence=confidence,
        drift_detected=False,
        reason="matched",
        control_id=reference.control_id,
        descriptor_l2_distance=desc_l2,
        dhash_hamming_distance=dhash_dist,
        coord_delta_milli=coord_delta,
        seal_valid=True,
        details=details,
    )


class SpatialVisualAtlas:
    """Compiled per-app registry of SHA-256-sealed :class:`AtlasAnchor` entries."""

    def __init__(
        self,
        app_id: str,
        *,
        version: str = "1.0.0",
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        self.app_id = _require_non_empty_str(app_id, "app_id")
        self.version = _require_non_empty_str(version, "version")
        meta_copy: dict[str, Any] = dict(metadata) if metadata is not None else {}
        _reject_raw_image_payload(meta_copy, path="SpatialVisualAtlas.metadata")
        self.metadata = meta_copy
        self._anchors: dict[str, AtlasAnchor] = {}

    @property
    def atlas_seal(self) -> str:
        """Canonical SHA-256 digest over app_id, version, and sorted anchor seals."""
        pairs = [
            [cid, self._anchors[cid].sha256_seal]
            for cid in sorted(self._anchors)
        ]
        payload = {
            "app_id": self.app_id,
            "version": self.version,
            "anchors": pairs,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def register(self, anchor: AtlasAnchor, *, verify_seal: bool = True) -> AtlasAnchor:
        if not isinstance(anchor, AtlasAnchor):
            raise ValueError(f"anchor must be an AtlasAnchor, got {type(anchor).__name__}")
        if verify_seal and not verify_atlas_anchor_seal(anchor):
            raise ValueError(f"Cannot register anchor {anchor.control_id!r} with invalid sha256_seal")
        self._anchors[anchor.control_id] = anchor
        return anchor

    def get(self, control_id: str) -> AtlasAnchor | None:
        return self._anchors.get(control_id)

    def remove(self, control_id: str) -> AtlasAnchor | None:
        return self._anchors.pop(control_id, None)

    def list_anchors(self) -> tuple[AtlasAnchor, ...]:
        return tuple(self._anchors[cid] for cid in sorted(self._anchors))

    def verify_seals(self) -> dict[str, bool]:
        return {
            cid: verify_atlas_anchor_seal(self._anchors[cid])
            for cid in sorted(self._anchors)
        }

    def all_seals_valid(self) -> bool:
        return all(verify_atlas_anchor_seal(a) for a in self._anchors.values())

    def match_anchor(
        self,
        control_id: str,
        candidate: AtlasAnchor | Mapping[str, Any],
        **kwargs: Any,
    ) -> AtlasMatchResult:
        ref = self._anchors.get(control_id)
        if ref is None:
            return AtlasMatchResult(
                matched=False,
                confidence=0.0,
                drift_detected=True,
                reason="anchor_not_found",
                control_id=control_id,
                descriptor_l2_distance=float("inf"),
                dhash_hamming_distance=64,
                coord_delta_milli=float("inf"),
                seal_valid=False,
            )
        return match_atlas_anchor(ref, candidate, **kwargs)

    def find_best_match(
        self,
        candidate: AtlasAnchor | Mapping[str, Any],
        **kwargs: Any,
    ) -> AtlasMatchResult:
        if not self._anchors:
            return AtlasMatchResult(
                matched=False,
                confidence=0.0,
                drift_detected=True,
                reason="empty_atlas",
                control_id="",
                descriptor_l2_distance=float("inf"),
                dhash_hamming_distance=64,
                coord_delta_milli=float("inf"),
                seal_valid=False,
            )
        results = [
            match_atlas_anchor(anchor, candidate, **kwargs)
            for anchor in self.list_anchors()
        ]
        results.sort(key=lambda r: (r.matched, r.confidence), reverse=True)
        return results[0]

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_id": self.app_id,
            "version": self.version,
            "metadata": dict(self.metadata),
            "atlas_seal": self.atlas_seal,
            "anchors": {
                cid: self._anchors[cid].to_dict()
                for cid in sorted(self._anchors)
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpatialVisualAtlas:
        if not isinstance(data, Mapping):
            raise ValueError(
                f"SpatialVisualAtlas.from_dict expects a mapping, got {type(data).__name__}"
            )
        _reject_raw_image_payload(data, path="SpatialVisualAtlas.from_dict")
        atlas = cls(
            app_id=data["app_id"],
            version=data.get("version", "1.0.0"),
            metadata=data.get("metadata"),
        )
        raw_anchors = data.get("anchors", {})
        if isinstance(raw_anchors, Mapping):
            for entry in raw_anchors.values():
                anchor = AtlasAnchor.from_dict(entry)
                atlas.register(anchor, verify_seal=False)
        elif isinstance(raw_anchors, Sequence):
            for entry in raw_anchors:
                anchor = AtlasAnchor.from_dict(entry)
                atlas.register(anchor, verify_seal=False)
        return atlas


@dataclass(frozen=True)
class AtlasHealResult:
    """Outcome of attempting to heal a drifted :class:`AtlasAnchor` via S2."""

    healed: bool
    anchor: AtlasAnchor
    healing_receipt: dict[str, Any]
    previous_seal: str
    new_seal: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "healed": self.healed,
            "anchor": self.anchor.to_dict(),
            "healing_receipt": dict(self.healing_receipt),
            "previous_seal": self.previous_seal,
            "new_seal": self.new_seal,
            "reason": self.reason,
        }


def _extract_healed_anchor_fields(response: Any) -> dict[str, Any] | None:
    if not isinstance(response, Mapping):
        return None
    _reject_raw_image_payload(response, path="s2_heal_response")
    for nested_key in ("healed_anchor", "output", "result"):
        nested = response.get(nested_key)
        if isinstance(nested, Mapping) and (
            "integral_8x8_descriptor" in nested or "dhash_64" in nested
        ):
            return dict(nested)
    if "integral_8x8_descriptor" in response or "dhash_64" in response:
        return dict(response)
    return None


def _invoke_s2_heal_handler(
    handler: Callable[..., Any],
    request_payload: Mapping[str, Any],
    context: Mapping[str, Any],
) -> Any:
    sig = inspect.signature(handler)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if has_varargs or len(positional) >= 3:
        node = dict(request_payload)
        route_info = {"provider": "s2_atlas_heal", "kind": "atlas_anchor_heal"}
        return handler(node, dict(context), route_info)
    return handler(dict(request_payload))


def heal_atlas_anchor(
    anchor: AtlasAnchor,
    *,
    before_capture_path: str | Path,
    after_capture_path: str | Path,
    s2_handler: Callable[..., Any] | None = None,
    repo_root: Path | str | None = None,
    context: Mapping[str, Any] | None = None,
) -> AtlasHealResult:
    """Invoke S2 vision healing over validated ``.ops/captures/`` paths and re-seal on success."""
    before_path = _validate_ops_capture_path(before_capture_path, "before_capture_path")
    after_path = _validate_ops_capture_path(after_capture_path, "after_capture_path")

    eff_context: dict[str, Any] = dict(context) if context is not None else {}
    _reject_raw_image_payload(eff_context, path="heal_atlas_anchor.context")

    if s2_handler is None:
        from fractalpus.smartscripts.s2_providers import build_default_s2_handler

        handler = build_default_s2_handler(repo_root=repo_root)
    else:
        handler = s2_handler

    request_payload: dict[str, Any] = {
        "control_id": anchor.control_id,
        "anchor": anchor.to_dict(),
        "before_capture_path": str(before_path),
        "after_capture_path": str(after_path),
    }

    previous_seal = anchor.sha256_seal
    try:
        response = _invoke_s2_heal_handler(handler, request_payload, eff_context)
    except Exception as exc:
        receipt = {
            "control_id": anchor.control_id,
            "before_capture_path": str(before_path),
            "after_capture_path": str(after_path),
            "previous_seal": previous_seal,
            "error": f"{type(exc).__name__}: {exc}",
        }
        return AtlasHealResult(
            healed=False,
            anchor=anchor,
            healing_receipt=receipt,
            previous_seal=previous_seal,
            new_seal=previous_seal,
            reason=f"s2_handler_error: {type(exc).__name__}",
        )

    try:
        extracted = _extract_healed_anchor_fields(response)
        if extracted is None:
            raise ValueError("S2 response missing valid healed anchor fields")
        healed_anchor = AtlasAnchor(
            control_id=extracted.get("control_id", anchor.control_id),
            uia_runtime_id=extracted.get("uia_runtime_id", anchor.uia_runtime_id),
            relative_anchor_norm_milli=extracted.get(
                "relative_anchor_norm_milli", anchor.relative_anchor_norm_milli
            ),
            integral_8x8_descriptor=extracted["integral_8x8_descriptor"],
            dhash_64=extracted["dhash_64"],
            hotkey_or_api_shortcut=extracted.get(
                "hotkey_or_api_shortcut", anchor.hotkey_or_api_shortcut
            ),
            dpi_scale_pct=extracted.get("dpi_scale_pct", anchor.dpi_scale_pct),
            theme=extracted.get("theme", anchor.theme),
            sha256_seal="",
        )
    except Exception as exc:
        receipt = {
            "control_id": anchor.control_id,
            "before_capture_path": str(before_path),
            "after_capture_path": str(after_path),
            "previous_seal": previous_seal,
            "error": f"{type(exc).__name__}: {exc}",
        }
        return AtlasHealResult(
            healed=False,
            anchor=anchor,
            healing_receipt=receipt,
            previous_seal=previous_seal,
            new_seal=previous_seal,
            reason=f"invalid_s2_response: {type(exc).__name__}",
        )

    receipt = {
        "control_id": healed_anchor.control_id,
        "before_capture_path": str(before_path),
        "after_capture_path": str(after_path),
        "previous_seal": previous_seal,
        "new_seal": healed_anchor.sha256_seal,
        "receipt_hash": _compute_receipt_hash(
            {
                "control_id": healed_anchor.control_id,
                "previous_seal": previous_seal,
                "new_seal": healed_anchor.sha256_seal,
                "before_capture_path": str(before_path),
                "after_capture_path": str(after_path),
            }
        ),
    }
    return AtlasHealResult(
        healed=True,
        anchor=healed_anchor,
        healing_receipt=receipt,
        previous_seal=previous_seal,
        new_seal=healed_anchor.sha256_seal,
        reason="healed",
    )


@dataclass(frozen=True)
class AtlasDecoyStressResult:
    """Result of running deterministic hard-negative decoy stress tests on an anchor."""

    control_id: str
    total_decoys: int
    false_accepts: int
    decoy_pass_rate: float
    hardened: bool
    decoy_results: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_id": self.control_id,
            "total_decoys": self.total_decoys,
            "false_accepts": self.false_accepts,
            "decoy_pass_rate": self.decoy_pass_rate,
            "hardened": self.hardened,
            "decoy_results": [dict(r) for r in self.decoy_results],
        }


def stress_test_atlas_decoys(
    anchor: AtlasAnchor,
    *,
    max_descriptor_l2: float = 0.25,
    max_dhash_hamming: int = 12,
    max_coord_delta_milli: float = 40.0,
    require_same_dpi: bool = False,
    require_same_theme: bool = False,
) -> AtlasDecoyStressResult:
    """Generate 5 deterministic hard-negative decoys and verify all are rejected."""
    x, y = anchor.relative_anchor_norm_milli
    desc = anchor.integral_8x8_descriptor
    d_min = min(desc)
    d_max = max(desc)
    if d_max - d_min < 1e-9:
        lo, hi = 0.0, 1.0
    else:
        lo, hi = d_min, d_max
    midpoint = (lo + hi) * 0.5

    # 1. adjacent_offset_shift
    nx = x + 70 if x <= 930 else max(0, x - 70)
    ny = y + 60 if y <= 940 else max(0, y - 60)
    decoy_shift = AtlasAnchor(
        control_id=anchor.control_id,
        uia_runtime_id=anchor.uia_runtime_id,
        relative_anchor_norm_milli=(nx, ny),
        integral_8x8_descriptor=desc,
        dhash_64=anchor.dhash_64,
        hotkey_or_api_shortcut=anchor.hotkey_or_api_shortcut,
        dpi_scale_pct=anchor.dpi_scale_pct,
        theme=anchor.theme,
    )

    # 2. stroke_erasure
    erased_desc = tuple(
        0.0 if 16 <= i < 48 else v for i, v in enumerate(desc)
    )
    decoy_erasure = AtlasAnchor(
        control_id=anchor.control_id,
        uia_runtime_id=anchor.uia_runtime_id,
        relative_anchor_norm_milli=anchor.relative_anchor_norm_milli,
        integral_8x8_descriptor=erased_desc,
        dhash_64=_flip_dhash_bits(anchor.dhash_64, 24),
        hotkey_or_api_shortcut=anchor.hotkey_or_api_shortcut,
        dpi_scale_pct=anchor.dpi_scale_pct,
        theme=anchor.theme,
    )

    # 3. contrast_theme_inversion
    inverted_desc = tuple((lo + hi) - v for v in desc)
    flipped_theme = "dark" if anchor.theme.lower() == "light" else "light"
    decoy_invert = AtlasAnchor(
        control_id=anchor.control_id,
        uia_runtime_id=anchor.uia_runtime_id,
        relative_anchor_norm_milli=anchor.relative_anchor_norm_milli,
        integral_8x8_descriptor=inverted_desc,
        dhash_64=f"{(int(anchor.dhash_64, 16) ^ _ATLAS_FULL_DHASH_MASK):016x}",
        hotkey_or_api_shortcut=anchor.hotkey_or_api_shortcut,
        dpi_scale_pct=anchor.dpi_scale_pct,
        theme=flipped_theme,
    )

    # 4. dpi_scale_perturbation
    new_dpi = 150 if anchor.dpi_scale_pct == 100 else max(50, anchor.dpi_scale_pct + 50)
    scaled_desc = tuple(
        (desc[i] * 0.6) + (desc[(i + 1) % ATLAS_DESCRIPTOR_LEN] * 0.4)
        for i in range(ATLAS_DESCRIPTOR_LEN)
    )
    decoy_dpi = AtlasAnchor(
        control_id=anchor.control_id,
        uia_runtime_id=anchor.uia_runtime_id,
        relative_anchor_norm_milli=anchor.relative_anchor_norm_milli,
        integral_8x8_descriptor=scaled_desc,
        dhash_64=_flip_dhash_bits(anchor.dhash_64, 16),
        hotkey_or_api_shortcut=anchor.hotkey_or_api_shortcut,
        dpi_scale_pct=new_dpi,
        theme=anchor.theme,
    )

    # 5. disabled_state_dimming
    dimmed_desc = tuple(midpoint + ((v - midpoint) * 0.35) for v in desc)
    decoy_dim = AtlasAnchor(
        control_id=anchor.control_id,
        uia_runtime_id=anchor.uia_runtime_id,
        relative_anchor_norm_milli=anchor.relative_anchor_norm_milli,
        integral_8x8_descriptor=dimmed_desc,
        dhash_64=_flip_dhash_bits(anchor.dhash_64, 18),
        hotkey_or_api_shortcut=anchor.hotkey_or_api_shortcut,
        dpi_scale_pct=anchor.dpi_scale_pct,
        theme=anchor.theme,
    )

    decoys: tuple[tuple[str, AtlasAnchor], ...] = (
        ("adjacent_offset_shift", decoy_shift),
        ("stroke_erasure", decoy_erasure),
        ("contrast_theme_inversion", decoy_invert),
        ("dpi_scale_perturbation", decoy_dpi),
        ("disabled_state_dimming", decoy_dim),
    )

    results: list[dict[str, Any]] = []
    false_accepts = 0
    for decoy_name, decoy_anchor in decoys:
        res = match_atlas_anchor(
            anchor,
            decoy_anchor,
            max_descriptor_l2=max_descriptor_l2,
            max_dhash_hamming=max_dhash_hamming,
            max_coord_delta_milli=max_coord_delta_milli,
            require_same_dpi=require_same_dpi,
            require_same_theme=require_same_theme,
        )
        if res.matched:
            false_accepts += 1
        results.append(
            {
                "decoy_kind": decoy_name,
                "matched": res.matched,
                "reason": res.reason,
                "descriptor_l2_distance": res.descriptor_l2_distance,
                "dhash_hamming_distance": res.dhash_hamming_distance,
                "coord_delta_milli": res.coord_delta_milli,
                "confidence": res.confidence,
            }
        )

    total = len(decoys)
    pass_rate = (total - false_accepts) / float(total) if total else 1.0
    return AtlasDecoyStressResult(
        control_id=anchor.control_id,
        total_decoys=total,
        false_accepts=false_accepts,
        decoy_pass_rate=pass_rate,
        hardened=(false_accepts == 0),
        decoy_results=tuple(results),
    )


# ---------------------------------------------------------------------------
# Content-addressed shared jev-1.16.0 UI grounding & CC0 asset cache
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_non_negative_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"{name} must be a finite float >= 0, got {type(value).__name__}: {value!r}"
        )
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{name} must be finite and >= 0, got {value!r}")
    return fval


def _validate_sha256_hex(value: Any, name: str = "sha256") -> str:
    text = _require_non_empty_str(value, name).strip().lower()
    if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
        raise ValueError(f"{name} must be a 64-char lowercase hex SHA-256 digest, got {value!r}")
    return text


def _atomic_write_json(target_path: Path, payload: Mapping[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".{target_path.name}.{uuid.uuid4().hex}.tmp"
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    try:
        tmp_path.write_text(encoded, encoding="utf-8")
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def compute_grounding_cache_key(
    *,
    app_surface: str,
    query: str,
    visual_fingerprint: str,
    model_slug: str = MODEL_SLUG_JEV_1_16_0,
    layout_fingerprint: str = "",
) -> str:
    """Compute a deterministic SHA-256 hex cache key over canonical grounding inputs."""
    surface = _require_non_empty_str(app_surface, "app_surface").strip()
    q = _require_non_empty_str(query, "query").strip()
    vfp = _require_non_empty_str(visual_fingerprint, "visual_fingerprint").strip()
    mslug = _require_non_empty_str(model_slug, "model_slug").strip()
    if not isinstance(layout_fingerprint, str):
        raise TypeError(
            f"layout_fingerprint must be a str, got {type(layout_fingerprint).__name__}"
        )
    lfp = layout_fingerprint.strip()
    _reject_raw_image_payload(
        {
            "app_surface": surface,
            "query": q,
            "visual_fingerprint": vfp,
            "layout_fingerprint": lfp,
            "model_slug": mslug,
        },
        path="compute_grounding_cache_key",
    )
    canonical = json.dumps(
        {
            "app_surface": surface,
            "layout_fingerprint": lfp,
            "model_slug": mslug,
            "query": q,
            "visual_fingerprint": vfp,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_cc0_asset_sha256(
    data_or_path: bytes | bytearray | memoryview | str | Path,
) -> str:
    """Compute the lowercase 64-char SHA-256 hex digest for raw asset bytes or a file path."""
    hasher = hashlib.sha256()
    if isinstance(data_or_path, (bytes, bytearray, memoryview)):
        hasher.update(data_or_path)
        return hasher.hexdigest()
    if isinstance(data_or_path, (str, Path)):
        path = Path(data_or_path)
        if not path.is_file():
            raise FileNotFoundError(f"CC0 asset file does not exist: {path}")
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest()
    raise TypeError(
        "data_or_path must be bytes, bytearray, memoryview, str, or Path, "
        f"got {type(data_or_path).__name__}"
    )


@dataclass(frozen=True)
class SharedGroundingEntry:
    """Content-addressed shared UI grounding record (metadata/coordinates only, no raw images)."""

    cache_key: str
    app_surface: str
    query: str
    visual_fingerprint: str
    layout_fingerprint: str
    model_slug: str
    matches: tuple[dict[str, Any], ...]
    origin_seat_id: str
    origin_container_id: str
    origin_cost_usd: float
    origin_latency_ms: float
    created_utc: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "cache_key", _validate_sha256_hex(self.cache_key, "cache_key")
        )
        object.__setattr__(
            self, "app_surface", _require_non_empty_str(self.app_surface, "app_surface")
        )
        object.__setattr__(
            self, "query", _require_non_empty_str(self.query, "query")
        )
        object.__setattr__(
            self,
            "visual_fingerprint",
            _require_non_empty_str(self.visual_fingerprint, "visual_fingerprint"),
        )
        if not isinstance(self.layout_fingerprint, str):
            raise TypeError(
                f"layout_fingerprint must be a str, got {type(self.layout_fingerprint).__name__}"
            )
        object.__setattr__(
            self, "model_slug", _require_non_empty_str(self.model_slug, "model_slug")
        )
        if not isinstance(self.matches, (list, tuple)):
            raise TypeError(
                f"matches must be a sequence of mappings, got {type(self.matches).__name__}"
            )
        normalized_matches: list[dict[str, Any]] = []
        for idx, item in enumerate(self.matches):
            if not isinstance(item, Mapping):
                raise TypeError(
                    f"matches[{idx}] must be a mapping, got {type(item).__name__}"
                )
            item_copy = dict(item)
            _reject_raw_image_payload(item_copy, path=f"SharedGroundingEntry.matches[{idx}]")
            normalized_matches.append(item_copy)
        object.__setattr__(self, "matches", tuple(normalized_matches))
        object.__setattr__(
            self,
            "origin_seat_id",
            _require_non_empty_str(self.origin_seat_id, "origin_seat_id"),
        )
        object.__setattr__(
            self,
            "origin_container_id",
            _require_non_empty_str(self.origin_container_id, "origin_container_id"),
        )
        object.__setattr__(
            self,
            "origin_cost_usd",
            _require_non_negative_finite_float(self.origin_cost_usd, "origin_cost_usd"),
        )
        object.__setattr__(
            self,
            "origin_latency_ms",
            _require_non_negative_finite_float(
                self.origin_latency_ms, "origin_latency_ms"
            ),
        )
        object.__setattr__(
            self, "created_utc", _require_non_empty_str(self.created_utc, "created_utc")
        )
        if not isinstance(self.metadata, Mapping):
            raise TypeError(
                f"metadata must be a mapping, got {type(self.metadata).__name__}"
            )
        meta_copy = dict(self.metadata)
        _reject_raw_image_payload(meta_copy, path="SharedGroundingEntry.metadata")
        _reject_raw_image_payload(
            {
                "app_surface": self.app_surface,
                "query": self.query,
                "visual_fingerprint": self.visual_fingerprint,
                "layout_fingerprint": self.layout_fingerprint,
            },
            path="SharedGroundingEntry.fields",
        )
        object.__setattr__(self, "metadata", meta_copy)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "app_surface": self.app_surface,
            "query": self.query,
            "visual_fingerprint": self.visual_fingerprint,
            "layout_fingerprint": self.layout_fingerprint,
            "model_slug": self.model_slug,
            "matches": [dict(m) for m in self.matches],
            "origin_seat_id": self.origin_seat_id,
            "origin_container_id": self.origin_container_id,
            "origin_cost_usd": self.origin_cost_usd,
            "origin_latency_ms": self.origin_latency_ms,
            "created_utc": self.created_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SharedGroundingEntry:
        if not isinstance(data, Mapping):
            raise TypeError(f"data must be a mapping, got {type(data).__name__}")
        return cls(
            cache_key=data["cache_key"],
            app_surface=data["app_surface"],
            query=data["query"],
            visual_fingerprint=data["visual_fingerprint"],
            layout_fingerprint=data.get("layout_fingerprint", ""),
            model_slug=data.get("model_slug", MODEL_SLUG_JEV_1_16_0),
            matches=tuple(data.get("matches", ())),
            origin_seat_id=data["origin_seat_id"],
            origin_container_id=data["origin_container_id"],
            origin_cost_usd=data.get("origin_cost_usd", 0.0),
            origin_latency_ms=data.get("origin_latency_ms", 0.0),
            created_utc=data["created_utc"],
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(frozen=True)
class SharedCC0AssetEntry:
    """Content-addressed shared CC0 asset metadata record."""

    sha256: str
    asset_name: str
    license_spdx: str
    source_url: str
    shared_path: str
    byte_size: int
    tags: tuple[str, ...]
    origin_seat_id: str
    origin_container_id: str
    origin_download_cost_usd: float
    origin_download_latency_ms: float
    created_utc: str
    provenance: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "sha256", _validate_sha256_hex(self.sha256, "sha256"))
        object.__setattr__(
            self, "asset_name", _require_non_empty_str(self.asset_name, "asset_name")
        )
        object.__setattr__(
            self,
            "license_spdx",
            _require_non_empty_str(self.license_spdx, "license_spdx"),
        )
        if not isinstance(self.source_url, str):
            raise TypeError(
                f"source_url must be a str, got {type(self.source_url).__name__}"
            )
        object.__setattr__(
            self, "shared_path", _require_non_empty_str(self.shared_path, "shared_path")
        )
        object.__setattr__(
            self, "byte_size", _require_int(self.byte_size, "byte_size", min_value=0)
        )
        if not isinstance(self.tags, (list, tuple)):
            raise TypeError(
                f"tags must be a sequence of strings, got {type(self.tags).__name__}"
            )
        normalized_tags = tuple(
            _require_non_empty_str(tag, f"tags[{idx}]")
            for idx, tag in enumerate(self.tags)
        )
        object.__setattr__(self, "tags", normalized_tags)
        object.__setattr__(
            self,
            "origin_seat_id",
            _require_non_empty_str(self.origin_seat_id, "origin_seat_id"),
        )
        object.__setattr__(
            self,
            "origin_container_id",
            _require_non_empty_str(self.origin_container_id, "origin_container_id"),
        )
        object.__setattr__(
            self,
            "origin_download_cost_usd",
            _require_non_negative_finite_float(
                self.origin_download_cost_usd, "origin_download_cost_usd"
            ),
        )
        object.__setattr__(
            self,
            "origin_download_latency_ms",
            _require_non_negative_finite_float(
                self.origin_download_latency_ms, "origin_download_latency_ms"
            ),
        )
        object.__setattr__(
            self, "created_utc", _require_non_empty_str(self.created_utc, "created_utc")
        )
        if not isinstance(self.provenance, Mapping):
            raise TypeError(
                f"provenance must be a mapping, got {type(self.provenance).__name__}"
            )
        prov_copy = dict(self.provenance)
        _reject_raw_image_payload(prov_copy, path="SharedCC0AssetEntry.provenance")
        _reject_raw_image_payload(
            {
                "asset_name": self.asset_name,
                "license_spdx": self.license_spdx,
                "source_url": self.source_url,
                "shared_path": self.shared_path,
                "tags": list(self.tags),
            },
            path="SharedCC0AssetEntry.fields",
        )
        object.__setattr__(self, "provenance", prov_copy)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "asset_name": self.asset_name,
            "license_spdx": self.license_spdx,
            "source_url": self.source_url,
            "shared_path": self.shared_path,
            "byte_size": self.byte_size,
            "tags": list(self.tags),
            "origin_seat_id": self.origin_seat_id,
            "origin_container_id": self.origin_container_id,
            "origin_download_cost_usd": self.origin_download_cost_usd,
            "origin_download_latency_ms": self.origin_download_latency_ms,
            "created_utc": self.created_utc,
            "provenance": dict(self.provenance),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SharedCC0AssetEntry:
        if not isinstance(data, Mapping):
            raise TypeError(f"data must be a mapping, got {type(data).__name__}")
        return cls(
            sha256=data["sha256"],
            asset_name=data["asset_name"],
            license_spdx=data["license_spdx"],
            source_url=data.get("source_url", ""),
            shared_path=data["shared_path"],
            byte_size=data["byte_size"],
            tags=tuple(data.get("tags", ())),
            origin_seat_id=data["origin_seat_id"],
            origin_container_id=data["origin_container_id"],
            origin_download_cost_usd=data.get("origin_download_cost_usd", 0.0),
            origin_download_latency_ms=data.get("origin_download_latency_ms", 0.0),
            created_utc=data["created_utc"],
            provenance=dict(data.get("provenance", {})),
        )


@dataclass(frozen=True)
class SharedCacheReuseReceipt:
    """Verifiable receipt emitted on every shared grounding or CC0 asset cache lookup."""

    receipt_id: str
    kind: Literal["grounding", "cc0_asset"]
    cache_key: str
    cache_hit: bool
    source: str
    origin_seat_id: str | None
    origin_container_id: str | None
    consumer_seat_id: str
    consumer_container_id: str
    latency_ms: float
    cost_usd: float
    saved_usd: float
    saved_latency_ms: float
    model_slug: str | None
    timestamp_utc: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "receipt_id", _require_non_empty_str(self.receipt_id, "receipt_id")
        )
        if self.kind not in ("grounding", "cc0_asset"):
            raise ValueError(
                f"kind must be 'grounding' or 'cc0_asset', got {self.kind!r}"
            )
        object.__setattr__(
            self, "cache_key", _validate_sha256_hex(self.cache_key, "cache_key")
        )
        if not isinstance(self.cache_hit, bool):
            raise TypeError(f"cache_hit must be a bool, got {self.cache_hit!r}")
        if self.source not in (
            "shared_grounding_cache",
            "shared_cc0_asset_cache",
            "miss",
        ):
            raise ValueError(f"invalid source {self.source!r}")
        object.__setattr__(
            self,
            "consumer_seat_id",
            _require_non_empty_str(self.consumer_seat_id, "consumer_seat_id"),
        )
        object.__setattr__(
            self,
            "consumer_container_id",
            _require_non_empty_str(self.consumer_container_id, "consumer_container_id"),
        )
        object.__setattr__(
            self,
            "latency_ms",
            _require_non_negative_finite_float(self.latency_ms, "latency_ms"),
        )
        object.__setattr__(
            self,
            "cost_usd",
            _require_non_negative_finite_float(self.cost_usd, "cost_usd"),
        )
        object.__setattr__(
            self,
            "saved_usd",
            _require_non_negative_finite_float(self.saved_usd, "saved_usd"),
        )
        object.__setattr__(
            self,
            "saved_latency_ms",
            _require_non_negative_finite_float(
                self.saved_latency_ms, "saved_latency_ms"
            ),
        )
        object.__setattr__(
            self,
            "timestamp_utc",
            _require_non_empty_str(self.timestamp_utc, "timestamp_utc"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "kind": self.kind,
            "cache_key": self.cache_key,
            "cache_hit": self.cache_hit,
            "source": self.source,
            "origin_seat_id": self.origin_seat_id,
            "origin_container_id": self.origin_container_id,
            "consumer_seat_id": self.consumer_seat_id,
            "consumer_container_id": self.consumer_container_id,
            "latency_ms": self.latency_ms,
            "cost_usd": self.cost_usd,
            "saved_usd": self.saved_usd,
            "saved_latency_ms": self.saved_latency_ms,
            "model_slug": self.model_slug,
            "timestamp_utc": self.timestamp_utc,
        }


class SharedGroundingAssetCache:
    """Thread-safe, disk-backed content-addressed cache for UI groundings and CC0 assets.

    Provides cross-container and host live visibility: writes persist atomically
    under ``<root_dir>/groundings/<cache_key>.json`` and
    ``<root_dir>/cc0_assets/<sha256>.json``, and reads check memory first then
    disk on miss (populating memory on hit) so separate cache instances sharing
    ``root_dir`` observe writes immediately at sub-millisecond / $0 cost.
    """

    def __init__(
        self,
        root_dir: str | Path,
        *,
        seat_id: str = "host",
        container_id: str = "host",
    ) -> None:
        self.root_dir = Path(root_dir)
        self.seat_id = _require_non_empty_str(seat_id, "seat_id")
        self.container_id = _require_non_empty_str(container_id, "container_id")
        self._groundings_dir = self.root_dir / "groundings"
        self._cc0_assets_dir = self.root_dir / "cc0_assets"
        self._groundings_dir.mkdir(parents=True, exist_ok=True)
        self._cc0_assets_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._groundings: dict[str, SharedGroundingEntry] = {}
        self._cc0_assets: dict[str, SharedCC0AssetEntry] = {}
        self._receipts: list[SharedCacheReuseReceipt] = []
        self._grounding_hits = 0
        self._grounding_misses = 0
        self._cc0_asset_hits = 0
        self._cc0_asset_misses = 0
        self._total_saved_usd = 0.0
        self._total_saved_latency_ms = 0.0

    def _grounding_path(self, cache_key: str) -> Path:
        return self._groundings_dir / f"{cache_key}.json"

    def _cc0_asset_path(self, sha256: str) -> Path:
        return self._cc0_assets_dir / f"{sha256}.json"

    def put_grounding(
        self,
        *,
        app_surface: str,
        query: str,
        visual_fingerprint: str,
        matches: Sequence[Mapping[str, Any]],
        layout_fingerprint: str = "",
        model_slug: str = MODEL_SLUG_JEV_1_16_0,
        origin_seat_id: str | None = None,
        origin_container_id: str | None = None,
        origin_cost_usd: float = 0.0,
        origin_latency_ms: float = 0.0,
        metadata: Mapping[str, Any] | None = None,
        created_utc: str | None = None,
    ) -> SharedGroundingEntry:
        """Store a UI grounding result in memory and atomically on disk."""
        cache_key = compute_grounding_cache_key(
            app_surface=app_surface,
            query=query,
            visual_fingerprint=visual_fingerprint,
            model_slug=model_slug,
            layout_fingerprint=layout_fingerprint,
        )
        entry = SharedGroundingEntry(
            cache_key=cache_key,
            app_surface=app_surface,
            query=query,
            visual_fingerprint=visual_fingerprint,
            layout_fingerprint=layout_fingerprint,
            model_slug=model_slug,
            matches=tuple(dict(m) for m in matches),
            origin_seat_id=origin_seat_id or self.seat_id,
            origin_container_id=origin_container_id or self.container_id,
            origin_cost_usd=origin_cost_usd,
            origin_latency_ms=origin_latency_ms,
            created_utc=created_utc or _utc_now_iso(),
            metadata=dict(metadata) if metadata is not None else {},
        )
        with self._lock:
            _atomic_write_json(self._grounding_path(cache_key), entry.to_dict())
            self._groundings[cache_key] = entry
        return entry

    def get_grounding(
        self,
        *,
        app_surface: str,
        query: str,
        visual_fingerprint: str,
        layout_fingerprint: str = "",
        model_slug: str = MODEL_SLUG_JEV_1_16_0,
        seat_id: str | None = None,
        container_id: str | None = None,
    ) -> tuple[SharedGroundingEntry | None, SharedCacheReuseReceipt]:
        """Look up a UI grounding entry (memory first, then disk) and emit a reuse receipt."""
        t0 = time.perf_counter()
        cache_key = compute_grounding_cache_key(
            app_surface=app_surface,
            query=query,
            visual_fingerprint=visual_fingerprint,
            model_slug=model_slug,
            layout_fingerprint=layout_fingerprint,
        )
        consumer_seat = seat_id or self.seat_id
        consumer_container = container_id or self.container_id

        with self._lock:
            entry = self._groundings.get(cache_key)
            if entry is None:
                disk_path = self._grounding_path(cache_key)
                if disk_path.is_file():
                    raw = json.loads(disk_path.read_text(encoding="utf-8"))
                    entry = SharedGroundingEntry.from_dict(raw)
                    self._groundings[cache_key] = entry

            latency_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
            if entry is not None:
                saved_usd = entry.origin_cost_usd
                saved_latency_ms = max(0.0, entry.origin_latency_ms - latency_ms)
                receipt = SharedCacheReuseReceipt(
                    receipt_id=f"rcpt_{uuid.uuid4().hex}",
                    kind="grounding",
                    cache_key=cache_key,
                    cache_hit=True,
                    source="shared_grounding_cache",
                    origin_seat_id=entry.origin_seat_id,
                    origin_container_id=entry.origin_container_id,
                    consumer_seat_id=consumer_seat,
                    consumer_container_id=consumer_container,
                    latency_ms=latency_ms,
                    cost_usd=0.0,
                    saved_usd=saved_usd,
                    saved_latency_ms=saved_latency_ms,
                    model_slug=entry.model_slug,
                    timestamp_utc=_utc_now_iso(),
                )
                self._grounding_hits += 1
                self._total_saved_usd += saved_usd
                self._total_saved_latency_ms += saved_latency_ms
            else:
                receipt = SharedCacheReuseReceipt(
                    receipt_id=f"rcpt_{uuid.uuid4().hex}",
                    kind="grounding",
                    cache_key=cache_key,
                    cache_hit=False,
                    source="miss",
                    origin_seat_id=None,
                    origin_container_id=None,
                    consumer_seat_id=consumer_seat,
                    consumer_container_id=consumer_container,
                    latency_ms=latency_ms,
                    cost_usd=0.0,
                    saved_usd=0.0,
                    saved_latency_ms=0.0,
                    model_slug=model_slug,
                    timestamp_utc=_utc_now_iso(),
                )
                self._grounding_misses += 1

            self._receipts.append(receipt)
            return entry, receipt

    def put_cc0_asset(
        self,
        *,
        sha256: str,
        asset_name: str,
        license_spdx: str,
        source_url: str,
        shared_path: str | Path,
        byte_size: int,
        tags: Sequence[str] = (),
        origin_seat_id: str | None = None,
        origin_container_id: str | None = None,
        origin_download_cost_usd: float = 0.0,
        origin_download_latency_ms: float = 0.0,
        provenance: Mapping[str, Any] | None = None,
        created_utc: str | None = None,
    ) -> SharedCC0AssetEntry:
        """Store a CC0 asset metadata record in memory and atomically on disk."""
        entry = SharedCC0AssetEntry(
            sha256=sha256,
            asset_name=asset_name,
            license_spdx=license_spdx,
            source_url=source_url,
            shared_path=str(shared_path),
            byte_size=byte_size,
            tags=tuple(tags),
            origin_seat_id=origin_seat_id or self.seat_id,
            origin_container_id=origin_container_id or self.container_id,
            origin_download_cost_usd=origin_download_cost_usd,
            origin_download_latency_ms=origin_download_latency_ms,
            created_utc=created_utc or _utc_now_iso(),
            provenance=dict(provenance) if provenance is not None else {},
        )
        with self._lock:
            _atomic_write_json(self._cc0_asset_path(entry.sha256), entry.to_dict())
            self._cc0_assets[entry.sha256] = entry
        return entry

    def get_cc0_asset(
        self,
        sha256: str,
        *,
        seat_id: str | None = None,
        container_id: str | None = None,
    ) -> tuple[SharedCC0AssetEntry | None, SharedCacheReuseReceipt]:
        """Look up a CC0 asset metadata record (memory first, then disk) and emit a reuse receipt."""
        t0 = time.perf_counter()
        digest = _validate_sha256_hex(sha256, "sha256")
        consumer_seat = seat_id or self.seat_id
        consumer_container = container_id or self.container_id

        with self._lock:
            entry = self._cc0_assets.get(digest)
            if entry is None:
                disk_path = self._cc0_asset_path(digest)
                if disk_path.is_file():
                    raw = json.loads(disk_path.read_text(encoding="utf-8"))
                    entry = SharedCC0AssetEntry.from_dict(raw)
                    self._cc0_assets[digest] = entry

            latency_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
            if entry is not None:
                saved_usd = entry.origin_download_cost_usd
                saved_latency_ms = max(
                    0.0, entry.origin_download_latency_ms - latency_ms
                )
                receipt = SharedCacheReuseReceipt(
                    receipt_id=f"rcpt_{uuid.uuid4().hex}",
                    kind="cc0_asset",
                    cache_key=digest,
                    cache_hit=True,
                    source="shared_cc0_asset_cache",
                    origin_seat_id=entry.origin_seat_id,
                    origin_container_id=entry.origin_container_id,
                    consumer_seat_id=consumer_seat,
                    consumer_container_id=consumer_container,
                    latency_ms=latency_ms,
                    cost_usd=0.0,
                    saved_usd=saved_usd,
                    saved_latency_ms=saved_latency_ms,
                    model_slug=None,
                    timestamp_utc=_utc_now_iso(),
                )
                self._cc0_asset_hits += 1
                self._total_saved_usd += saved_usd
                self._total_saved_latency_ms += saved_latency_ms
            else:
                receipt = SharedCacheReuseReceipt(
                    receipt_id=f"rcpt_{uuid.uuid4().hex}",
                    kind="cc0_asset",
                    cache_key=digest,
                    cache_hit=False,
                    source="miss",
                    origin_seat_id=None,
                    origin_container_id=None,
                    consumer_seat_id=consumer_seat,
                    consumer_container_id=consumer_container,
                    latency_ms=latency_ms,
                    cost_usd=0.0,
                    saved_usd=0.0,
                    saved_latency_ms=0.0,
                    model_slug=None,
                    timestamp_utc=_utc_now_iso(),
                )
                self._cc0_asset_misses += 1

            self._receipts.append(receipt)
            return entry, receipt

    def telemetry_snapshot(self) -> dict[str, Any]:
        """Return a thread-safe telemetry snapshot of cache reuse and savings."""
        with self._lock:
            total_hits = self._grounding_hits + self._cc0_asset_hits
            total_misses = self._grounding_misses + self._cc0_asset_misses
            total_lookups = total_hits + total_misses
            hit_rate = (total_hits / float(total_lookups)) if total_lookups else 0.0
            return {
                "root_dir": str(self.root_dir),
                "seat_id": self.seat_id,
                "container_id": self.container_id,
                "grounding_hits": self._grounding_hits,
                "grounding_misses": self._grounding_misses,
                "cc0_asset_hits": self._cc0_asset_hits,
                "cc0_asset_misses": self._cc0_asset_misses,
                "total_hits": total_hits,
                "total_misses": total_misses,
                "total_lookups": total_lookups,
                "hit_rate": hit_rate,
                "total_saved_usd": self._total_saved_usd,
                "total_saved_latency_ms": self._total_saved_latency_ms,
                "cached_grounding_count": len(self._groundings),
                "cached_cc0_asset_count": len(self._cc0_assets),
                "total_receipts": len(self._receipts),
            }

    def export_receipts(self) -> list[dict[str, Any]]:
        """Export all recorded reuse receipts as JSON-serializable dicts."""
        with self._lock:
            return [r.to_dict() for r in self._receipts]

