"""Frontier planning and sandboxed patch tournament modules for Fractalpus."""

from __future__ import annotations

from . import patch_tournament
from .patch_tournament import (
    SCHEMA_VERSION,
    CandidateEvaluation,
    GateOutcome,
    PatchCandidate,
    PerfMetrics,
    TournamentReceiptV1,
    TournamentSpec,
    compute_bradley_terry_scores,
    find_sys_path_mutations,
    load_tournament_spec,
    run_box_a_vs_box_z_live_demo,
    run_patch_tournament,
    verify_tournament_receipt,
)

try:
    from . import wave_planner
except ImportError:
    wave_planner = None  # type: ignore[assignment]

__all__ = [
    "patch_tournament",
    "wave_planner",
    "SCHEMA_VERSION",
    "PatchCandidate",
    "TournamentSpec",
    "GateOutcome",
    "PerfMetrics",
    "CandidateEvaluation",
    "TournamentReceiptV1",
    "find_sys_path_mutations",
    "compute_bradley_terry_scores",
    "run_patch_tournament",
    "verify_tournament_receipt",
    "load_tournament_spec",
    "run_box_a_vs_box_z_live_demo",
]
