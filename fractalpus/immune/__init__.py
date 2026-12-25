"""Friction-to-PR immune loop package for Fractalpus."""

from __future__ import annotations

from fractalpus.immune.challenger_synthesizer import (
    ChallengerBrief,
    ChallengerTournamentPacket,
    synthesize_challenger_packet,
    validate_challenger_rails,
)
from fractalpus.immune.friction_harvester import (
    HarvestResult,
    VerifiedFriction,
    harvest_verified_friction,
)

__all__ = [
    "ChallengerBrief",
    "ChallengerTournamentPacket",
    "HarvestResult",
    "VerifiedFriction",
    "harvest_verified_friction",
    "main",
    "run_immune_cycle",
    "synthesize_challenger_packet",
    "validate_challenger_rails",
]


def __getattr__(name: str):
    """Lazily expose ``immune_loop`` entrypoints to avoid ``runpy`` RuntimeWarning."""
    if name in {"main", "run_immune_cycle"}:
        from fractalpus.immune import immune_loop

        return getattr(immune_loop, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
