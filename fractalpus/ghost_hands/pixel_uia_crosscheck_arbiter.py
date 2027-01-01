"""Read-only pixel-hash and accessibility-tree cross-check arbiter (BE-2 / #8158).

Enforces Canon Law 1 read-only perception:
- Computes deterministic SHA-256 hashes over live PNG pixel regions corresponding
  to read-only ``AxElement`` bounding boxes (clamped to frame dimensions).
- Detects degenerate bounds, out-of-bounds coordinates, unexpected pixel
  divergence against a previous frame, and expected-region-hash mismatches.
- Fails closed with ``CanonLawViolationError`` on any write or mutate flag.
- Persists JSON receipts atomically via ``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.ghost_hands.perception import AxElement, decode_png
from fractalpus.ghost_hands.seat_runtime import CanonLawViolationError

__all__ = [
    "ElementCrosscheckResult",
    "PixelUiaCrosscheckReport",
    "crosscheck_pixel_uia",
    "write_crosscheck_receipt",
]

_VALID_VERIFICATION_LEVELS: frozenset[str] = frozenset({"unit_verified", "live_verified"})


def _extract_region_rgb(
    pixels: bytearray,
    width: int,
    channels: int,
    clamped: tuple[int, int, int, int],
) -> bytes:
    """Return tightly packed RGB bytes for a clamped ``(x1, y1, x2, y2)`` region."""
    x1, y1, x2, y2 = clamped
    if x2 <= x1 or y2 <= y1:
        return b""
    stride = width * channels
    out = bytearray((x2 - x1) * (y2 - y1) * 3)
    dst = 0
    for y in range(y1, y2):
        row_offset = y * stride
        for x in range(x1, x2):
            src = row_offset + x * channels
            out[dst] = pixels[src]
            out[dst + 1] = pixels[src + 1]
            out[dst + 2] = pixels[src + 2]
            dst += 3
    return bytes(out)


def _clamp_bounds(
    bounds: tuple[int, int, int, int],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    """Clamp ``(x1, y1, x2, y2)`` to inclusive frame extents ``[0, w] x [0, h]``."""
    x1, y1, x2, y2 = bounds
    return (
        max(0, min(width, x1)),
        max(0, min(height, y1)),
        max(0, min(width, x2)),
        max(0, min(height, y2)),
    )


def _rgb_changed_ratio(current_rgb: bytes, previous_rgb: bytes) -> float:
    """Return fraction of RGB pixels that differ between two equal-sized buffers."""
    total_pixels = len(current_rgb) // 3
    if total_pixels == 0:
        return 0.0
    changed = 0
    for idx in range(0, len(current_rgb), 3):
        if (
            current_rgb[idx] != previous_rgb[idx]
            or current_rgb[idx + 1] != previous_rgb[idx + 1]
            or current_rgb[idx + 2] != previous_rgb[idx + 2]
        ):
            changed += 1
    return changed / total_pixels


@dataclass(frozen=True)
class ElementCrosscheckResult:
    """Cross-check verdict for a single read-only accessibility element."""

    element_id: str
    role: str
    bounds: tuple[int, int, int, int]
    region_pixel_sha256: str
    previous_pixel_sha256: str | None
    changed_ratio: float
    out_of_bounds: bool
    degenerate_bounds: bool
    stale_or_desynced: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "element_id": self.element_id,
            "role": self.role,
            "bounds": list(self.bounds),
            "region_pixel_sha256": self.region_pixel_sha256,
            "previous_pixel_sha256": self.previous_pixel_sha256,
            "changed_ratio": self.changed_ratio,
            "out_of_bounds": self.out_of_bounds,
            "degenerate_bounds": self.degenerate_bounds,
            "stale_or_desynced": self.stale_or_desynced,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class PixelUiaCrosscheckReport:
    """Aggregate report from pixel-hash vs. read-only AX-tree cross-checking."""

    ok: bool
    dispatch_allowed: bool
    verification_level: str
    reasons: tuple[str, ...]
    frame_sha256: str
    compared_frame_sha256: str | None
    total_elements: int
    desynced_count: int
    out_of_bounds_count: int
    stale_count: int
    elements: tuple[ElementCrosscheckResult, ...]
    report_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "ok": self.ok,
            "dispatch_allowed": self.dispatch_allowed,
            "verification_level": self.verification_level,
            "reasons": list(self.reasons),
            "frame_sha256": self.frame_sha256,
            "compared_frame_sha256": self.compared_frame_sha256,
            "total_elements": self.total_elements,
            "desynced_count": self.desynced_count,
            "out_of_bounds_count": self.out_of_bounds_count,
            "stale_count": self.stale_count,
            "elements": [elem.to_dict() for elem in self.elements],
            "report_sha256": self.report_sha256,
        }


def write_crosscheck_receipt(
    report: PixelUiaCrosscheckReport,
    path: Path | str,
) -> Path:
    """Atomically write ``report`` as a JSON receipt using ``atomic_write_json``."""
    target = Path(path)
    atomic_write_json(target, report.to_dict())
    return target


def crosscheck_pixel_uia(
    frame_png: bytes,
    ax_elements: Sequence[AxElement],
    *,
    previous_frame_png: bytes | None = None,
    expected_region_hashes: Mapping[str, str] | None = None,
    allow_write: bool = False,
    mutate: bool = False,
    verification_level: str = "unit_verified",
    live_verified: bool = False,
    receipt_path: Path | str | None = None,
) -> PixelUiaCrosscheckReport:
    """Cross-check live frame pixel hashes against read-only AX element bounds.

    Raises ``CanonLawViolationError`` if ``allow_write`` or ``mutate`` is true.
    Raises ``ValueError`` if ``verification_level="live_verified"`` is requested
    without ``live_verified=True``.
    """
    if allow_write or mutate:
        raise CanonLawViolationError(
            "Canon Law 1 violation: pixel/UIA cross-check is strictly read-only"
        )
    if verification_level not in _VALID_VERIFICATION_LEVELS:
        raise ValueError(
            f"Unsupported verification_level {verification_level!r}; "
            f"expected one of {sorted(_VALID_VERIFICATION_LEVELS)}"
        )
    if verification_level == "live_verified" and not live_verified:
        raise ValueError(
            "Honesty Ladder violation: verification_level='live_verified' "
            "requires explicit live_verified=True evidence"
        )

    frame_bytes = bytes(frame_png)
    frame_sha256 = hashlib.sha256(frame_bytes).hexdigest()
    width, height, channels, pixels = decode_png(frame_bytes)

    report_reasons: list[str] = []
    compared_frame_sha256: str | None = None
    prev_dims_match = False
    prev_channels = 0
    prev_pixels: bytearray | None = None

    if previous_frame_png is not None:
        prev_bytes = bytes(previous_frame_png)
        compared_frame_sha256 = hashlib.sha256(prev_bytes).hexdigest()
        pw, ph, pc, pp = decode_png(prev_bytes)
        if pw == width and ph == height:
            prev_dims_match = True
            prev_channels = pc
            prev_pixels = pp
        else:
            report_reasons.append(
                f"compared_frame_dimension_mismatch:{width}x{height}!={pw}x{ph}"
            )

    expected_map = expected_region_hashes or {}
    element_results: list[ElementCrosscheckResult] = []
    desynced_count = 0
    out_of_bounds_count = 0
    stale_count = 0

    for elem in ax_elements:
        x1, y1, x2, y2 = elem.bbox
        degenerate = x2 <= x1 or y2 <= y1
        out_of_bounds = x1 < 0 or y1 < 0 or x2 > width or y2 > height
        clamped = _clamp_bounds((x1, y1, x2, y2), width, height)

        current_rgb = _extract_region_rgb(pixels, width, channels, clamped)
        region_sha256 = hashlib.sha256(current_rgb).hexdigest()

        elem_reasons: list[str] = []
        previous_sha256: str | None = None
        changed_ratio = 0.0
        stale_or_desynced = False

        if degenerate:
            elem_reasons.append("degenerate_bounds")
        if out_of_bounds:
            elem_reasons.append("out_of_bounds")
            out_of_bounds_count += 1

        expected_sha = expected_map.get(elem.element_id)
        if expected_sha is not None and region_sha256 != expected_sha:
            stale_or_desynced = True
            elem_reasons.append("expected_region_hash_mismatch")

        if prev_dims_match and prev_pixels is not None and not degenerate:
            prev_rgb = _extract_region_rgb(prev_pixels, width, prev_channels, clamped)
            previous_sha256 = hashlib.sha256(prev_rgb).hexdigest()
            changed_ratio = _rgb_changed_ratio(current_rgb, prev_rgb)
            if changed_ratio > 0.0 and (expected_sha is None or region_sha256 != expected_sha):
                stale_or_desynced = True
                elem_reasons.append("pixel_divergence_from_previous")

        if stale_or_desynced:
            desynced_count += 1
            if "pixel_divergence_from_previous" in elem_reasons:
                stale_count += 1

        for reason in elem_reasons:
            report_reasons.append(f"{elem.element_id}:{reason}")

        element_results.append(
            ElementCrosscheckResult(
                element_id=elem.element_id,
                role=elem.role,
                bounds=(x1, y1, x2, y2),
                region_pixel_sha256=region_sha256,
                previous_pixel_sha256=previous_sha256,
                changed_ratio=changed_ratio,
                out_of_bounds=out_of_bounds,
                degenerate_bounds=degenerate,
                stale_or_desynced=stale_or_desynced,
                reasons=tuple(elem_reasons),
            )
        )

    ok = not report_reasons
    elements_tuple = tuple(element_results)

    canonical_payload = json.dumps(
        {
            "ok": ok,
            "dispatch_allowed": ok,
            "verification_level": verification_level,
            "reasons": report_reasons,
            "frame_sha256": frame_sha256,
            "compared_frame_sha256": compared_frame_sha256,
            "total_elements": len(elements_tuple),
            "desynced_count": desynced_count,
            "out_of_bounds_count": out_of_bounds_count,
            "stale_count": stale_count,
            "elements": [elem.to_dict() for elem in elements_tuple],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    report_sha256 = hashlib.sha256(canonical_payload).hexdigest()

    report = PixelUiaCrosscheckReport(
        ok=ok,
        dispatch_allowed=ok,
        verification_level=verification_level,
        reasons=tuple(report_reasons),
        frame_sha256=frame_sha256,
        compared_frame_sha256=compared_frame_sha256,
        total_elements=len(elements_tuple),
        desynced_count=desynced_count,
        out_of_bounds_count=out_of_bounds_count,
        stale_count=stale_count,
        elements=elements_tuple,
        report_sha256=report_sha256,
    )

    if receipt_path is not None:
        write_crosscheck_receipt(report, receipt_path)

    return report
