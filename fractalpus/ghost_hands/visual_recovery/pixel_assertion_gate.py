"""Pure-stdlib PNG pixel-delta assertion gate for Ghost Hands visual recovery.

Reuses the PNG decoding, cropping, 64-bit dHash, and ``#000000`` privacy
redaction primitives from :mod:`fractalpus.ghost_hands.jev_vision_pyramid`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fractalpus.ghost_hands.jev_vision_pyramid import (
    compute_dhash_64,
    crop_png_bytes,
    dhash_hamming_distance,
    load_png_rgb,
    redact_png_regions,
)

AnomalyState = Literal[
    "passed",
    "zero_delta",
    "unchanged_target_roi",
    "unexpected_screen_shift",
    "focus_shift",
]


def _read_png_bytes(image: bytes | bytearray | str | Path) -> bytes:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image)
    return Path(image).read_bytes()


def _clamp_roi(
    roi: tuple[int, int, int, int],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    x, y, w, h = int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])
    x0 = max(0, min(width - 1, x))
    y0 = max(0, min(height - 1, y))
    x1 = max(x0 + 1, min(width, x + max(1, w)))
    y1 = max(y0 + 1, min(height, y + max(1, h)))
    return (x0, y0, x1 - x0, y1 - y0)


@dataclass(frozen=True)
class PixelAssertionVerdict:
    """Immutable verdict produced by :class:`PixelAssertionGate`."""

    ok: bool
    anomaly_state: AnomalyState
    pre_capture_sha256: str
    post_capture_sha256: str
    full_frame_changed_ratio: float
    full_frame_mean_rgb_delta: float
    target_roi_changed_ratio: float | None
    outside_roi_changed_ratio: float | None
    dhash_hamming_distance: int
    target_roi: tuple[int, int, int, int] | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "anomaly_state": self.anomaly_state,
            "pre_capture_sha256": self.pre_capture_sha256,
            "post_capture_sha256": self.post_capture_sha256,
            "full_frame_changed_ratio": self.full_frame_changed_ratio,
            "full_frame_mean_rgb_delta": self.full_frame_mean_rgb_delta,
            "target_roi_changed_ratio": self.target_roi_changed_ratio,
            "outside_roi_changed_ratio": self.outside_roi_changed_ratio,
            "dhash_hamming_distance": self.dhash_hamming_distance,
            "target_roi": list(self.target_roi) if self.target_roi is not None else None,
            "reason": self.reason,
        }


class PixelAssertionGate:
    """Fail-closed pixel-delta assertion gate for pre/post action PNG frames."""

    def __init__(
        self,
        *,
        channel_delta_threshold: int = 8,
        min_full_frame_changed_ratio: float = 0.0005,
        min_target_roi_changed_ratio: float = 0.005,
        unexpected_screen_shift_ratio: float = 0.45,
        unexpected_screen_shift_dhash: int = 12,
        focus_shift_outside_ratio: float = 0.02,
        force_stdlib: bool = False,
    ) -> None:
        self.channel_delta_threshold = max(1, int(channel_delta_threshold))
        self.min_full_frame_changed_ratio = max(0.0, float(min_full_frame_changed_ratio))
        self.min_target_roi_changed_ratio = max(0.0, float(min_target_roi_changed_ratio))
        self.unexpected_screen_shift_ratio = max(0.0, min(1.0, float(unexpected_screen_shift_ratio)))
        self.unexpected_screen_shift_dhash = max(0, int(unexpected_screen_shift_dhash))
        self.focus_shift_outside_ratio = max(0.0, min(1.0, float(focus_shift_outside_ratio)))
        self.force_stdlib = bool(force_stdlib)

    def assert_delta(
        self,
        pre_png: bytes | bytearray | str | Path,
        post_png: bytes | bytearray | str | Path,
        *,
        target_roi: tuple[int, int, int, int] | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] = (),
    ) -> PixelAssertionVerdict:
        """Compare ``pre_png`` and ``post_png`` and classify any visual anomaly."""
        pre_bytes = _read_png_bytes(pre_png)
        post_bytes = _read_png_bytes(post_png)

        if sensitive_regions:
            pre_bytes, _ = redact_png_regions(
                pre_bytes,
                sensitive_regions,
                fill_rgb=(0, 0, 0),
                force_stdlib=self.force_stdlib,
            )
            post_bytes, _ = redact_png_regions(
                post_bytes,
                sensitive_regions,
                fill_rgb=(0, 0, 0),
                force_stdlib=self.force_stdlib,
            )

        pre_sha = hashlib.sha256(pre_bytes).hexdigest()
        post_sha = hashlib.sha256(post_bytes).hexdigest()

        pre_w, pre_h, pre_rgb = load_png_rgb(pre_bytes, force_stdlib=self.force_stdlib)
        post_w, post_h, post_rgb = load_png_rgb(post_bytes, force_stdlib=self.force_stdlib)

        pre_dhash = compute_dhash_64(pre_bytes, force_stdlib=self.force_stdlib)
        post_dhash = compute_dhash_64(post_bytes, force_stdlib=self.force_stdlib)
        hamming = dhash_hamming_distance(pre_dhash, post_dhash)

        clamped_roi: tuple[int, int, int, int] | None = None
        if target_roi is not None:
            clamped_roi = _clamp_roi(target_roi, pre_w, pre_h)

        if (pre_w, pre_h) != (post_w, post_h):
            return PixelAssertionVerdict(
                ok=False,
                anomaly_state="unexpected_screen_shift",
                pre_capture_sha256=pre_sha,
                post_capture_sha256=post_sha,
                full_frame_changed_ratio=1.0,
                full_frame_mean_rgb_delta=255.0,
                target_roi_changed_ratio=1.0 if clamped_roi is not None else None,
                outside_roi_changed_ratio=1.0 if clamped_roi is not None else None,
                dhash_hamming_distance=hamming,
                target_roi=clamped_roi,
                reason=(
                    f"frame dimensions changed from {pre_w}x{pre_h} to {post_w}x{post_h}; "
                    "classified as unexpected_screen_shift"
                ),
            )

        if pre_sha == post_sha:
            return PixelAssertionVerdict(
                ok=False,
                anomaly_state="zero_delta",
                pre_capture_sha256=pre_sha,
                post_capture_sha256=post_sha,
                full_frame_changed_ratio=0.0,
                full_frame_mean_rgb_delta=0.0,
                target_roi_changed_ratio=0.0 if clamped_roi is not None else None,
                outside_roi_changed_ratio=0.0 if clamped_roi is not None else None,
                dhash_hamming_distance=0,
                target_roi=clamped_roi,
                reason="pre and post PNG captures have identical SHA-256 digests (zero_delta)",
            )

        total_pixels = pre_w * pre_h
        threshold = self.channel_delta_threshold
        changed_pixels = 0
        total_rgb_diff = 0

        roi_x0 = roi_y0 = roi_x1 = roi_y1 = 0
        if clamped_roi is not None:
            rx, ry, rw, rh = clamped_roi
            roi_x0, roi_y0, roi_x1, roi_y1 = rx, ry, rx + rw, ry + rh
            # Validate ROI cropability via jev_vision_pyramid.crop_png_bytes on demand.
            _ = crop_png_bytes(post_bytes, clamped_roi, force_stdlib=self.force_stdlib)

        roi_total = 0
        roi_changed = 0
        outside_total = 0
        outside_changed = 0

        stride = pre_w * 3
        for y in range(pre_h):
            row_off = y * stride
            in_roi_y = clamped_roi is not None and (roi_y0 <= y < roi_y1)
            for x in range(pre_w):
                idx = row_off + x * 3
                dr = abs(pre_rgb[idx] - post_rgb[idx])
                dg = abs(pre_rgb[idx + 1] - post_rgb[idx + 1])
                db = abs(pre_rgb[idx + 2] - post_rgb[idx + 2])
                total_rgb_diff += dr + dg + db
                is_changed = dr >= threshold or dg >= threshold or db >= threshold
                if is_changed:
                    changed_pixels += 1
                if clamped_roi is not None:
                    if in_roi_y and (roi_x0 <= x < roi_x1):
                        roi_total += 1
                        if is_changed:
                            roi_changed += 1
                    else:
                        outside_total += 1
                        if is_changed:
                            outside_changed += 1

        full_changed_ratio = changed_pixels / total_pixels if total_pixels > 0 else 0.0
        mean_rgb_delta = (total_rgb_diff / (total_pixels * 3)) if total_pixels > 0 else 0.0

        roi_changed_ratio: float | None = None
        outside_changed_ratio: float | None = None
        if clamped_roi is not None:
            roi_changed_ratio = roi_changed / roi_total if roi_total > 0 else 0.0
            outside_changed_ratio = outside_changed / outside_total if outside_total > 0 else 0.0

        # 1. Zero delta check
        if full_changed_ratio < self.min_full_frame_changed_ratio:
            return PixelAssertionVerdict(
                ok=False,
                anomaly_state="zero_delta",
                pre_capture_sha256=pre_sha,
                post_capture_sha256=post_sha,
                full_frame_changed_ratio=full_changed_ratio,
                full_frame_mean_rgb_delta=mean_rgb_delta,
                target_roi_changed_ratio=roi_changed_ratio,
                outside_roi_changed_ratio=outside_changed_ratio,
                dhash_hamming_distance=hamming,
                target_roi=clamped_roi,
                reason=(
                    f"full_frame_changed_ratio={full_changed_ratio:.6f} is below "
                    f"min_full_frame_changed_ratio={self.min_full_frame_changed_ratio:.6f}"
                ),
            )

        # 2. Unexpected screen shift check
        if (
            full_changed_ratio >= self.unexpected_screen_shift_ratio
            and hamming >= self.unexpected_screen_shift_dhash
        ):
            return PixelAssertionVerdict(
                ok=False,
                anomaly_state="unexpected_screen_shift",
                pre_capture_sha256=pre_sha,
                post_capture_sha256=post_sha,
                full_frame_changed_ratio=full_changed_ratio,
                full_frame_mean_rgb_delta=mean_rgb_delta,
                target_roi_changed_ratio=roi_changed_ratio,
                outside_roi_changed_ratio=outside_changed_ratio,
                dhash_hamming_distance=hamming,
                target_roi=clamped_roi,
                reason=(
                    f"full_frame_changed_ratio={full_changed_ratio:.4f} and "
                    f"dhash_hamming_distance={hamming} indicate unexpected_screen_shift"
                ),
            )

        # 3. Target ROI check (unchanged_target_roi vs focus_shift)
        if (
            clamped_roi is not None
            and roi_changed_ratio is not None
            and roi_changed_ratio < self.min_target_roi_changed_ratio
        ):
            if (
                outside_changed_ratio is not None
                and outside_changed_ratio >= self.focus_shift_outside_ratio
            ):
                return PixelAssertionVerdict(
                    ok=False,
                    anomaly_state="focus_shift",
                    pre_capture_sha256=pre_sha,
                    post_capture_sha256=post_sha,
                    full_frame_changed_ratio=full_changed_ratio,
                    full_frame_mean_rgb_delta=mean_rgb_delta,
                    target_roi_changed_ratio=roi_changed_ratio,
                    outside_roi_changed_ratio=outside_changed_ratio,
                    dhash_hamming_distance=hamming,
                    target_roi=clamped_roi,
                    reason=(
                        f"target_roi_changed_ratio={roi_changed_ratio:.6f} below threshold "
                        f"while outside_roi_changed_ratio={outside_changed_ratio:.4f} "
                        "indicates focus_shift"
                    ),
                )
            return PixelAssertionVerdict(
                ok=False,
                anomaly_state="unchanged_target_roi",
                pre_capture_sha256=pre_sha,
                post_capture_sha256=post_sha,
                full_frame_changed_ratio=full_changed_ratio,
                full_frame_mean_rgb_delta=mean_rgb_delta,
                target_roi_changed_ratio=roi_changed_ratio,
                outside_roi_changed_ratio=outside_changed_ratio,
                dhash_hamming_distance=hamming,
                target_roi=clamped_roi,
                reason=(
                    f"target_roi_changed_ratio={roi_changed_ratio:.6f} is below "
                    f"min_target_roi_changed_ratio={self.min_target_roi_changed_ratio:.6f}"
                ),
            )

        # 4. Passed
        return PixelAssertionVerdict(
            ok=True,
            anomaly_state="passed",
            pre_capture_sha256=pre_sha,
            post_capture_sha256=post_sha,
            full_frame_changed_ratio=full_changed_ratio,
            full_frame_mean_rgb_delta=mean_rgb_delta,
            target_roi_changed_ratio=roi_changed_ratio,
            outside_roi_changed_ratio=outside_changed_ratio,
            dhash_hamming_distance=hamming,
            target_roi=clamped_roi,
            reason=(
                f"pixel delta verified (full_frame_changed_ratio={full_changed_ratio:.4f}, "
                f"dhash_hamming={hamming})"
            ),
        )
