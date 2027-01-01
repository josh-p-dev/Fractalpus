"""Read-only UIA element + pixel-hash fusion matcher.

Canon Law 1: Strictly read-only perception validation. Zero mutation, click,
invoke, set-value, or OS input synthesis code lives in this module.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_VALID_STATUSES = frozenset({"aligned", "occluded", "drifted", "stale", "missing"})


@dataclass(frozen=True)
class ElementBounds:
    """Axis-aligned bounding box in screen/window pixels."""

    x: float
    y: float
    width: float
    height: float


@dataclass(frozen=True)
class UIAElementObservation:
    """Read-only UIA element observation paired with a perceptual pixel hash."""

    element_id: str
    role: str
    name: str
    bounds: ElementBounds
    pixel_hash: str | int
    age_ms: int = 0
    frame_epoch: int | None = None
    occluded: bool = False


@dataclass(frozen=True)
class FusionMatchPolicy:
    """Thresholds controlling read-only UIA + pixel-hash fusion verification."""

    max_position_drift_px: float = 4.0
    max_size_drift_px: float = 4.0
    max_hamming_distance: int = 8
    max_age_ms: int = 1000
    min_iou: float = 0.75
    min_confidence: float = 0.75
    hash_bit_width: int = 64


@dataclass(frozen=True)
class FusionMatchVerdict:
    """Structured fail-closed verdict for a single element fusion check."""

    ok: bool
    status: str
    confidence: float
    element_id: str
    reasons: tuple[str, ...] = ()
    position_delta_px: tuple[float, float] | None = None
    size_delta_px: tuple[float, float] | None = None
    iou: float | None = None
    hamming_distance: int | None = None
    hash_agreement: float | None = None
    age_ms: int | None = None
    read_only: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Serialize the verdict into a plain JSON-friendly dictionary."""
        return {
            "ok": bool(self.ok and self.status == "aligned"),
            "read_only": True,
            "status": self.status,
            "confidence": self.confidence,
            "element_id": self.element_id,
            "reasons": list(self.reasons),
            "position_delta_px": (
                list(self.position_delta_px)
                if self.position_delta_px is not None
                else None
            ),
            "size_delta_px": (
                list(self.size_delta_px) if self.size_delta_px is not None else None
            ),
            "iou": self.iou,
            "hamming_distance": self.hamming_distance,
            "hash_agreement": self.hash_agreement,
            "age_ms": self.age_ms,
        }


def _validate_bit_width(bit_width: int) -> int:
    if isinstance(bit_width, bool) or not isinstance(bit_width, int) or bit_width <= 0:
        raise ValueError(f"bit_width must be a positive int, got {bit_width!r}")
    return bit_width


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


def normalize_pixel_hash(value: str | int, *, bit_width: int = 64) -> int:
    """Normalize a hex string or non-negative integer pixel hash into an int."""
    width = _validate_bit_width(bit_width)
    if isinstance(value, bool):
        raise TypeError("pixel_hash must not be a bool")

    if isinstance(value, int):
        if value < 0:
            raise ValueError("pixel_hash must be non-negative")
        parsed = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError("pixel_hash must be a non-empty hex string")
        if raw.startswith(("0x", "0X")):
            hex_body = raw[2:]
            if not hex_body:
                raise ValueError(f"invalid hex pixel_hash: {value!r}")
        else:
            hex_body = raw
        try:
            parsed = int(hex_body, 16)
        except ValueError as exc:
            raise ValueError(f"invalid hex pixel_hash: {value!r}") from exc
        if parsed < 0:
            raise ValueError("pixel_hash must be non-negative")
    else:
        raise TypeError(f"unsupported pixel_hash type: {type(value).__name__}")

    mask = (1 << width) - 1
    return parsed & mask


def compute_hamming_distance(
    expected: str | int,
    observed: str | int,
    *,
    bit_width: int = 64,
) -> int:
    """Return the Hamming distance between two perceptual pixel hashes."""
    width = _validate_bit_width(bit_width)
    h_exp = normalize_pixel_hash(expected, bit_width=width)
    h_obs = normalize_pixel_hash(observed, bit_width=width)
    return (h_exp ^ h_obs).bit_count()


def compute_hash_agreement(
    expected: str | int,
    observed: str | int,
    *,
    bit_width: int = 64,
) -> float:
    """Return normalized perceptual hash agreement in ``[0.0, 1.0]``."""
    width = _validate_bit_width(bit_width)
    dist = compute_hamming_distance(expected, observed, bit_width=width)
    return _clamp01(1.0 - (dist / float(width)))


