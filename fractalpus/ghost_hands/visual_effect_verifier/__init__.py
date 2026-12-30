"""Visual effect verification package for Fractalpus Ghost Hands."""

from __future__ import annotations

from .diff_hash import FrameDelta, compute_frame_delta
from .jev_verifier import (
    ALLOWED_CAPTURE_PROVENANCES,
    DEFAULT_CAPTURE_PROVENANCE,
    VisualEffectVerifier,
    verify_visual_effect,
)
from .receipts import (
    VisualEffectReceipt,
    append_visual_effect_receipt,
    recommend_next_action,
)

__all__ = [
    "ALLOWED_CAPTURE_PROVENANCES",
    "DEFAULT_CAPTURE_PROVENANCE",
    "FrameDelta",
    "VisualEffectReceipt",
    "VisualEffectVerifier",
    "append_visual_effect_receipt",
    "compute_frame_delta",
    "recommend_next_action",
    "verify_visual_effect",
]
