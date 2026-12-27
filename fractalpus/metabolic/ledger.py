"""Metabolic Ledger: EV tracking, lifecycle FSM, Asymmetric Convexity yield, and Autopoiesis ratio.

Pure Python 3.10+ stdlib SQLite (WAL mode) + transactional JSONL outbox mirror.
Bridges cleanly to ``fractalpus.budget.ledger.BudgetLedger`` with zero hardcoded
spend ceilings, scrubs all strings via ``redact_egress_text`` before persistence,
and emits paired capability-ledger telemetry with canonical provenance.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import threading
import time
from typing import Any, Iterator, TypeVar
import uuid

from fractalpus.budget.ledger import (
    BudgetLedger,
    estimate_hosted_jev_cost_usd,
    estimate_openrouter_cost_usd,
)
from fractalpus.intel.openrouter_client import redact_egress_text
from fractalpus.octopus_ledger.emitter import (
    PROVENANCE_DRY_RUN,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    normalize_provenance,
    record_organ_activation,
)

_T = TypeVar("_T")

_BUSY_ERROR_CODES = frozenset({5, 6, 261, 262, 517, 773})
_ORGAN_ID = "metabolic_ledger"
_CONSOLIDATION_ORGAN_ID = "metabolic_ledger_consolidation"
_EV_TOLERANCE = 1e-5
_LOCK_STALE_SECONDS = 30.0

DEFAULT_DB_FILENAME = "metabolic_ledger.sqlite"
DEFAULT_JSONL_FILENAME = "metabolic_ledger.jsonl"

VALID_CHANNELS: frozenset[str] = frozenset(
    {"oss_bounty", "security_contest", "micro_saas"}
)


class LifecycleState(str, Enum):
    """Lifecycle states for a metabolic revenue opportunity."""

    DISCOVERED = "DISCOVERED"
    VOI_ADMITTED = "VOI_ADMITTED"
    SANDBOX_SOLVING = "SANDBOX_SOLVING"
    TRIPLE_LOCK_VERIFIED = "TRIPLE_LOCK_VERIFIED"
    QUEUED_FOR_FOUNDER = "QUEUED_FOR_FOUNDER"
    SUBMITTED = "SUBMITTED"
    PAID_OUT = "PAID_OUT"
    DISCARDED_NO_POC = "DISCARDED_NO_POC"


LIFECYCLE_STATES: tuple[str, ...] = tuple(s.value for s in LifecycleState)

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    LifecycleState.DISCOVERED.value: frozenset(
        {LifecycleState.VOI_ADMITTED.value, LifecycleState.DISCARDED_NO_POC.value}
    ),
    LifecycleState.VOI_ADMITTED.value: frozenset(
        {LifecycleState.SANDBOX_SOLVING.value, LifecycleState.DISCARDED_NO_POC.value}
    ),
    LifecycleState.SANDBOX_SOLVING.value: frozenset(
        {
            LifecycleState.TRIPLE_LOCK_VERIFIED.value,
            LifecycleState.DISCARDED_NO_POC.value,
        }
    ),
    LifecycleState.TRIPLE_LOCK_VERIFIED.value: frozenset(
        {
            LifecycleState.QUEUED_FOR_FOUNDER.value,
            LifecycleState.DISCARDED_NO_POC.value,
        }
    ),
    LifecycleState.QUEUED_FOR_FOUNDER.value: frozenset(
        {LifecycleState.SUBMITTED.value, LifecycleState.DISCARDED_NO_POC.value}
    ),
    LifecycleState.SUBMITTED.value: frozenset(
        {LifecycleState.PAID_OUT.value, LifecycleState.DISCARDED_NO_POC.value}
    ),
    LifecycleState.PAID_OUT.value: frozenset(),
    LifecycleState.DISCARDED_NO_POC.value: frozenset(),
}

_SCHEMA_SQL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS opportunities (
        opportunity_id TEXT PRIMARY KEY,
        channel TEXT NOT NULL,
        state TEXT NOT NULL,
        payout_usd REAL NOT NULL,
        p_win_jev REAL NOT NULL,
        competition_penalty REAL NOT NULL,
        est_compute_usd REAL NOT NULL,
        net_ev_usd REAL NOT NULL,
        realized_payout_usd REAL NOT NULL DEFAULT 0.0,
        title TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        tools_forged_count INTEGER NOT NULL DEFAULT 0,
        portals_composed_json TEXT NOT NULL DEFAULT '[]',
        epistemic_yield_score REAL NOT NULL DEFAULT 0.0,
        provenance TEXT NOT NULL DEFAULT 'live_execution',
        idempotency_key TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        paid_out_at REAL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_opportunities_state
        ON opportunities(state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_opportunities_channel
        ON opportunities(channel)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_opportunities_net_ev
        ON opportunities(net_ev_usd DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS transitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL DEFAULT '',
        opportunity_id TEXT NOT NULL,
        from_state TEXT,
        to_state TEXT NOT NULL,
        actor TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        evidence_json TEXT NOT NULL DEFAULT '{}',
        actual_payout_usd REAL,
        tools_forged_delta INTEGER NOT NULL DEFAULT 0,
        portals_composed_delta_json TEXT NOT NULL DEFAULT '[]',
        epistemic_yield_delta REAL NOT NULL DEFAULT 0.0,
        provenance TEXT NOT NULL DEFAULT 'live_execution',
        idempotency_key TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_transitions_opportunity_id
        ON transitions(opportunity_id, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS compute_spend (
        event_id TEXT PRIMARY KEY,
        opportunity_id TEXT,
        amount_usd REAL NOT NULL,
        scope_key TEXT NOT NULL,
        model TEXT NOT NULL DEFAULT '',
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        budget_reservation_id TEXT NOT NULL DEFAULT '',
        provenance TEXT NOT NULL DEFAULT 'live_execution',
        idempotency_key TEXT NOT NULL DEFAULT '',
        timestamp REAL NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_compute_spend_timestamp
        ON compute_spend(timestamp)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_compute_spend_opportunity_id
        ON compute_spend(opportunity_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS epistemic_yield_events (
        event_id TEXT PRIMARY KEY,
        opportunity_id TEXT NOT NULL,
        tools_forged_delta INTEGER NOT NULL DEFAULT 0,
        portals_composed_delta_json TEXT NOT NULL DEFAULT '[]',
        epistemic_yield_delta REAL NOT NULL DEFAULT 0.0,
        actor TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        provenance TEXT NOT NULL DEFAULT 'live_execution',
        idempotency_key TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_epistemic_yield_opportunity_id
        ON epistemic_yield_events(opportunity_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS jsonl_outbox (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT UNIQUE,
        payload_json TEXT NOT NULL,
        flushed INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_jsonl_outbox_flushed_seq
        ON jsonl_outbox(flushed, seq)
    """,
)

_MIGRATION_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("opportunities", "provenance", "TEXT NOT NULL DEFAULT 'live_execution'"),
    ("opportunities", "idempotency_key", "TEXT NOT NULL DEFAULT ''"),
    ("transitions", "event_id", "TEXT NOT NULL DEFAULT ''"),
    ("transitions", "provenance", "TEXT NOT NULL DEFAULT 'live_execution'"),
    ("transitions", "idempotency_key", "TEXT NOT NULL DEFAULT ''"),
    ("compute_spend", "provenance", "TEXT NOT NULL DEFAULT 'live_execution'"),
    ("compute_spend", "idempotency_key", "TEXT NOT NULL DEFAULT ''"),
    ("epistemic_yield_events", "provenance", "TEXT NOT NULL DEFAULT 'live_execution'"),
    ("epistemic_yield_events", "idempotency_key", "TEXT NOT NULL DEFAULT ''"),
)