def compute_bounds_iou(a: ElementBounds, b: ElementBounds) -> float:
    """Compute intersection-over-union (IoU) for two axis-aligned bounding boxes."""
    if not (
        _is_finite_number(a.x)
        and _is_finite_number(a.y)
        and _is_finite_number(a.width)
        and _is_finite_number(a.height)
        and _is_finite_number(b.x)
        and _is_finite_number(b.y)
        and _is_finite_number(b.width)
        and _is_finite_number(b.height)
    ):
        return 0.0
    if a.width < 0 or a.height < 0 or b.width < 0 or b.height < 0:
        return 0.0

    ax1 = float(a.x)
    ay1 = float(a.y)
    ax2 = ax1 + float(a.width)
    ay2 = ay1 + float(a.height)

    bx1 = float(b.x)
    by1 = float(b.y)
    bx2 = bx1 + float(b.width)
    by2 = by1 + float(b.height)

    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)

    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih

    area_a = float(a.width) * float(a.height)
    area_b = float(b.width) * float(b.height)
    union = area_a + area_b - inter
    if union <= 0.0:
        return 0.0
    return _clamp01(inter / union)


def _coerce_bounds(raw: Any) -> tuple[ElementBounds | None, str | None]:
    if isinstance(raw, ElementBounds):
        x, y, w, h = raw.x, raw.y, raw.width, raw.height
    elif isinstance(raw, Mapping):
        if not all(k in raw for k in ("x", "y", "width", "height")):
            return None, "BOUNDS_MISSING_FIELDS"
        x, y, w, h = raw["x"], raw["y"], raw["width"], raw["height"]
    else:
        return None, "BOUNDS_INVALID_TYPE"

    if not (
        _is_finite_number(x)
        and _is_finite_number(y)
        and _is_finite_number(w)
        and _is_finite_number(h)
    ):
        return None, "BOUNDS_NON_FINITE"
    if float(w) < 0.0 or float(h) < 0.0:
        return None, "BOUNDS_NEGATIVE_SIZE"
    return ElementBounds(float(x), float(y), float(w), float(h)), None


def _coerce_observation(
    raw: UIAElementObservation | Mapping[str, Any] | None,
    *,
    label: str,
) -> tuple[UIAElementObservation | None, str, tuple[str, ...]]:
    if raw is None:
        return None, "", (f"{label}_MISSING",)

    if isinstance(raw, UIAElementObservation):
        element_id = str(raw.element_id).strip() if isinstance(raw.element_id, str) else ""
        if not element_id:
            return None, "", (f"{label}_EMPTY_ELEMENT_ID",)
        if not isinstance(raw.role, str) or not isinstance(raw.name, str):
            return None, element_id, (f"{label}_INVALID_METADATA",)
        bounds, bounds_err = _coerce_bounds(raw.bounds)
        if bounds is None:
            return None, element_id, (f"{label}_{bounds_err}",)
        if isinstance(raw.age_ms, bool) or not isinstance(raw.age_ms, int) or raw.age_ms < 0:
            return None, element_id, (f"{label}_INVALID_AGE_MS",)
        if raw.frame_epoch is not None and (
            isinstance(raw.frame_epoch, bool) or not isinstance(raw.frame_epoch, int)
        ):
            return None, element_id, (f"{label}_INVALID_FRAME_EPOCH",)
        if not isinstance(raw.occluded, bool):
            return None, element_id, (f"{label}_INVALID_OCCLUDED_FLAG",)
        obs = UIAElementObservation(
            element_id=element_id,
            role=raw.role,
            name=raw.name,
            bounds=bounds,
            pixel_hash=raw.pixel_hash,
            age_ms=raw.age_ms,
            frame_epoch=raw.frame_epoch,
            occluded=raw.occluded,
        )
        return obs, element_id, ()

    if isinstance(raw, Mapping):
        raw_id = raw.get("element_id")
        element_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not element_id:
            return None, "", (f"{label}_EMPTY_ELEMENT_ID",)
        role = raw.get("role", "")
        name = raw.get("name", "")
        if not isinstance(role, str) or not isinstance(name, str):
            return None, element_id, (f"{label}_INVALID_METADATA",)
        bounds, bounds_err = _coerce_bounds(raw.get("bounds"))
        if bounds is None:
            return None, element_id, (f"{label}_{bounds_err}",)
        if "pixel_hash" not in raw:
            return None, element_id, (f"{label}_MISSING_PIXEL_HASH",)
        raw_age = raw.get("age_ms", 0)
        if isinstance(raw_age, bool) or not isinstance(raw_age, int) or raw_age < 0:
            return None, element_id, (f"{label}_INVALID_AGE_MS",)
        raw_epoch = raw.get("frame_epoch")
        if raw_epoch is not None and (
            isinstance(raw_epoch, bool) or not isinstance(raw_epoch, int)
        ):
            return None, element_id, (f"{label}_INVALID_FRAME_EPOCH",)
        raw_occluded = raw.get("occluded", False)
        if not isinstance(raw_occluded, bool):
            return None, element_id, (f"{label}_INVALID_OCCLUDED_FLAG",)
        obs = UIAElementObservation(
            element_id=element_id,
            role=role,
            name=name,
            bounds=bounds,
            pixel_hash=raw["pixel_hash"],
            age_ms=raw_age,
            frame_epoch=raw_epoch,
            occluded=raw_occluded,
        )
        return obs, element_id, ()

    return None, "", (f"{label}_INVALID_TYPE",)


