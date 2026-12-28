"""Intelligence-driven speculative execution gate and isolated worktree race."""

from __future__ import annotations

from .lesson_harvester import (
    harvest_loser_lessons,
    load_recent_lessons,
    sanitize_airlock_text,
)
from .tournament_judge import (
    TournamentReceiptV1,
    check_airlock,
    judge_candidates,
    sign_receipt_hmac,
    verify_receipt_hmac,
)
from .uncertainty_gate import (
    SpeculationArmV1,
    SpeculationPlanV1,
    evaluate_speculation_k,
)
from .worktree_race import (
    CandidateOutcome,
    SpeculativeWorktreeRace,
    verify_zero_leaked_worktrees,
)

__all__ = [
    "CandidateOutcome",
    "SpeculationArmV1",
    "SpeculationPlanV1",
    "SpeculativeWorktreeRace",
    "TournamentReceiptV1",
    "check_airlock",
    "evaluate_speculation_k",
    "harvest_loser_lessons",
    "judge_candidates",
    "load_recent_lessons",
    "sanitize_airlock_text",
    "sign_receipt_hmac",
    "verify_receipt_hmac",
    "verify_zero_leaked_worktrees",
]
