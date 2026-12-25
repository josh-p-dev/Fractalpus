"""Research swarm content extraction and bitemporal pyramid helpers."""

from __future__ import annotations

from .content_extractor import (
    DEFAULT_JEV_BATCH_CHAR_BUDGET,
    ExtractedContent,
    allocate_dynamic_excerpts,
    extract_main_content,
    truncate_at_sentence_boundary,
)

try:
    from .bitemporal_pyramid import DEFAULT_PYRAMID_PATH, refresh_pyramid
except ImportError:  # pragma: no cover - sibling module may be added concurrently
    DEFAULT_PYRAMID_PATH = None  # type: ignore[assignment]
    refresh_pyramid = None  # type: ignore[assignment]

__all__ = [
    "DEFAULT_JEV_BATCH_CHAR_BUDGET",
    "DEFAULT_PYRAMID_PATH",
    "ExtractedContent",
    "allocate_dynamic_excerpts",
    "extract_main_content",
    "refresh_pyramid",
    "truncate_at_sentence_boundary",
]
