"""Friction-to-PR immune loop package for Fractalpus."""

from __future__ import annotations

from fractalpus.immune.arena_runner import (
    confirm_failing_repro,
    evaluate_challenger_arms,
    generate_challenger_manifest,
)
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
from fractalpus.immune.pipeline_core import (
    EXIT_ERROR,
    EXIT_IMMUTABLE_RAIL,
    EXIT_OK,
    EXIT_REJECT_ALL,
    EXIT_REPRO_NOT_CONFIRMED,
    SCHEMA_VERSION,
    WINNER_TIE_BAND,
    ChallengerArmScore,
    ChallengerVerdict,
    FrictionReceipt,
    FrictionRunConfig,
    RailCheckResult,
    ReproConfirmation,
    ingest_friction_candidate,
    ingest_github_issue,
    ingest_graveyard_scar,
    load_friction_receipt,
    main as friction_to_pr_main,
    receipt_to_verified_friction,
    run_friction_to_pr,
    verified_friction_to_receipt,
)
from fractalpus.immune.rail_gate import (
    check_immutable_rails_fail_closed,
    validate_targets_immutable_rails,
)

__all__ = [
    "EXIT_ERROR",
    "EXIT_IMMUTABLE_RAIL",
    "EXIT_OK",
    "EXIT_REJECT_ALL",
    "EXIT_REPRO_NOT_CONFIRMED",
    "SCHEMA_VERSION",
    "WINNER_TIE_BAND",
    "ChallengerArmScore",
    "ChallengerBrief",
    "ChallengerTournamentPacket",
    "ChallengerVerdict",
    "FrictionReceipt",
    "FrictionRunConfig",
    "HarvestResult",
    "RailCheckResult",
    "ReproConfirmation",
    "VerifiedFriction",
    "check_immutable_rails_fail_closed",
    "confirm_failing_repro",
    "evaluate_challenger_arms",
    "friction_to_pr_main",
    "generate_challenger_manifest",
    "harvest_verified_friction",
    "ingest_friction_candidate",
    "ingest_github_issue",
    "ingest_graveyard_scar",
    "load_friction_receipt",
    "main",
    "receipt_to_verified_friction",
    "run_continuous_immune_shield_gate",
    "run_friction_to_pr",
    "run_immune_cycle",
    "synthesize_challenger_packet",
    "validate_challenger_rails",
    "validate_targets_immutable_rails",
    "verified_friction_to_receipt",
]


def __getattr__(name: str):
    """Lazily expose ``immune_loop`` entrypoints to avoid ``runpy`` RuntimeWarning."""
    if name in {"main", "run_continuous_immune_shield_gate", "run_immune_cycle"}:
        from fractalpus.immune import immune_loop

        return getattr(immune_loop, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
