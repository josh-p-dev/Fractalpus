"""Research swarm content extraction and bitemporal pyramid helpers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from fractalpus.octopus_ledger import record_organ_activation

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


@contextmanager
def _research_decision(
    producer: str, surface: str, event: str, consumer: Callable[..., Any]
) -> Iterator[dict[str, int]]:
    """Record actual persisted record or excerpt length changes, never source text."""
    delta: dict[str, int] = {}
    completed = False
    try:
        yield delta
        completed = True
    finally:
        effective = completed and delta.get("before") != delta.get("after")
        record_organ_activation(
            producer,
            phase=surface,
            invoked=True,
            effective=effective,
            provenance="live_execution",
            detail={"surface": surface, "event": event},
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": producer,
                "identified_consumer": f"{consumer.__module__}.{consumer.__qualname__}",
                "activation_mechanism": surface,
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "crashed": not completed,
                "behavioral_delta": delta if effective else {},
            },
        )
