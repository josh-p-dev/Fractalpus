"""Constants, SQLite schema, exceptions, and dataclasses for ``fractalpus.budget.ledger``."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from fractalpus.strangler_cells import budget_ledger_helpers as _helpers

_BUSY_ERROR_CODES = _helpers.BUSY_ERROR_CODES
_ZERO = Decimal(0)

HOSTED_JEV_MODEL_ID: str = "jev-1.16.0"
HOSTED_JEV_ENDPOINT: str = "https://api.typesafe.ai/v1/systemone"
HOSTED_JEV_PRICING_BASIS: str = "typesafe_std_2027_0.042_per_1M_in_0_out"
TYPESAFE_STD_2027_INPUT_USD_PER_1M: float = 0.042
TYPESAFE_STD_2027_OUTPUT_USD_PER_1M: float = 0.0
DEFAULT_DOGFOOD_RUN_SCOPE: str = "dogfood_run"
DEFAULT_DAILY_JEV_SCOPE: str = "daily_jev"
DEFAULT_DOGFOOD_RUN_CAP_USD: float = 0.50
DEFAULT_DAILY_JEV_CAP_USD: float = 2.00
DEFAULT_DAILY_JEV_WINDOW_SECONDS: float = 86400.0
DEFAULT_JEV_SCOPE_CAPS: dict[str, tuple[float, float | None]] = {
    DEFAULT_DOGFOOD_RUN_SCOPE: (DEFAULT_DOGFOOD_RUN_CAP_USD, None),
    DEFAULT_DAILY_JEV_SCOPE: (DEFAULT_DAILY_JEV_CAP_USD, DEFAULT_DAILY_JEV_WINDOW_SECONDS),
}

OPENROUTER_ENDPOINT: str = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_DEEPSEEK_V41_1214_MODEL: str = _helpers.OPENROUTER_DEEPSEEK_V41_1214_MODEL
OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL: str = _helpers.OPENROUTER_DEEPSEEK_V41_1214_MODEL
OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL: str = "deepseek/deepseek-v4.1-flash-1214:batch"
OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL: str = "deepseek/deepseek-v4.1-flash-1214:tee"
OPENROUTER_DEEPSEEK_V41_1214_ALIAS: str = "~deepseek/deepseek-flash-latest"
OPENROUTER_DEEPSEEK_V41_1214_CONTEXT_WINDOW: int = 1048576
OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M: float = (
    _helpers.OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M
)
OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M: float = (
    _helpers.OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M
)
OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M: float = (
    _helpers.OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M
)
OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M: float = (
    _helpers.OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M
)
DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE: str = "dogfood_embedded_llm"
DEFAULT_DAILY_EMBEDDED_LLM_SCOPE: str = "daily_embedded_llm"
DEFAULT_DOGFOOD_EMBEDDED_LLM_CAP_USD: float = 0.50
DEFAULT_DAILY_EMBEDDED_LLM_CAP_USD: float = 1.00
DEFAULT_DAILY_EMBEDDED_LLM_WINDOW_SECONDS: float = 86400.0
DEFAULT_EMBEDDED_LLM_SCOPE_CAPS: dict[str, tuple[float, float | None]] = {
    DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE: (DEFAULT_DOGFOOD_EMBEDDED_LLM_CAP_USD, None),
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE: (
        DEFAULT_DAILY_EMBEDDED_LLM_CAP_USD,
        DEFAULT_DAILY_EMBEDDED_LLM_WINDOW_SECONDS,
    ),
}
LEGACY_DEFAULT_SCOPE_CAPS: dict[str, tuple[float, float | None]] = {
    **DEFAULT_JEV_SCOPE_CAPS,
    **DEFAULT_EMBEDDED_LLM_SCOPE_CAPS,
}
UNCAPPED_HIGH_WATERMARK_USD: float = _helpers.UNCAPPED_HIGH_WATERMARK_USD
_UNCAPPED_BUDGET_TOKENS = _helpers.UNCAPPED_BUDGET_TOKENS

_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS scope_caps (
        scope_key TEXT PRIMARY KEY,
        cap_usd TEXT NOT NULL,
        window_seconds TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reservations (
        reservation_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        window_id TEXT NOT NULL,
        estimated_usd TEXT NOT NULL,
        actual_usd TEXT,
        overage_usd TEXT,
        refund_usd TEXT,
        state TEXT NOT NULL CHECK(state IN ('RESERVED','COMMITTED','ROLLED_BACK','EXPIRED')),
        lease_ttl_s REAL NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        committed_at REAL,
        rolled_back_at REAL,
        expired_at REAL,
        rollback_reason TEXT,
        owner_pid INTEGER,
        conversation_id TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_reservations_scope_window_state
        ON reservations(scope_key, window_id, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_reservations_state_expires
        ON reservations(state, expires_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS window_spend (
        scope_key TEXT NOT NULL,
        window_id TEXT NOT NULL,
        spent_usd TEXT NOT NULL,
        PRIMARY KEY (scope_key, window_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ledger_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
)


class BudgetLedgerError(Exception):
    """Base exception for budget ledger errors."""


class InsufficientBudgetError(BudgetLedgerError):
    """Raised when a reservation would exceed the available budget cap."""


class ReservationNotFoundError(BudgetLedgerError):
    """Raised when a reservation ID does not exist."""


class ReservationStateError(BudgetLedgerError):
    """Raised when an operation is invalid for the reservation's current state."""


@dataclass(frozen=True, slots=True)
class ReservationHandle:
    reservation_id: str
    agent_id: str
    scope_key: str
    estimated_usd: float
    lease_ttl_s: float
    expires_at: float
    window_id: str
    conversation_id: str | None = None


@dataclass(frozen=True, slots=True)
class CommitReceipt:
    reservation_id: str
    scope_key: str
    estimated_usd: float
    actual_usd: float
    overage_usd: float
    refund_usd: float
    spent_usd_after: float
    window_id: str


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    scope_key: str
    window_id: str
    cap_usd: float
    spent_usd: float
    active_reserved_usd: float
    available_usd: float


@dataclass(frozen=True, slots=True)
class BudgetReconciliationReceipt:
    db_path: str
    uncapped_config: bool
    purged_legacy_caps: int
    purged_scope_keys: tuple[str, ...]
    reconciled_expired_reservations: int
    reconciled_orphaned_reservations: int
    released_reserved_usd: float
    timestamp: float

    @property
    def total_reconciled_reservations(self) -> int:
        return self.reconciled_expired_reservations + self.reconciled_orphaned_reservations
