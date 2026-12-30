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

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import math
import time
from typing import Any, Literal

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
            raise ValueError(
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
