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
    VALID_PHEROMONE_KINDS,
    normalize_scope,
)
from fractalpus.stigmergic_board.privacy import (
    LeakageError,
    PrivacyViolationError,
    SECRET_PATTERNS,
    sanitize_public_text,
    validate_no_secrets,
)

__all__ = [
    "DEFAULT_DECAY_LAMBDA",
    "DEFAULT_REINFORCE_ALPHA",
    "DEFAULT_TTL_SECONDS",
    "LeakageError",
    "Pheromone",
    "PheromoneKind",
    "PrivacyViolationError",
    "SECRET_PATTERNS",
    "StigmergicBoard",
    "VALID_PHEROMONE_KINDS",
    "normalize_scope",
    "resolve_shared_board_dir",
    "sanitize_public_text",
    "validate_no_secrets",
]
