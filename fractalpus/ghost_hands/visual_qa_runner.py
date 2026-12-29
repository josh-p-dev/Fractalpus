"""Compatibility shim delegating to canonical ``fractalpus.ghost_hands.visual_engine``."""

from __future__ import annotations

from fractalpus.ghost_hands.visual_engine import (
    CAPTURE_META_SCHEMA_VERSION,
    CaptureContainmentError,
    DEFAULT_CAPTURE_CODEC,
    DEFAULT_CAPTURE_QUALITY,
    DEFAULT_CAPTURE_TTL_HOURS,
    DEFAULT_RING_BUFFER_MAX_BYTES,
    JevVisualPyramid,
    VisionSearchBudget,
    _MAX_INDEXED_ELEMENTS,
    _MAX_LOOKUP_PROBES,
    _StaticHtmlFallbackParser,
    _run_vision_audit as _engine_run_vision_audit,
    enforce_capture_ring_buffer,
    resolve_visual_qa_capture_root,
    run_visual_qa,
    validate_private_capture_path,
    write_capture_metadata,
)

def _run_vision_audit(
    vision_mode: str,
    screenshot_path: str | None,
):
    """Delegate to canonical ``visual_engine._run_vision_audit`` using shim's ``JevVisualPyramid``."""
    return _engine_run_vision_audit(
        vision_mode,
        screenshot_path,
        pyramid_cls=JevVisualPyramid,
    )


__all__ = [
    "run_visual_qa",
    "CaptureContainmentError",
    "DEFAULT_CAPTURE_CODEC",
    "DEFAULT_CAPTURE_QUALITY",
    "DEFAULT_RING_BUFFER_MAX_BYTES",
    "DEFAULT_CAPTURE_TTL_HOURS",
    "JevVisualPyramid",
    "VisionSearchBudget",
    "_MAX_INDEXED_ELEMENTS",
    "_MAX_LOOKUP_PROBES",
    "_StaticHtmlFallbackParser",
    "_run_vision_audit",
    "CAPTURE_META_SCHEMA_VERSION",
    "resolve_visual_qa_capture_root",
    "validate_private_capture_path",
    "write_capture_metadata",
    "enforce_capture_ring_buffer",
]