_POST_MIGRATION_INDEXES: tuple[str, ...] = (
    """
    CREATE INDEX IF NOT EXISTS idx_opportunities_provenance
        ON opportunities(provenance)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_opportunities_idempotency_key
        ON opportunities(idempotency_key) WHERE idempotency_key != ''
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_transitions_idempotency_key
        ON transitions(idempotency_key) WHERE idempotency_key != ''
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_compute_spend_idempotency_key
        ON compute_spend(idempotency_key) WHERE idempotency_key != ''
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_compute_spend_budget_res_id
        ON compute_spend(budget_reservation_id) WHERE budget_reservation_id != ''
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_compute_spend_provenance_ts
        ON compute_spend(provenance, timestamp)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_epistemic_yield_idempotency_key
        ON epistemic_yield_events(idempotency_key) WHERE idempotency_key != ''
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_epistemic_yield_provenance_ts
        ON epistemic_yield_events(provenance, created_at)
    """,
)


class MetabolicLedgerError(Exception):
    """Base exception for metabolic ledger errors."""


class InvalidTransitionError(MetabolicLedgerError):
    """Raised when an opportunity lifecycle transition is invalid."""


class OpportunityNotFoundError(MetabolicLedgerError):
    """Raised when an opportunity ID does not exist in the ledger."""


def _is_busy_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        return True
    code = getattr(exc, "sqlite_errorcode", None)
    return code in _BUSY_ERROR_CODES


def _backoff_sleep(attempt: int) -> None:
    base = min(0.25, 0.002 * (1.35 ** min(attempt, 20)))
    time.sleep(random.uniform(0.5 * base, 1.5 * base))


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _validate_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _scrub_opportunity_id(value: Any) -> str:
    raw = _validate_non_empty_str("opportunity_id", value)
    cleaned = redact_egress_text(raw).strip()
    if not cleaned:
        raise ValueError("opportunity_id must be a non-empty string after scrubbing")
    return cleaned


