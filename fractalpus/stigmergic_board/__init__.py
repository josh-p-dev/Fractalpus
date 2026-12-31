"""Live Stigmergic Cross-Worktree Discovery Blackboard."""

from fractalpus.stigmergic_board.board import (
    StigmergicBoard,
    resolve_shared_board_dir,
)
from fractalpus.stigmergic_board.memorag_clue_index import (
    DEFAULT_CLUE_HEADER_MAX_BYTES,
    DEFAULT_CLUE_TTL_SECONDS,
    DeadEndClue,
    MemoRAGClueHeader,
    MemoRAGClueIndex,
)
from fractalpus.stigmergic_board.native_decay_bridge import (
    evaluate_decay_batch,
    evaluate_decay_batch_python,
    resolve_pheromone_decay_s0_binary,
)
from fractalpus.stigmergic_board.pheromone import (
    DEFAULT_DECAY_LAMBDA,
    DEFAULT_REINFORCE_ALPHA,
    DEFAULT_TTL_SECONDS,
    VALID_PHEROMONE_KINDS,
    Pheromone,
    PheromoneKind,
    normalize_scope,
)
from fractalpus.stigmergic_board.privacy import (
    SECRET_PATTERNS,
    LeakageError,
    PrivacyViolationError,
    sanitize_public_text,
    validate_no_secrets,
)

__all__ = [
    "DEFAULT_CLUE_HEADER_MAX_BYTES",
    "DEFAULT_CLUE_TTL_SECONDS",
    "DEFAULT_DECAY_LAMBDA",
    "DEFAULT_REINFORCE_ALPHA",
    "DEFAULT_TTL_SECONDS",
    "SECRET_PATTERNS",
    "VALID_PHEROMONE_KINDS",
    "DeadEndClue",
    "LeakageError",
    "MemoRAGClueHeader",
    "MemoRAGClueIndex",
    "Pheromone",
    "PheromoneKind",
    "PrivacyViolationError",
    "StigmergicBoard",
    "evaluate_decay_batch",
    "evaluate_decay_batch_python",
    "normalize_scope",
    "resolve_pheromone_decay_s0_binary",
    "resolve_shared_board_dir",
    "sanitize_public_text",
    "validate_no_secrets",
]
