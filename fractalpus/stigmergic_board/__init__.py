"""Live Stigmergic Cross-Worktree Discovery Blackboard."""

from fractalpus.stigmergic_board.board import (
    StigmergicBoard,
    resolve_shared_board_dir,
)
from fractalpus.stigmergic_board.pheromone import (
    DEFAULT_DECAY_LAMBDA,
    DEFAULT_REINFORCE_ALPHA,
    DEFAULT_TTL_SECONDS,
    Pheromone,
    PheromoneKind,
    PrivacyViolationError,
    VALID_PHEROMONE_KINDS,
    normalize_scope,
    validate_no_secrets,
)

__all__ = [
    "DEFAULT_DECAY_LAMBDA",
    "DEFAULT_REINFORCE_ALPHA",
    "DEFAULT_TTL_SECONDS",
    "Pheromone",
    "PheromoneKind",
    "PrivacyViolationError",
    "StigmergicBoard",
    "VALID_PHEROMONE_KINDS",
    "normalize_scope",
    "resolve_shared_board_dir",
    "validate_no_secrets",
]
