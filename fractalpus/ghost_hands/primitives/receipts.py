"""Typed receipts for Ghost Hands OS-agnostic semantic GUI primitives."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

__all__ = [
    "PrimitivePipelineResult",
    "PrimitiveReceipt",
]


@dataclass(frozen=True)
class PrimitiveReceipt:
    """Structured, verifiable receipt returned by every semantic GUI primitive."""

    primitive: str
    ok: bool
    elapsed_ms: float
    verified_delta: bool
    os_backend: str
    tier_b_paused: bool
    grounding_source: str
    verification_status: str
    pause_reason: str | None = None
    error: str | None = None
    delta_summary: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


@dataclass(frozen=True)
class PrimitivePipelineResult:
    """Aggregate receipt for a composed multi-step semantic primitive pipeline."""

    ok: bool
    steps: tuple[PrimitiveReceipt, ...]
    elapsed_ms: float
    paused_at_step: int | None = None
    failed_at_step: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "ok": self.ok,
            "steps": [step.to_dict() for step in self.steps],
            "elapsed_ms": self.elapsed_ms,
            "paused_at_step": self.paused_at_step,
            "failed_at_step": self.failed_at_step,
        }
