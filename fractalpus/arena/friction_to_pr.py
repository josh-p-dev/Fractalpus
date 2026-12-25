"""Thin backward-compatible adapter for the unified Friction-to-PR immune pipeline.

All canonical implementation now lives in ``fractalpus.immune``:
- ``fractalpus.immune.rail_gate``: fail-closed immutable-rail validation.
- ``fractalpus.immune.pipeline_core``: ingestion, normalization, converters, orchestration & CLI.
- ``fractalpus.immune.arena_runner``: isolated repro confirmation, manifest synthesis & 6-gate evaluator.
"""

from __future__ import annotations

from fractalpus.immune.arena_runner import (
    confirm_failing_repro,
    evaluate_challenger_arms,
    generate_challenger_manifest,
    split_command as _split_command,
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
    main,
    run_friction_to_pr,
)
from fractalpus.immune.rail_gate import (
    _IMMUTABLE_PROTECTED_FILENAMES,
    _IMMUTABLE_SEGMENT_SURFACES,
    check_immutable_rails_fail_closed,
    check_path_surface_segments as _check_path_surface_segments,
    extract_diff_paths_strict as _extract_diff_paths_strict,
    validate_target_path_safety as _validate_target_path_safety,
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
    "ChallengerVerdict",
    "FrictionReceipt",
    "FrictionRunConfig",
    "RailCheckResult",
    "ReproConfirmation",
    "_IMMUTABLE_PROTECTED_FILENAMES",
    "_IMMUTABLE_SEGMENT_SURFACES",
    "_check_path_surface_segments",
    "_extract_diff_paths_strict",
    "_split_command",
    "_validate_target_path_safety",
    "check_immutable_rails_fail_closed",
    "confirm_failing_repro",
    "evaluate_challenger_arms",
    "generate_challenger_manifest",
    "ingest_friction_candidate",
    "ingest_github_issue",
    "ingest_graveyard_scar",
    "load_friction_receipt",
    "main",
    "run_friction_to_pr",
]


if __name__ == "__main__":
    raise SystemExit(main())