def _missing_verdict(
    element_id: str,
    reasons: tuple[str, ...],
    *,
    age_ms: int | None = None,
) -> FusionMatchVerdict:
    return FusionMatchVerdict(
        ok=False,
        status="missing",
        confidence=0.0,
        element_id=element_id,
        reasons=reasons,
        age_ms=age_ms,
        read_only=True,
    )


def match_element_observation(
    expected: UIAElementObservation | Mapping[str, Any] | None,
    observed: UIAElementObservation | Mapping[str, Any] | None,
    *,
    policy: FusionMatchPolicy | None = None,
) -> FusionMatchVerdict:
    """Compare an expected UIA element observation with a live read-only observation."""
    cfg = policy or FusionMatchPolicy()
    try:
        bit_width = _validate_bit_width(cfg.hash_bit_width)
    except ValueError:
        return _missing_verdict("", ("POLICY_INVALID_HASH_BIT_WIDTH",))

    exp, exp_id, exp_errs = _coerce_observation(expected, label="EXPECTED")
    obs, obs_id, obs_errs = _coerce_observation(observed, label="OBSERVED")
    element_id = exp_id or obs_id

    if exp is None or obs is None:
        return _missing_verdict(element_id, exp_errs + obs_errs)

    try:
        exp_hash = normalize_pixel_hash(exp.pixel_hash, bit_width=bit_width)
    except ValueError:
        return _missing_verdict(element_id, ("EXPECTED_INVALID_PIXEL_HASH",), age_ms=obs.age_ms)

    try:
        obs_hash = normalize_pixel_hash(obs.pixel_hash, bit_width=bit_width)
    except ValueError:
        return _missing_verdict(element_id, ("OBSERVED_INVALID_PIXEL_HASH",), age_ms=obs.age_ms)

    if exp.element_id != obs.element_id:
        return _missing_verdict(
            exp.element_id,
            ("ELEMENT_ID_MISMATCH",),
            age_ms=obs.age_ms,
        )

    stale_reasons: list[str] = []
    if obs.age_ms > cfg.max_age_ms:
        stale_reasons.append("OBSERVED_STALE")
    if exp.age_ms > cfg.max_age_ms:
        stale_reasons.append("EXPECTED_STALE")
    if (
        exp.frame_epoch is not None
        and obs.frame_epoch is not None
        and exp.frame_epoch != obs.frame_epoch
    ):
        stale_reasons.append("FRAME_EPOCH_MISMATCH")

    dx = obs.bounds.x - exp.bounds.x
    dy = obs.bounds.y - exp.bounds.y
    dw = obs.bounds.width - exp.bounds.width
    dh = obs.bounds.height - exp.bounds.height
    iou = compute_bounds_iou(exp.bounds, obs.bounds)
    hamming = (exp_hash ^ obs_hash).bit_count()
    hash_agreement = _clamp01(1.0 - (hamming / float(bit_width)))

    pos_delta = (dx, dy)
    size_delta = (dw, dh)

    if stale_reasons:
        return FusionMatchVerdict(
            ok=False,
            status="stale",
            confidence=0.0,
            element_id=exp.element_id,
            reasons=tuple(stale_reasons),
            position_delta_px=pos_delta,
            size_delta_px=size_delta,
            iou=iou,
            hamming_distance=hamming,
            hash_agreement=hash_agreement,
            age_ms=obs.age_ms,
            read_only=True,
        )

    drift_reasons: list[str] = []
    if abs(dx) > cfg.max_position_drift_px or abs(dy) > cfg.max_position_drift_px:
        drift_reasons.append("POSITION_DRIFT")
    if abs(dw) > cfg.max_size_drift_px or abs(dh) > cfg.max_size_drift_px:
        drift_reasons.append("SIZE_DRIFT")
    if iou < cfg.min_iou:
        drift_reasons.append("LOW_IOU")
    if exp.role != obs.role:
        drift_reasons.append("ROLE_MISMATCH")
    if exp.name != obs.name:
        drift_reasons.append("NAME_MISMATCH")

    occluded_reasons: list[str] = []
    if exp.occluded:
        occluded_reasons.append("EXPECTED_OCCLUDED")
    if obs.occluded:
        occluded_reasons.append("OBSERVED_OCCLUDED")

    geometry_aligned = not drift_reasons
    hash_mismatch = hamming > cfg.max_hamming_distance
    if hash_mismatch and geometry_aligned:
        occluded_reasons.append("PIXEL_HASH_OCCLUSION")

    if cfg.max_age_ms > 0:
        max_age = max(exp.age_ms, obs.age_ms)
        freshness = _clamp01(1.0 - (max_age / float(cfg.max_age_ms)))
    else:
        freshness = 1.0 if (exp.age_ms == 0 and obs.age_ms == 0) else 0.0

    # Weighted fusion confidence combining geometry (IoU), visual match, and freshness.
    confidence = _clamp01((0.45 * iou) + (0.45 * hash_agreement) + (0.10 * freshness))

    if occluded_reasons:
        return FusionMatchVerdict(
            ok=False,
            status="occluded",
            confidence=confidence,
            element_id=exp.element_id,
            reasons=tuple(occluded_reasons + drift_reasons),
            position_delta_px=pos_delta,
            size_delta_px=size_delta,
            iou=iou,
            hamming_distance=hamming,
            hash_agreement=hash_agreement,
            age_ms=obs.age_ms,
            read_only=True,
        )

    if drift_reasons:
        all_reasons = list(drift_reasons)
        if hash_mismatch:
            all_reasons.append("PIXEL_HASH_MISMATCH")
        return FusionMatchVerdict(
            ok=False,
            status="drifted",
            confidence=confidence,
            element_id=exp.element_id,
            reasons=tuple(all_reasons),
            position_delta_px=pos_delta,
            size_delta_px=size_delta,
            iou=iou,
            hamming_distance=hamming,
            hash_agreement=hash_agreement,
            age_ms=obs.age_ms,
            read_only=True,
        )

    if confidence < cfg.min_confidence:
        status = "occluded" if hash_agreement < iou else "drifted"
        return FusionMatchVerdict(
            ok=False,
            status=status,
            confidence=confidence,
            element_id=exp.element_id,
            reasons=("LOW_CONFIDENCE",),
            position_delta_px=pos_delta,
            size_delta_px=size_delta,
            iou=iou,
            hamming_distance=hamming,
            hash_agreement=hash_agreement,
            age_ms=obs.age_ms,
            read_only=True,
        )

    return FusionMatchVerdict(
        ok=True,
        status="aligned",
        confidence=confidence,
        element_id=exp.element_id,
        reasons=("ALIGNED",),
        position_delta_px=pos_delta,
        size_delta_px=size_delta,
        iou=iou,
        hamming_distance=hamming,
        hash_agreement=hash_agreement,
        age_ms=obs.age_ms,
        read_only=True,
    )


