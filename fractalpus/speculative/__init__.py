"""Intelligence-driven speculative execution gate and isolated worktree race."""

from __future__ import annotations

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
    "evaluate_speculation_k",
    "verify_zero_leaked_worktrees",
]