def _validate_optional_idempotency_key(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("idempotency_key must be a string")
    return redact_egress_text(value.strip())


def _validate_finite_float(
    name: str,
    value: Any,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite number")
    if min_value is not None and fval < min_value:
        raise ValueError(f"{name} must be >= {min_value}")
    if max_value is not None and fval > max_value:
        raise ValueError(f"{name} must be <= {max_value}")
    return fval


def _validate_non_negative_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _normalize_portals(value: Iterable[Any] | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        raise ValueError(
            "portals_composed_ids must be an iterable of strings, not a bare str or bytes"
        )
    if not isinstance(value, Iterable):
        raise TypeError("portals_composed_ids must be an iterable of strings")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("portals_composed_ids entries must be strings")
        cleaned = redact_egress_text(item.strip())
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return tuple(result)


def _merge_portals(existing: Iterable[str], incoming: Iterable[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for item in (*existing, *incoming):
        cleaned = redact_egress_text(str(item).strip())
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            merged.append(cleaned)
    return merged


def _coerce_state(state: str | LifecycleState) -> str:
    if isinstance(state, LifecycleState):
        return state.value
    if isinstance(state, str):
        val = state.strip().upper()
        if val in ALLOWED_TRANSITIONS:
            return val
    raise InvalidTransitionError(
        f"Invalid lifecycle state {state!r}; expected one of {LIFECYCLE_STATES}"
    )


def compute_net_ev_usd(
    payout_usd: float,
    p_win_jev: float,
    competition_penalty: float,
    est_compute_usd: float,
) -> float:
    """Compute risk-adjusted net expected value in USD."""
    payout = _validate_finite_float("payout_usd", payout_usd, min_value=0.0)
    p_win = _validate_finite_float("p_win_jev", p_win_jev, min_value=0.0, max_value=1.0)
    penalty = _validate_finite_float(
        "competition_penalty", competition_penalty, min_value=0.0, max_value=1.0
    )
    est_compute = _validate_finite_float(
        "est_compute_usd", est_compute_usd, min_value=0.0
    )
    return round(payout * p_win * (1.0 - penalty) - est_compute, 6)


def scrub_opportunity_payload(payload: Any) -> Any:
    """Recursively apply ``redact_egress_text`` to all strings in nested payloads."""
    if isinstance(payload, str):
        return redact_egress_text(payload)
    if isinstance(payload, Mapping):
        return {
            (redact_egress_text(k) if isinstance(k, str) else k): scrub_opportunity_payload(
                v
            )
            for k, v in payload.items()
        }
    if isinstance(payload, list):
        return [scrub_opportunity_payload(item) for item in payload]
    if isinstance(payload, tuple):
        return tuple(scrub_opportunity_payload(item) for item in payload)
    return payload


@dataclass(frozen=True, slots=True)
class OpportunityEV:
    """Immutable EV specification for a metabolic opportunity."""

    opportunity_id: str
    channel: str
    payout_usd: float
    p_win_jev: float
    competition_penalty: float
    est_compute_usd: float
    net_ev_usd: float | None = None
    title: str = ""
    source_url: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    tools_forged_count: int = 0
    portals_composed_ids: tuple[str, ...] = ()
    epistemic_yield_score: float = 0.0

    def __post_init__(self) -> None:
        opp_id = _scrub_opportunity_id(self.opportunity_id)
        if not isinstance(self.channel, str) or self.channel not in VALID_CHANNELS:
            raise ValueError(
                f"channel must be one of {sorted(VALID_CHANNELS)}, got {self.channel!r}"
            )
        payout = _validate_finite_float("payout_usd", self.payout_usd, min_value=0.0)
        p_win = _validate_finite_float(
            "p_win_jev", self.p_win_jev, min_value=0.0, max_value=1.0
        )
        penalty = _validate_finite_float(
            "competition_penalty",
            self.competition_penalty,
            min_value=0.0,
            max_value=1.0,
        )
        est_compute = _validate_finite_float(
            "est_compute_usd", self.est_compute_usd, min_value=0.0
        )
        computed_ev = compute_net_ev_usd(payout, p_win, penalty, est_compute)
        if self.net_ev_usd is not None:
            supplied_ev = _validate_finite_float("net_ev_usd", self.net_ev_usd)
            if abs(supplied_ev - computed_ev) > _EV_TOLERANCE:
                raise ValueError(
                    f"net_ev_usd ({supplied_ev}) does not match computed EV ({computed_ev})"
                )
        net_ev = computed_ev

        tools_forged = _validate_non_negative_int(
            "tools_forged_count", self.tools_forged_count
        )
        portals = _normalize_portals(self.portals_composed_ids)
        epistemic_score = _validate_finite_float(
            "epistemic_yield_score", self.epistemic_yield_score, min_value=0.0
        )
        clean_title = "" if self.title is None else str(self.title)
        clean_url = "" if self.source_url is None else str(self.source_url)
        clean_meta = dict(self.metadata) if isinstance(self.metadata, Mapping) else {}

        object.__setattr__(self, "opportunity_id", opp_id)
        object.__setattr__(self, "payout_usd", payout)
        object.__setattr__(self, "p_win_jev", p_win)
        object.__setattr__(self, "competition_penalty", penalty)
        object.__setattr__(self, "est_compute_usd", est_compute)
        object.__setattr__(self, "net_ev_usd", net_ev)
        object.__setattr__(self, "title", clean_title)
        object.__setattr__(self, "source_url", clean_url)
        object.__setattr__(self, "metadata", clean_meta)
        object.__setattr__(self, "tools_forged_count", tools_forged)
        object.__setattr__(self, "portals_composed_ids", portals)
        object.__setattr__(self, "epistemic_yield_score", epistemic_score)

    def is_positive_ev(self) -> bool:
        """Return True when net expected value is strictly positive."""
        return float(self.net_ev_usd or 0.0) > 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "opportunity_id": self.opportunity_id,
            "channel": self.channel,
            "payout_usd": self.payout_usd,
            "p_win_jev": self.p_win_jev,
            "competition_penalty": self.competition_penalty,
            "est_compute_usd": self.est_compute_usd,
            "net_ev_usd": self.net_ev_usd,
            "title": self.title,
            "source_url": self.source_url,
            "metadata": dict(self.metadata),
            "tools_forged_count": self.tools_forged_count,
            "portals_composed_ids": list(self.portals_composed_ids),
            "epistemic_yield_score": self.epistemic_yield_score,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OpportunityEV:
        """Construct an OpportunityEV from a mapping with strict type validation."""
        raw_portals = data.get("portals_composed_ids", ())
        if raw_portals is None:
            parsed_portals: tuple[str, ...] = ()
        elif isinstance(raw_portals, (str, bytes)):
            raise ValueError(
                "portals_composed_ids must be a sequence of strings, not str or bytes"
            )
        elif not isinstance(raw_portals, Iterable):
            raise TypeError("portals_composed_ids must be an iterable of strings")
        else:
            parsed_portals = tuple(raw_portals)

        raw_tools = data.get("tools_forged_count", 0)
        raw_epistemic = data.get("epistemic_yield_score", 0.0)
        return cls(
            opportunity_id=data["opportunity_id"],
            channel=data["channel"],
            payout_usd=data["payout_usd"],
            p_win_jev=data["p_win_jev"],
            competition_penalty=data["competition_penalty"],
            est_compute_usd=data["est_compute_usd"],
            net_ev_usd=data.get("net_ev_usd"),
            title=data.get("title", ""),
            source_url=data.get("source_url", ""),
            metadata=dict(data.get("metadata") or {}),
            tools_forged_count=raw_tools,
            portals_composed_ids=parsed_portals,
            epistemic_yield_score=raw_epistemic,
        )


def rank_opportunities_by_ev(
    opportunities: Iterable[OpportunityEV],
    *,
    min_net_ev_usd: float | None = None,
) -> list[OpportunityEV]:
    """Rank opportunities by computed net_ev_usd desc, p_win_jev desc, opportunity_id asc."""
    threshold: float | None = None
    if min_net_ev_usd is not None:
        threshold = _validate_finite_float("min_net_ev_usd", min_net_ev_usd)
    scored: list[tuple[float, OpportunityEV]] = []
    for opp in opportunities:
        ev = compute_net_ev_usd(
            opp.payout_usd,
            opp.p_win_jev,
            opp.competition_penalty,
            opp.est_compute_usd,
        )
        if threshold is not None and ev < threshold:
            continue
        scored.append((ev, opp))
    scored.sort(
        key=lambda item: (
            -item[0],
            -float(item[1].p_win_jev),
            item[1].opportunity_id,
        )
    )
    return [opp for _, opp in scored]


class MetabolicLedger:
    """Thread-safe WAL SQLite + transactional JSONL outbox ledger for metabolic economics."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        jsonl_path: Path | str | None = None,
        ops_dir: Path | str | None = None,
        budget_ledger: BudgetLedger | None = None,
        busy_timeout_ms: int = 30000,
        provenance: str = PROVENANCE_LIVE,
    ) -> None:
        self.provenance = normalize_provenance(provenance, strict=True)
        resolved_ops = Path(ops_dir) if ops_dir is not None else None
        if db_path is None:
            base_dir = resolved_ops if resolved_ops is not None else Path(".ops")
            self.db_path = base_dir / DEFAULT_DB_FILENAME
        else:
            self.db_path = Path(db_path)
        self.ops_dir = resolved_ops if resolved_ops is not None else self.db_path.parent
        self.jsonl_path = (
            Path(jsonl_path)
            if jsonl_path is not None
            else self.db_path.parent / DEFAULT_JSONL_FILENAME
        )
        self.budget_ledger = budget_ledger
        self._busy_timeout_ms = int(busy_timeout_ms)
        self._lock = threading.RLock()
        self._closed = False

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = self._connect_and_init()

    def _run_with_retry(self, fn: Callable[[], _T], *, max_attempts: int = 24) -> _T:
        for attempt in range(max_attempts):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                if _is_busy_error(exc) and attempt + 1 < max_attempts:
                    _backoff_sleep(attempt)
                    continue
                raise
        raise MetabolicLedgerError("Exceeded SQLite busy retry attempts")

    def _connect_and_init(self) -> sqlite3.Connection:
        def _open_and_setup() -> sqlite3.Connection:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=max(1.0, self._busy_timeout_ms / 1000.0),
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            try:
                conn.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.execute("PRAGMA foreign_keys = ON")
                for stmt in _SCHEMA_SQL:
                    conn.execute(stmt)
                for table, col, col_def in _MIGRATION_COLUMNS:
                    existing_cols = {
                        str(r[1])
                        for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
                    }
                    if col not in existing_cols:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")
                for idx_stmt in _POST_MIGRATION_INDEXES:
                    conn.execute(idx_stmt)
                return conn
            except Exception:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                raise

        return self._run_with_retry(_open_and_setup)

    def _ensure_open(self) -> None:
        if self._closed:
            raise MetabolicLedgerError("MetabolicLedger is closed")

    def _enqueue_outbox_in_txn(
        self,
        *,
        event_id: str,
        event: Mapping[str, Any],
        created_at: float,
    ) -> None:
        scrubbed = scrub_opportunity_payload(dict(event))
        payload_json = json.dumps(scrubbed, sort_keys=True, separators=(",", ":"))
        self._conn.execute(
            """
            INSERT OR IGNORE INTO jsonl_outbox (event_id, payload_json, flushed, created_at)
            VALUES (?, ?, 0, ?)
            """,
            (event_id, payload_json, created_at),
        )

    @contextmanager
    def _jsonl_file_lock(self, *, timeout_s: float = 15.0) -> Iterator[None]:
        lock_path = self.jsonl_path.with_name(f".{self.jsonl_path.name}.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout_s
        fd: int | None = None
        attempt = 0
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                break
            except (FileExistsError, PermissionError):
                try:
                    stat = lock_path.stat()
                    if time.time() - stat.st_mtime > _LOCK_STALE_SECONDS:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out acquiring JSONL outbox lock: {lock_path}"
                    ) from None
                _backoff_sleep(attempt)
                attempt += 1
        try:
            yield
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    def flush_jsonl_outbox(self) -> int:
        """Drain unflushed JSONL outbox rows in sequence order under a cross-process lock."""
        self._ensure_open()
        with self._lock:
            with self._jsonl_file_lock():
                rows = self._run_with_retry(
                    lambda: self._conn.execute(
                        """
                        SELECT seq, payload_json
                        FROM jsonl_outbox
                        WHERE flushed = 0
                        ORDER BY seq ASC
                        """
                    ).fetchall()
                )
                if not rows:
                    return 0

                self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
                with self.jsonl_path.open("a", encoding="utf-8") as fh:
                    for row in rows:
                        fh.write(str(row["payload_json"]) + "\n")
                    fh.flush()

                max_seq = int(rows[-1]["seq"])

                def _mark_flushed() -> None:
                    self._conn.execute("BEGIN IMMEDIATE")
                    try:
                        self._conn.execute(
                            "UPDATE jsonl_outbox SET flushed = 1 WHERE flushed = 0 AND seq <= ?",
                            (max_seq,),
                        )
                        self._conn.execute("COMMIT")
                    except Exception:
                        try:
                            self._conn.execute("ROLLBACK")
                        except sqlite3.OperationalError:
                            pass
                        raise

                self._run_with_retry(_mark_flushed)
                return len(rows)

    def _emit_telemetry(
        self,
        *,
        organ_id: str = _ORGAN_ID,
        phase: str,
        consumer_id: str,
        activation_mechanism: str,
        receipt_id: str,
        detail: Mapping[str, Any] | None = None,
        effective: bool = True,
    ) -> None:
        clean_detail = scrub_opportunity_payload(dict(detail or {}))
        clean_receipt = redact_egress_text(str(receipt_id))
        contract = {
            "producer_id": organ_id,
            "identified_consumer": consumer_id,
            "activation_mechanism": activation_mechanism,
            "default_on": True,
            "provenance": self.provenance,
        }
        effect = {
            "producer_id": organ_id,
            "identified_consumer": consumer_id,
            "provenance": self.provenance,
            "behavioral_delta": {
                "changed": bool(effective),
                "receipt_id": clean_receipt,
                "provenance": self.provenance,
            },
        }
        record_organ_activation(
            organ_id,
            phase=phase,
            invoked=True,
            effective=bool(effective),
            detail=clean_detail,
            ops_dir=self.ops_dir,
            provenance=self.provenance,
            decision_contract=contract,
            decision_effect=effect,
        )

    @staticmethod
    def _row_to_opportunity_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            metadata = json.loads(row["metadata_json"])
        except (TypeError, json.JSONDecodeError):
            metadata = {}
        try:
            portals = json.loads(row["portals_composed_json"])
        except (TypeError, json.JSONDecodeError):
            portals = []
        return {
            "opportunity_id": row["opportunity_id"],
            "channel": row["channel"],
            "state": row["state"],
            "payout_usd": float(row["payout_usd"]),
            "p_win_jev": float(row["p_win_jev"]),
            "competition_penalty": float(row["competition_penalty"]),
            "est_compute_usd": float(row["est_compute_usd"]),
            "net_ev_usd": float(row["net_ev_usd"]),
            "realized_payout_usd": float(row["realized_payout_usd"]),
            "title": row["title"],
            "source_url": row["source_url"],
            "metadata": metadata if isinstance(metadata, dict) else {},
            "tools_forged_count": int(row["tools_forged_count"]),
            "portals_composed_ids": portals if isinstance(portals, list) else [],
            "epistemic_yield_score": float(row["epistemic_yield_score"]),
            "provenance": str(row["provenance"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "paid_out_at": (
                float(row["paid_out_at"]) if row["paid_out_at"] is not None else None
            ),
        }

    @staticmethod
    def _row_to_spend_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "event_id": str(row["event_id"]),
            "opportunity_id": row["opportunity_id"],
            "amount_usd": float(row["amount_usd"]),
            "scope_key": str(row["scope_key"]),
            "model": str(row["model"]),
            "input_tokens": int(row["input_tokens"]),
            "output_tokens": int(row["output_tokens"]),
            "budget_reservation_id": str(row["budget_reservation_id"]),
            "provenance": str(row["provenance"]),
            "idempotency_key": str(row["idempotency_key"]),
            "timestamp": float(row["timestamp"]),
            "created_at": float(row["created_at"]),
        }

    def register_opportunity(
        self,
        opp: OpportunityEV,
        *,
        actor: str = "metabolic_ledger",
        reason: str = "discovered",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """Register a newly discovered opportunity in DISCOVERED state."""
        self._ensure_open()
        if not isinstance(opp, OpportunityEV):
            raise TypeError("opp must be an OpportunityEV instance")
        now_ts = time.time()
        clean_id = _scrub_opportunity_id(opp.opportunity_id)
        clean_title = redact_egress_text(opp.title)
        clean_url = redact_egress_text(opp.source_url)
        clean_meta = scrub_opportunity_payload(opp.metadata)
        clean_portals = [redact_egress_text(p) for p in opp.portals_composed_ids]
        clean_actor = redact_egress_text(_validate_non_empty_str("actor", actor))
        clean_reason = redact_egress_text(str(reason))
        clean_idem = _validate_optional_idempotency_key(idempotency_key)
        net_ev = compute_net_ev_usd(
            opp.payout_usd,
            opp.p_win_jev,
            opp.competition_penalty,
            opp.est_compute_usd,
        )
        event_id = uuid.uuid4().hex

        def _tx() -> tuple[dict[str, Any], bool]:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    if clean_idem:
                        idem_row = self._conn.execute(
                            "SELECT * FROM opportunities WHERE idempotency_key = ?",
                            (clean_idem,),
                        ).fetchone()
                        if idem_row is not None:
                            self._conn.execute("COMMIT")
                            return self._row_to_opportunity_dict(idem_row), True

                    existing = self._conn.execute(
                        "SELECT opportunity_id FROM opportunities WHERE opportunity_id = ?",
                        (clean_id,),
                    ).fetchone()
                    if existing is not None:
                        raise MetabolicLedgerError(
                            f"Opportunity {clean_id!r} already exists"
                        )
                    self._conn.execute(
                        """
                        INSERT INTO opportunities (
                            opportunity_id, channel, state, payout_usd, p_win_jev,
                            competition_penalty, est_compute_usd, net_ev_usd,
                            realized_payout_usd, title, source_url, metadata_json,
                            tools_forged_count, portals_composed_json,
                            epistemic_yield_score, provenance, idempotency_key,
                            created_at, updated_at, paid_out_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                        """,
                        (
                            clean_id,
                            opp.channel,
                            LifecycleState.DISCOVERED.value,
                            opp.payout_usd,
                            opp.p_win_jev,
                            opp.competition_penalty,
                            opp.est_compute_usd,
                            net_ev,
                            clean_title,
                            clean_url,
                            json.dumps(clean_meta, sort_keys=True),
                            opp.tools_forged_count,
                            json.dumps(clean_portals),
                            opp.epistemic_yield_score,
                            self.provenance,
                            clean_idem,
                            now_ts,
                            now_ts,
                        ),
                    )
                    self._conn.execute(
                        """
                        INSERT INTO transitions (
                            event_id, opportunity_id, from_state, to_state, actor, reason,
                            evidence_json, actual_payout_usd, tools_forged_delta,
                            portals_composed_delta_json, epistemic_yield_delta,
                            provenance, idempotency_key, created_at
                        ) VALUES (?, ?, NULL, ?, ?, ?, '{}', NULL, ?, ?, ?, ?, '', ?)
                        """,
                        (
                            event_id,
                            clean_id,
                            LifecycleState.DISCOVERED.value,
                            clean_actor,
                            clean_reason,
                            opp.tools_forged_count,
                            json.dumps(clean_portals),
                            opp.epistemic_yield_score,
                            self.provenance,
                            now_ts,
                        ),
                    )
                    if (
                        opp.tools_forged_count > 0
                        or clean_portals
                        or opp.epistemic_yield_score > 0.0
                    ):
                        self._conn.execute(
                            """
                            INSERT INTO epistemic_yield_events (
                                event_id, opportunity_id, tools_forged_delta,
                                portals_composed_delta_json, epistemic_yield_delta,
                                actor, reason, provenance, idempotency_key, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?)
                            """,
                            (
                                f"reg_yield:{event_id}",
                                clean_id,
                                opp.tools_forged_count,
                                json.dumps(clean_portals),
                                opp.epistemic_yield_score,
                                clean_actor,
                                clean_reason,
                                self.provenance,
                                now_ts,
                            ),
                        )
                    row = self._conn.execute(
                        "SELECT * FROM opportunities WHERE opportunity_id = ?",
                        (clean_id,),
                    ).fetchone()
                    record = self._row_to_opportunity_dict(row)
                    self._enqueue_outbox_in_txn(
                        event_id=event_id,
                        event={
                            "event_type": "opportunity_registered",
                            "event_id": event_id,
                            "ts_utc": _utc_iso(now_ts),
                            "provenance": self.provenance,
                            "actor": clean_actor,
                            "reason": clean_reason,
                            "opportunity": record,
                        },
                        created_at=now_ts,
                    )
                    self._conn.execute("COMMIT")
                    return record, False
                except Exception:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.OperationalError:
                        pass
                    raise

        record, replayed = self._run_with_retry(_tx)
        self.flush_jsonl_outbox()
        if not replayed:
            self._emit_telemetry(
                phase="register_opportunity",
                consumer_id="metabolic_voi_gate",
                activation_mechanism="metabolic_ledger_register",
                receipt_id=f"reg:{clean_id}:{event_id}",
                detail={
                    "event_id": event_id,
                    "opportunity_id": clean_id,
                    "channel": opp.channel,
                    "net_ev_usd": net_ev,
                    "tools_forged_count": opp.tools_forged_count,
                    "epistemic_yield_score": opp.epistemic_yield_score,
                },
            )
        return record

    def transition(
        self,
        opportunity_id: str,
        to_state: str | LifecycleState,
        *,
        expected_from_state: str | LifecycleState | None = None,
        reason: str = "",
        actor: str = "metabolic_ledger",
        evidence: Mapping[str, Any] | None = None,
        actual_payout_usd: float | None = None,
        tools_forged_delta: int = 0,
        portals_composed_ids: Iterable[str] = (),
        epistemic_yield_delta: float = 0.0,
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """Transition an opportunity to a new lifecycle state and accumulate yield deltas."""
        self._ensure_open()
        opp_id = _scrub_opportunity_id(opportunity_id)
        target_state = _coerce_state(to_state)
        expected_state = (
            _coerce_state(expected_from_state)
            if expected_from_state is not None
            else None
        )
        clean_actor = redact_egress_text(_validate_non_empty_str("actor", actor))
        clean_reason = redact_egress_text(str(reason))
        clean_evidence = scrub_opportunity_payload(dict(evidence or {}))
        clean_idem = _validate_optional_idempotency_key(idempotency_key)
        tf_delta = _validate_non_negative_int("tools_forged_delta", tools_forged_delta)
        ep_delta = _validate_finite_float(
            "epistemic_yield_delta", epistemic_yield_delta, min_value=0.0
        )
        portal_deltas = _normalize_portals(portals_composed_ids)
        payout_override: float | None = None
        if target_state == LifecycleState.PAID_OUT.value:
            if actual_payout_usd is None:
                raise ValueError(
                    "actual_payout_usd is required when transitioning to PAID_OUT"
                )
            payout_override = _validate_finite_float(
                "actual_payout_usd", actual_payout_usd, min_value=0.0
            )
        elif actual_payout_usd is not None:
            payout_override = _validate_finite_float(
                "actual_payout_usd", actual_payout_usd, min_value=0.0
            )
        now_ts = time.time()
        event_id = uuid.uuid4().hex

        def _tx() -> tuple[str, dict[str, Any], bool]:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    if clean_idem:
                        idem_row = self._conn.execute(
                            "SELECT from_state, opportunity_id FROM transitions WHERE idempotency_key = ?",
                            (clean_idem,),
                        ).fetchone()
                        if idem_row is not None:
                            opp_row = self._conn.execute(
                                "SELECT * FROM opportunities WHERE opportunity_id = ?",
                                (str(idem_row["opportunity_id"]),),
                            ).fetchone()
                            self._conn.execute("COMMIT")
                            if opp_row is None:
                                raise OpportunityNotFoundError(
                                    f"Opportunity {opp_id!r} not found"
                                )
                            return (
                                str(idem_row["from_state"] or ""),
                                self._row_to_opportunity_dict(opp_row),
                                True,
                            )

                    row = self._conn.execute(
                        "SELECT * FROM opportunities WHERE opportunity_id = ?",
                        (opp_id,),
                    ).fetchone()
                    if row is None:
                        raise OpportunityNotFoundError(
                            f"Opportunity {opp_id!r} not found"
                        )
                    from_state = str(row["state"])
                    if expected_state is not None and from_state != expected_state:
                        raise InvalidTransitionError(
                            f"Expected state {expected_state!r} for {opp_id!r}, got {from_state!r}"
                        )
                    allowed = ALLOWED_TRANSITIONS.get(from_state, frozenset())
                    if target_state not in allowed:
                        raise InvalidTransitionError(
                            f"Invalid transition for {opp_id!r}: {from_state} -> {target_state}"
                        )

                    new_tools_forged = int(row["tools_forged_count"]) + tf_delta
                    try:
                        existing_portals = json.loads(row["portals_composed_json"])
                    except (TypeError, json.JSONDecodeError):
                        existing_portals = []
                    merged_portals = _merge_portals(existing_portals, portal_deltas)
                    new_epistemic = round(
                        float(row["epistemic_yield_score"]) + ep_delta, 6
                    )

                    new_realized_payout = float(row["realized_payout_usd"])
                    new_paid_out_at = row["paid_out_at"]
                    recorded_actual_payout: float | None = None
                    if target_state == LifecycleState.PAID_OUT.value:
                        assert payout_override is not None
                        recorded_actual_payout = payout_override
                        new_realized_payout = recorded_actual_payout
                        new_paid_out_at = now_ts

                    self._conn.execute(
                        """
                        UPDATE opportunities
                        SET state = ?,
                            realized_payout_usd = ?,
                            tools_forged_count = ?,
                            portals_composed_json = ?,
                            epistemic_yield_score = ?,
                            updated_at = ?,
                            paid_out_at = ?
                        WHERE opportunity_id = ?
                        """,
                        (
                            target_state,
                            new_realized_payout,
                            new_tools_forged,
                            json.dumps(merged_portals),
                            new_epistemic,
                            now_ts,
                            new_paid_out_at,
                            opp_id,
                        ),
                    )
                    self._conn.execute(
                        """
                        INSERT INTO transitions (
                            event_id, opportunity_id, from_state, to_state, actor, reason,
                            evidence_json, actual_payout_usd, tools_forged_delta,
                            portals_composed_delta_json, epistemic_yield_delta,
                            provenance, idempotency_key, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event_id,
                            opp_id,
                            from_state,
                            target_state,
                            clean_actor,
                            clean_reason,
                            json.dumps(clean_evidence, sort_keys=True),
                            recorded_actual_payout,
                            tf_delta,
                            json.dumps(list(portal_deltas)),
                            ep_delta,
                            self.provenance,
                            clean_idem,
                            now_ts,
                        ),
                    )
                    if tf_delta > 0 or portal_deltas or ep_delta > 0.0:
                        self._conn.execute(
                            """
                            INSERT INTO epistemic_yield_events (
                                event_id, opportunity_id, tools_forged_delta,
                                portals_composed_delta_json, epistemic_yield_delta,
                                actor, reason, provenance, idempotency_key, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?)
                            """,
                            (
                                f"tr_yield:{event_id}",
                                opp_id,
                                tf_delta,
                                json.dumps(list(portal_deltas)),
                                ep_delta,
                                clean_actor,
                                clean_reason,
                                self.provenance,
                                now_ts,
                            ),
                        )
                    updated_row = self._conn.execute(
                        "SELECT * FROM opportunities WHERE opportunity_id = ?",
                        (opp_id,),
                    ).fetchone()
                    record = self._row_to_opportunity_dict(updated_row)
                    self._enqueue_outbox_in_txn(
                        event_id=event_id,
                        event={
                            "event_type": "opportunity_transitioned",
                            "event_id": event_id,
                            "ts_utc": _utc_iso(now_ts),
                            "provenance": self.provenance,
                            "opportunity_id": opp_id,
                            "from_state": from_state,
                            "to_state": target_state,
                            "actor": clean_actor,
                            "reason": clean_reason,
                            "evidence": clean_evidence,
                            "actual_payout_usd": recorded_actual_payout,
                            "tools_forged_delta": tf_delta,
                            "portals_composed_delta": list(portal_deltas),
                            "epistemic_yield_delta": ep_delta,
                        },
                        created_at=now_ts,
                    )
                    self._conn.execute("COMMIT")
                    return from_state, record, False
                except Exception:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.OperationalError:
                        pass
                    raise

        from_state, record, replayed = self._run_with_retry(_tx)
        self.flush_jsonl_outbox()
        if not replayed:
            self._emit_telemetry(
                phase="transition",
                consumer_id=(
                    "founder_queue"
                    if target_state == LifecycleState.QUEUED_FOR_FOUNDER.value
                    else "metabolic_lifecycle_consumer"
                ),
                activation_mechanism="metabolic_ledger_transition",
                receipt_id=f"tr:{opp_id}:{from_state}:{target_state}:{event_id}",
                detail={
                    "event_id": event_id,
                    "opportunity_id": opp_id,
                    "from_state": from_state,
                    "to_state": target_state,
                    "tools_forged_delta": tf_delta,
                    "epistemic_yield_delta": ep_delta,
                },
            )
        return record

    def record_epistemic_yield(
        self,
        opportunity_id: str,
        *,
        tools_forged_delta: int = 0,
        portals_composed_ids: Iterable[str] = (),
        epistemic_yield_delta: float = 0.0,
        reason: str = "",
        actor: str = "metabolic_ledger",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """Record Asymmetric Convexity tool/portal yield at any lifecycle stage."""
        self._ensure_open()
        opp_id = _scrub_opportunity_id(opportunity_id)
        tf_delta = _validate_non_negative_int("tools_forged_delta", tools_forged_delta)
        ep_delta = _validate_finite_float(
            "epistemic_yield_delta", epistemic_yield_delta, min_value=0.0
        )
        portal_deltas = _normalize_portals(portals_composed_ids)
        clean_actor = redact_egress_text(_validate_non_empty_str("actor", actor))
        clean_reason = redact_egress_text(str(reason))
        clean_idem = _validate_optional_idempotency_key(idempotency_key)
        event_id = uuid.uuid4().hex
        now_ts = time.time()

        def _tx() -> tuple[dict[str, Any], bool]:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    if clean_idem:
                        idem_row = self._conn.execute(
                            "SELECT opportunity_id FROM epistemic_yield_events WHERE idempotency_key = ?",
                            (clean_idem,),
                        ).fetchone()
                        if idem_row is not None:
                            opp_row = self._conn.execute(
                                "SELECT * FROM opportunities WHERE opportunity_id = ?",
                                (str(idem_row["opportunity_id"]),),
                            ).fetchone()
                            self._conn.execute("COMMIT")
                            if opp_row is None:
                                raise OpportunityNotFoundError(
                                    f"Opportunity {opp_id!r} not found"
                                )
                            return self._row_to_opportunity_dict(opp_row), True

                    row = self._conn.execute(
                        "SELECT * FROM opportunities WHERE opportunity_id = ?",
                        (opp_id,),
                    ).fetchone()
                    if row is None:
                        raise OpportunityNotFoundError(
                            f"Opportunity {opp_id!r} not found"
                        )
                    new_tools = int(row["tools_forged_count"]) + tf_delta
                    try:
                        existing_portals = json.loads(row["portals_composed_json"])
                    except (TypeError, json.JSONDecodeError):
                        existing_portals = []
                    merged_portals = _merge_portals(existing_portals, portal_deltas)
                    new_epistemic = round(
                        float(row["epistemic_yield_score"]) + ep_delta, 6
                    )
                    self._conn.execute(
                        """
                        UPDATE opportunities
                        SET tools_forged_count = ?,
                            portals_composed_json = ?,
                            epistemic_yield_score = ?,
                            updated_at = ?
                        WHERE opportunity_id = ?
                        """,
                        (
                            new_tools,
                            json.dumps(merged_portals),
                            new_epistemic,
                            now_ts,
                            opp_id,
                        ),
                    )
                    self._conn.execute(
                        """
                        INSERT INTO epistemic_yield_events (
                            event_id, opportunity_id, tools_forged_delta,
                            portals_composed_delta_json, epistemic_yield_delta,
                            actor, reason, provenance, idempotency_key, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event_id,
                            opp_id,
                            tf_delta,
                            json.dumps(list(portal_deltas)),
                            ep_delta,
                            clean_actor,
                            clean_reason,
                            self.provenance,
                            clean_idem,
                            now_ts,
                        ),
                    )
                    updated_row = self._conn.execute(
                        "SELECT * FROM opportunities WHERE opportunity_id = ?",
                        (opp_id,),
                    ).fetchone()
                    record = self._row_to_opportunity_dict(updated_row)
                    self._enqueue_outbox_in_txn(
                        event_id=event_id,
                        event={
                            "event_type": "epistemic_yield_recorded",
                            "event_id": event_id,
                            "ts_utc": _utc_iso(now_ts),
                            "provenance": self.provenance,
                            "opportunity_id": opp_id,
                            "actor": clean_actor,
                            "reason": clean_reason,
                            "tools_forged_delta": tf_delta,
                            "portals_composed_delta": list(portal_deltas),
                            "epistemic_yield_delta": ep_delta,
                        },
                        created_at=now_ts,
                    )
                    self._conn.execute("COMMIT")
                    return record, False
                except Exception:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.OperationalError:
                        pass
                    raise

        record, replayed = self._run_with_retry(_tx)
        self.flush_jsonl_outbox()
        if not replayed:
            self._emit_telemetry(
                phase="record_epistemic_yield",
                consumer_id="asymmetric_convexity_tracker",
                activation_mechanism="metabolic_epistemic_yield",
                receipt_id=f"yield:{event_id}",
                detail={
                    "event_id": event_id,
                    "opportunity_id": opp_id,
                    "tools_forged_delta": tf_delta,
                    "portals_composed_delta": list(portal_deltas),
                    "epistemic_yield_delta": ep_delta,
                },
            )
        return record

    def admit_by_voi(
        self,
        opportunity_id: str,
        *,
        min_net_ev_usd: float = 0.0,
        actor: str = "voi_gate",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """Admit an opportunity if computed net_ev_usd >= min_net_ev_usd, else discard.

        Enforces DISCOVERED source state atomically inside the transition write
        transaction so a stale VoI decision can never discard already-advanced work.
        """
        self._ensure_open()
        opp_id = _scrub_opportunity_id(opportunity_id)
        threshold = _validate_finite_float("min_net_ev_usd", min_net_ev_usd)
        opp = self.get_opportunity(opp_id)
        if opp is None:
            raise OpportunityNotFoundError(f"Opportunity {opp_id!r} not found")
        if opp["state"] != LifecycleState.DISCOVERED.value:
            raise InvalidTransitionError(
                f"admit_by_voi requires DISCOVERED state, got {opp['state']!r}"
            )
        net_ev = compute_net_ev_usd(
            opp["payout_usd"],
            opp["p_win_jev"],
            opp["competition_penalty"],
            opp["est_compute_usd"],
        )
        if net_ev >= threshold:
            return self.transition(
                opp_id,
                LifecycleState.VOI_ADMITTED,
                expected_from_state=LifecycleState.DISCOVERED,
                actor=actor,
                reason=f"net_ev_usd={net_ev} >= min_net_ev_usd={threshold}",
                evidence={"net_ev_usd": net_ev, "min_net_ev_usd": threshold},
                idempotency_key=idempotency_key,
            )
        return self.transition(
            opp_id,
            LifecycleState.DISCARDED_NO_POC,
            expected_from_state=LifecycleState.DISCOVERED,
            actor=actor,
            reason=f"negative_or_below_threshold_ev: {net_ev} < {threshold}",
            evidence={"net_ev_usd": net_ev, "min_net_ev_usd": threshold},
            idempotency_key=idempotency_key,
        )

    def _estimate_cost_from_tokens(
        self,
        *,
        model: str,
        input_tokens: int,
        output_tokens: int,
    ) -> float | None:
        if not model or (input_tokens == 0 and output_tokens == 0):
            return None
        lower_model = model.lower()
        if "jev" in lower_model:
            return estimate_hosted_jev_cost_usd(input_tokens, output_tokens)
        return estimate_openrouter_cost_usd(
            input_tokens, output_tokens, model=model
        )

    def record_compute_spend(
        self,
        *,
        opportunity_id: str | None = None,
        amount_usd: float,
        scope_key: str = "metabolic_compute",
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        budget_reservation_id: str = "",
        idempotency_key: str = "",
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Record realized compute spend with BudgetLedger settlement and zero hardcoded caps."""
        self._ensure_open()
        amt = _validate_finite_float("amount_usd", amount_usd, min_value=0.0)
        in_tok = _validate_non_negative_int("input_tokens", input_tokens)
        out_tok = _validate_non_negative_int("output_tokens", output_tokens)
        if amt == 0.0 and (in_tok > 0 or out_tok > 0) and model:
            estimated = self._estimate_cost_from_tokens(
                model=model, input_tokens=in_tok, output_tokens=out_tok
            )
            if estimated is not None:
                amt = estimated
        clean_scope = redact_egress_text(_validate_non_empty_str("scope_key", scope_key))
        clean_model = redact_egress_text(str(model))
        clean_res_id = redact_egress_text(str(budget_reservation_id).strip())
        clean_idem = _validate_optional_idempotency_key(idempotency_key)
        clean_opp_id: str | None = None
        if opportunity_id is not None:
            clean_opp_id = _scrub_opportunity_id(opportunity_id)
        now_ts = time.time()
        event_ts = (
            _validate_finite_float("timestamp", timestamp, min_value=0.0)
            if timestamp is not None
            else now_ts
        )
        event_id = uuid.uuid4().hex

        def _find_existing() -> dict[str, Any] | None:
            with self._lock:
                if clean_idem:
                    row = self._conn.execute(
                        "SELECT * FROM compute_spend WHERE idempotency_key = ?",
                        (clean_idem,),
                    ).fetchone()
                    if row is not None:
                        return self._row_to_spend_dict(row)
                if clean_res_id:
                    row = self._conn.execute(
                        "SELECT * FROM compute_spend WHERE budget_reservation_id = ?",
                        (clean_res_id,),
                    ).fetchone()
                    if row is not None:
                        return self._row_to_spend_dict(row)
            return None

        existing_event = self._run_with_retry(_find_existing)
        if existing_event is not None:
            self.flush_jsonl_outbox()
            return existing_event

        budget_receipt_dict: dict[str, Any] | None = None
        if self.budget_ledger is not None and clean_res_id:
            commit_receipt = self.budget_ledger.commit(
                clean_res_id,
                amt,
                allow_expired=True,
                allow_missing=False,
            )
            budget_receipt_dict = {
                "reservation_id": commit_receipt.reservation_id,
                "scope_key": commit_receipt.scope_key,
                "estimated_usd": commit_receipt.estimated_usd,
                "actual_usd": commit_receipt.actual_usd,
                "overage_usd": commit_receipt.overage_usd,
                "refund_usd": commit_receipt.refund_usd,
                "spent_usd_after": commit_receipt.spent_usd_after,
                "window_id": commit_receipt.window_id,
            }

        event: dict[str, Any] = {
            "event_id": event_id,
            "opportunity_id": clean_opp_id,
            "amount_usd": amt,
            "scope_key": clean_scope,
            "model": clean_model,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "budget_reservation_id": clean_res_id,
            "provenance": self.provenance,
            "idempotency_key": clean_idem,
            "timestamp": event_ts,
            "created_at": now_ts,
        }
        if budget_receipt_dict is not None:
            event["budget_commit_receipt"] = budget_receipt_dict

        def _tx() -> tuple[dict[str, Any], bool]:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    if clean_idem:
                        row = self._conn.execute(
                            "SELECT * FROM compute_spend WHERE idempotency_key = ?",
                            (clean_idem,),
                        ).fetchone()
                        if row is not None:
                            self._conn.execute("COMMIT")
                            return self._row_to_spend_dict(row), True
                    if clean_res_id:
                        row = self._conn.execute(
                            "SELECT * FROM compute_spend WHERE budget_reservation_id = ?",
                            (clean_res_id,),
                        ).fetchone()
                        if row is not None:
                            self._conn.execute("COMMIT")
                            return self._row_to_spend_dict(row), True

                    self._conn.execute(
                        """
                        INSERT INTO compute_spend (
                            event_id, opportunity_id, amount_usd, scope_key,
                            model, input_tokens, output_tokens,
                            budget_reservation_id, provenance, idempotency_key,
                            timestamp, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event_id,
                            clean_opp_id,
                            amt,
                            clean_scope,
                            clean_model,
                            in_tok,
                            out_tok,
                            clean_res_id,
                            self.provenance,
                            clean_idem,
                            event_ts,
                            now_ts,
                        ),
                    )
                    self._enqueue_outbox_in_txn(
                        event_id=event_id,
                        event={
                            "event_type": "compute_spend_recorded",
                            "ts_utc": _utc_iso(event_ts),
                            **event,
                        },
                        created_at=now_ts,
                    )
                    self._conn.execute("COMMIT")
                    return event, False
                except Exception:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.OperationalError:
                        pass
                    raise

        persisted_event, replayed = self._run_with_retry(_tx)
        self.flush_jsonl_outbox()
        if not replayed:
            self._emit_telemetry(
                phase="record_compute_spend",
                consumer_id="autopoiesis_ratio_calculator",
                activation_mechanism="metabolic_compute_spend",
                receipt_id=f"spend:{event_id}",
                detail={
                    "event_id": event_id,
                    "opportunity_id": clean_opp_id,
                    "amount_usd": amt,
                    "scope_key": clean_scope,
                    "model": clean_model,
                    "budget_settled": budget_receipt_dict is not None,
                },
            )
        return persisted_event

    def get_opportunity(self, opportunity_id: str) -> dict[str, Any] | None:
        """Return opportunity dict by ID, or None if missing."""
        self._ensure_open()
        opp_id = _scrub_opportunity_id(opportunity_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM opportunities WHERE opportunity_id = ?",
                (opp_id,),
            ).fetchone()
        return self._row_to_opportunity_dict(row) if row is not None else None

    def list_opportunities(
        self,
        *,
        state: str | None = None,
        channel: str | None = None,
        order_by_ev: bool = True,
        provenance: str | None = None,
    ) -> list[dict[str, Any]]:
        """List opportunities with optional state/channel/provenance filters."""
        self._ensure_open()
        eff_prov = (
            self.provenance
            if provenance is None
            else normalize_provenance(provenance, strict=True)
        )
        clauses: list[str] = ["provenance = ?"]
        params: list[Any] = [eff_prov]
        if state is not None:
            clauses.append("state = ?")
            params.append(_coerce_state(state))
        if channel is not None:
            if channel not in VALID_CHANNELS:
                raise ValueError(
                    f"channel must be one of {sorted(VALID_CHANNELS)}, got {channel!r}"
                )
            clauses.append("channel = ?")
            params.append(channel)
        where_sql = f"WHERE {' AND '.join(clauses)}"
        order_sql = (
            "ORDER BY net_ev_usd DESC, p_win_jev DESC, opportunity_id ASC"
            if order_by_ev
            else "ORDER BY created_at ASC, opportunity_id ASC"
        )
        sql = f"SELECT * FROM opportunities {where_sql} {order_sql}"
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_opportunity_dict(r) for r in rows]

    def get_transitions(self, opportunity_id: str) -> list[dict[str, Any]]:
        """Return ordered transition history for an opportunity."""
        self._ensure_open()
        opp_id = _scrub_opportunity_id(opportunity_id)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM transitions WHERE opportunity_id = ? ORDER BY id ASC",
                (opp_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            try:
                evidence = json.loads(r["evidence_json"])
            except (TypeError, json.JSONDecodeError):
                evidence = {}
            try:
                portal_deltas = json.loads(r["portals_composed_delta_json"])
            except (TypeError, json.JSONDecodeError):
                portal_deltas = []
            result.append(
                {
                    "id": int(r["id"]),
                    "event_id": str(r["event_id"]),
                    "opportunity_id": r["opportunity_id"],
                    "from_state": r["from_state"],
                    "to_state": r["to_state"],
                    "actor": r["actor"],
                    "reason": r["reason"],
                    "evidence": evidence if isinstance(evidence, dict) else {},
                    "actual_payout_usd": (
                        float(r["actual_payout_usd"])
                        if r["actual_payout_usd"] is not None
                        else None
                    ),
                    "tools_forged_delta": int(r["tools_forged_delta"]),
                    "portals_composed_delta": (
                        portal_deltas if isinstance(portal_deltas, list) else []
                    ),
                    "epistemic_yield_delta": float(r["epistemic_yield_delta"]),
                    "provenance": str(r["provenance"]),
                    "created_at": float(r["created_at"]),
                }
            )
        return result

    def compute_metabolic_autopoiesis_ratio(
        self,
        window_days: float = 30.0,
        *,
        now_ts: float | None = None,
        provenance: str | None = None,
    ) -> dict[str, Any]:
        """Compute verified revenue vs. compute spend ratio over a rolling window."""
        self._ensure_open()
        w_days = _validate_finite_float("window_days", window_days, min_value=0.0)
        end_ts = (
            _validate_finite_float("now_ts", now_ts, min_value=0.0)
            if now_ts is not None
            else time.time()
        )
        start_ts = end_ts - (w_days * 86400.0)
        eff_prov = (
            self.provenance
            if provenance is None
            else normalize_provenance(provenance, strict=True)
        )

        with self._lock:
            paid_rows = self._conn.execute(
                """
                SELECT realized_payout_usd
                FROM opportunities
                WHERE state = ? AND provenance = ?
                  AND paid_out_at IS NOT NULL
                  AND paid_out_at >= ? AND paid_out_at <= ?
                """,
                (LifecycleState.PAID_OUT.value, eff_prov, start_ts, end_ts),
            ).fetchall()
            spend_row = self._conn.execute(
                """
                SELECT COALESCE(SUM(amount_usd), 0.0) AS total_usd,
                       COUNT(*) AS event_count
                FROM compute_spend
                WHERE provenance = ?
                  AND timestamp >= ? AND timestamp <= ?
                """,
                (eff_prov, start_ts, end_ts),
            ).fetchone()
            yield_rows = self._conn.execute(
                """
                SELECT tools_forged_delta, portals_composed_delta_json, epistemic_yield_delta
                FROM epistemic_yield_events
                WHERE provenance = ?
                  AND created_at >= ? AND created_at <= ?
                ORDER BY created_at ASC
                """,
                (eff_prov, start_ts, end_ts),
            ).fetchall()

        verified_revenue_raw = sum(float(r["realized_payout_usd"]) for r in paid_rows)
        paid_out_count = len(paid_rows)
        total_compute_raw = float(spend_row["total_usd"])
        compute_event_count = int(spend_row["event_count"])

        if total_compute_raw <= 0.0:
            autopoiesis_ratio: float | None = None
            infinite_roi = verified_revenue_raw > 0.0
            self_sustaining = verified_revenue_raw > 0.0
            total_compute_out = 0.0
        else:
            autopoiesis_ratio = round(verified_revenue_raw / total_compute_raw, 6)
            infinite_roi = False
            self_sustaining = verified_revenue_raw > total_compute_raw
            total_compute_out = (
                round(total_compute_raw, 10)
                if total_compute_raw < 1e-6
                else round(total_compute_raw, 6)
            )

        verified_revenue_out = round(verified_revenue_raw, 6)

        tools_forged_total = 0
        epistemic_total = 0.0
        portals_all: list[str] = []
        seen_portals: set[str] = set()
        for r in yield_rows:
            tools_forged_total += int(r["tools_forged_delta"])
            epistemic_total += float(r["epistemic_yield_delta"])
            try:
                p_list = json.loads(r["portals_composed_delta_json"])
            except (TypeError, json.JSONDecodeError):
                p_list = []
            if isinstance(p_list, list):
                for pid in p_list:
                    if isinstance(pid, str) and pid and pid not in seen_portals:
                        seen_portals.add(pid)
                        portals_all.append(pid)

        return {
            "provenance": eff_prov,
            "window_days": w_days,
            "verified_revenue_usd": verified_revenue_out,
            "realized_payout_usd": verified_revenue_out,
            "total_compute_usd": total_compute_out,
            "autopoiesis_ratio": autopoiesis_ratio,
            "infinite_roi": infinite_roi,
            "self_sustaining": self_sustaining,
            "paid_out_count": paid_out_count,
            "compute_event_count": compute_event_count,
            "tools_forged_count": tools_forged_total,
            "portals_composed_ids": portals_all,
            "epistemic_yield_score": round(epistemic_total, 6),
            "window_start_utc": _utc_iso(start_ts),
            "window_end_utc": _utc_iso(end_ts),
        }

    def summary(
        self,
        *,
        window_days: float = 30.0,
        provenance: str | None = None,
    ) -> dict[str, Any]:
        """Return portfolio-level counts, EV sums, realized payout, and yield metrics."""
        self._ensure_open()
        eff_prov = (
            self.provenance
            if provenance is None
            else normalize_provenance(provenance, strict=True)
        )
        ratio = self.compute_metabolic_autopoiesis_ratio(
            window_days=window_days, provenance=eff_prov
        )
        opps = self.list_opportunities(order_by_ev=True, provenance=eff_prov)
        by_state: dict[str, int] = {s: 0 for s in LIFECYCLE_STATES}
        by_channel: dict[str, int] = {c: 0 for c in sorted(VALID_CHANNELS)}
        total_net_ev = 0.0
        total_realized_payout = 0.0
        for opp in opps:
            st = opp["state"]
            by_state[st] = by_state.get(st, 0) + 1
            ch = opp["channel"]
            by_channel[ch] = by_channel.get(ch, 0) + 1
            total_net_ev += float(opp["net_ev_usd"])
            total_realized_payout += float(opp["realized_payout_usd"])

        return {
            "db_path": str(self.db_path),
            "jsonl_path": str(self.jsonl_path),
            "provenance": eff_prov,
            "opportunity_count": len(opps),
            "by_state": by_state,
            "by_channel": by_channel,
            "total_net_ev_usd": round(total_net_ev, 6),
            "realized_payout_usd": round(total_realized_payout, 6),
            "tools_forged_count": ratio["tools_forged_count"],
            "portals_composed_ids": ratio["portals_composed_ids"],
            "epistemic_yield_score": ratio["epistemic_yield_score"],
            "autopoiesis": ratio,
        }

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> MetabolicLedger:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def compute_metabolic_autopoiesis_ratio(
    ledger: MetabolicLedger | Path | str,
    *,
    window_days: float = 30.0,
    now_ts: float | None = None,
    provenance: str | None = None,
) -> dict[str, Any]:
    """Standalone helper accepting a MetabolicLedger instance or SQLite DB path."""
    if isinstance(ledger, MetabolicLedger):
        return ledger.compute_metabolic_autopoiesis_ratio(
            window_days=window_days, now_ts=now_ts, provenance=provenance
        )
    eff_prov = (
        PROVENANCE_LIVE
        if provenance is None
        else normalize_provenance(provenance, strict=True)
    )
    temp_ledger = MetabolicLedger(db_path=ledger, provenance=eff_prov)
    try:
        return temp_ledger.compute_metabolic_autopoiesis_ratio(
            window_days=window_days, now_ts=now_ts, provenance=eff_prov
        )
    finally:
        temp_ledger.close()


def run_post_wave_consolidation(
    repo_root: Path | str | None = None,
    *,
    window_days: float = 30.0,
    db_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
    provenance: str = PROVENANCE_LIVE,
) -> dict[str, Any]:
    """Post-wave consolidation summarizing EV, payouts, and battle-forged tool yield."""
    canonical_prov = normalize_provenance(provenance, strict=True)
    if ops_dir is not None:
        resolved_ops = Path(ops_dir)
    elif repo_root is not None:
        resolved_ops = Path(repo_root) / ".ops"
    else:
        resolved_ops = Path.cwd() / ".ops"
    resolved_db = Path(db_path) if db_path is not None else resolved_ops / DEFAULT_DB_FILENAME

    ledger = MetabolicLedger(
        db_path=resolved_db,
        ops_dir=resolved_ops,
        provenance=canonical_prov,
    )
    try:
        summary_data = ledger.summary(window_days=window_days, provenance=canonical_prov)
        ratio = summary_data["autopoiesis"]
        has_activity = bool(
            ratio["paid_out_count"] > 0
            or ratio["compute_event_count"] > 0
            or ratio["tools_forged_count"] > 0
            or len(ratio["portals_composed_ids"]) > 0
        )
        ledger._emit_telemetry(
            organ_id=_CONSOLIDATION_ORGAN_ID,
            phase="post_wave_consolidation",
            consumer_id="wave_closeout_consolidation",
            activation_mechanism="run_post_wave_consolidation",
            receipt_id=f"consolidate:{int(time.time() * 1000)}",
            effective=has_activity,
            detail={
                "opportunity_count": summary_data["opportunity_count"],
                "total_net_ev_usd": summary_data["total_net_ev_usd"],
                "realized_payout_usd": summary_data["realized_payout_usd"],
                "tools_forged_count": summary_data["tools_forged_count"],
                "epistemic_yield_score": summary_data["epistemic_yield_score"],
                "has_window_activity": has_activity,
            },
        )
        return {
            "status": "ok",
            "provenance": canonical_prov,
            **summary_data,
        }
    finally:
        ledger.close()


__all__ = [
    "ALLOWED_TRANSITIONS",
    "DEFAULT_DB_FILENAME",
    "DEFAULT_JSONL_FILENAME",
    "InvalidTransitionError",
    "LIFECYCLE_STATES",
    "LifecycleState",
    "MetabolicLedger",
    "MetabolicLedgerError",
    "OpportunityEV",
    "OpportunityNotFoundError",
    "PROVENANCE_DRY_RUN",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "VALID_CHANNELS",
    "compute_metabolic_autopoiesis_ratio",
    "compute_net_ev_usd",
    "rank_opportunities_by_ev",
    "run_post_wave_consolidation",
    "scrub_opportunity_payload",
]