def _index_elements(
    elements: Mapping[str, Any] | list[Any] | tuple[Any, ...],
) -> dict[str, Any]:
    indexed: dict[str, Any] = {}
    if isinstance(elements, Mapping):
        for key, value in elements.items():
            eid = str(key).strip()
            if eid:
                indexed[eid] = value
    elif isinstance(elements, (list, tuple)):
        for item in elements:
            if isinstance(item, UIAElementObservation):
                eid = item.element_id.strip()
                if eid:
                    indexed[eid] = item
            elif isinstance(item, Mapping):
                raw_id = item.get("element_id")
                if isinstance(raw_id, str) and raw_id.strip():
                    indexed[raw_id.strip()] = item
    return indexed


def match_snapshot_elements(
    expected_elements: Mapping[str, Any] | list[Any] | tuple[Any, ...],
    observed_elements: Mapping[str, Any] | list[Any] | tuple[Any, ...],
    *,
    policy: FusionMatchPolicy | None = None,
) -> dict[str, FusionMatchVerdict]:
    """Run read-only fusion verification across all elements in a snapshot."""
    exp_map = _index_elements(expected_elements)
    obs_map = _index_elements(observed_elements)
    verdicts: dict[str, FusionMatchVerdict] = {}
    for element_id, expected_item in exp_map.items():
        observed_item = obs_map.get(element_id)
        verdicts[element_id] = match_element_observation(
            expected_item,
            observed_item,
            policy=policy,
        )
    return verdicts
