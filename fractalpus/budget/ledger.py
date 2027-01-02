from __future__ import annotations

import os
import sqlite3
import subprocess
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Self, TypeVar

from fractalpus.budget import ledger_rollup_cell as _rollup_cell
from fractalpus.budget import runaway_loop_breaker as _loop_breaker
from fractalpus.budget.ledger_cells import connection as _conn_cell
from fractalpus.budget.ledger_cells import lease_context as _lease_ctx
from fractalpus.budget.ledger_cells import peer_routing as _peer_routing
from fractalpus.budget.ledger_cells import schema_and_caps as _schema_caps
from fractalpus.budget.ledger_cells import settlement_rollup as _settlement_rollup
from fractalpus.budget.ledger_cells import transactions as _txns
from fractalpus.budget.ledger_cells.lease_context import LeaseContext
from fractalpus.budget.ledger_cells.models import (  # noqa: F401
    _BUSY_ERROR_CODES,
    _SCHEMA_SQL,
    _UNCAPPED_BUDGET_TOKENS,
    _ZERO,
    DEFAULT_DAILY_EMBEDDED_LLM_CAP_USD,
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    DEFAULT_DAILY_EMBEDDED_LLM_WINDOW_SECONDS,
    DEFAULT_DAILY_JEV_CAP_USD,
    DEFAULT_DAILY_JEV_SCOPE,
    DEFAULT_DAILY_JEV_WINDOW_SECONDS,
    DEFAULT_DOGFOOD_EMBEDDED_LLM_CAP_USD,
    DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE,
    DEFAULT_DOGFOOD_RUN_CAP_USD,
    DEFAULT_DOGFOOD_RUN_SCOPE,
    DEFAULT_EMBEDDED_LLM_SCOPE_CAPS,
    DEFAULT_JEV_SCOPE_CAPS,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    LEGACY_DEFAULT_SCOPE_CAPS,
    OPENROUTER_DEEPSEEK_V41_1214_ALIAS,
    OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M,
    OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M,
    OPENROUTER_DEEPSEEK_V41_1214_CONTEXT_WINDOW,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M,
    OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL,
    OPENROUTER_ENDPOINT,
    UNCAPPED_HIGH_WATERMARK_USD,
    BudgetLedgerError,
    BudgetReconciliationReceipt,
    BudgetSnapshot,
    CommitReceipt,
    InsufficientBudgetError,
    ReservationHandle,
    ReservationNotFoundError,
    ReservationStateError,
)
from fractalpus.budget.ledger_cells.settlement_rollup import (  # noqa: F401
    SettlementBucketRollup,
    SettlementRollupReport,
)
from fractalpus.budget.runaway_loop_breaker import (
    BreakerDecision,
    ShiftSpendEvent,
)
from fractalpus.strangler_cells import budget_ledger_helpers as _helpers

_T = TypeVar("_T")

# Canonical SSOT constants kept on ledger.py.
HOSTED_JEV_ENDPOINT: str = "https://api.typesafe.ai/v1/systemone"
TYPESAFE_STD_2027_INPUT_USD_PER_1M: float = 0.042
TYPESAFE_STD_2027_OUTPUT_USD_PER_1M: float = 0.0

# Re-exported helper aliases for full public & internal compatibility.
_find_budget_ledger_s0_binary = _rollup_cell._find_budget_ledger_s0_binary
_coerce_non_neg_int = _rollup_cell._coerce_non_neg_int
_coerce_non_neg_float = _rollup_cell._coerce_non_neg_float
_aggregate_token_cost_and_burn_rate_python = _rollup_cell._aggregate_token_cost_and_burn_rate_python

# Re-exported scalar/path/validation helpers from budget_ledger_helpers.
_is_uncapped_budget_value = _helpers._is_uncapped_budget_value
_extract_config_budget_values = _helpers._extract_config_budget_values
_config_requests_uncapped_budget = _helpers._config_requests_uncapped_budget
_is_busy_error = _helpers._is_busy_error
_is_pid_alive = _helpers._is_pid_alive
_backoff_sleep = _helpers._backoff_sleep
_validate_non_empty_str = _helpers._validate_non_empty_str
_validate_float = _helpers._validate_float
_validate_int_non_negative = _helpers._validate_int_non_negative
_to_decimal = _helpers._to_decimal
_format_decimal = _helpers._format_decimal
_window_id_for = _helpers._window_id_for
_rollback_quietly = _helpers._rollback_quietly
_parse_gitdir_pointer = _helpers._parse_gitdir_pointer
_resolve_primary_git_common_dir = _helpers._resolve_primary_git_common_dir
resolve_canonical_budget_db_path = _helpers.resolve_canonical_budget_db_path
_discover_peer_ledger_db_paths = _helpers._discover_peer_ledger_db_paths
_emit_budget_capability_receipt = _helpers._emit_budget_capability_receipt


def estimate_openrouter_cost_usd(
    input_tokens: int | None,
    output_tokens: int | None = 0,
    *,
    model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    cache_hit: bool = False,
) -> float | None:
    """Estimate OpenRouter embedded LLM cost (default DeepSeek V4.1-1214 pricing)."""
    return _helpers.estimate_openrouter_cost_usd(
        input_tokens, output_tokens, model=model, cache_hit=cache_hit
    )


def estimate_hosted_jev_cost_usd(
    input_tokens: int | None,
    output_tokens: int | None = 0,
    *,
    cache_hit: bool = False,
) -> float | None:
    """Estimate hosted jev-1.16.0 cost under TypeSafe Std 2027 pricing."""
    return _helpers.estimate_hosted_jev_cost_usd(
        input_tokens,
        output_tokens,
        cache_hit=cache_hit,
        input_usd_per_1m=TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        output_usd_per_1m=TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    )


def _resolve_owner_identity(
    owner_pid: int | None, conversation_id: str | None
) -> tuple[int | None, str | None]:
    eff_conv_id = (
        conversation_id.strip()
        if isinstance(conversation_id, str) and conversation_id.strip()
        else None
    )
    if owner_pid is not None:
        return _validate_int_non_negative("owner_pid", owner_pid), eff_conv_id
    if eff_conv_id is not None:
        return None, eff_conv_id
    return os.getpid(), eff_conv_id


class BudgetLedger:
    """SQLite-backed budget ledger supporting atomic reserve/commit/rollback leases."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        default_cap_usd: float | None = None,
        window_seconds: float | None = None,
        busy_timeout_ms: int = 30000,
        max_busy_retries: int = 120,
        seed_default_caps: bool = False,
        reconcile_legacy_caps: bool | None = None,
        peer_db_paths: Sequence[Path | str] | None = None,
        reconcile_missing_scope: str | None = None,
        resolve_canonical_db: bool = True,
        _is_peer_proxy: bool = False,
    ) -> None:
        self._db_path = Path(db_path)
        raw_db_str = str(db_path)
        self._is_memory = raw_db_str == ":memory:" or raw_db_str.startswith("file::memory:")
        if not self._is_memory:
            if resolve_canonical_db and not _is_peer_proxy:
                self._db_path = resolve_canonical_budget_db_path(self._db_path)
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._explicit_peer_db_paths: tuple[Path, ...] = tuple(Path(p) for p in (peer_db_paths or ()))
        self._reconcile_missing_scope: str | None = (
            _validate_non_empty_str("reconcile_missing_scope", reconcile_missing_scope)
            if reconcile_missing_scope is not None
            else None
        )
        self._is_peer_proxy = bool(_is_peer_proxy)
        self._default_cap_usd: Decimal | None = (
            None if default_cap_usd is None else _to_decimal("default_cap_usd", default_cap_usd)
        )
        self._window_seconds: Decimal | None = (
            None
            if window_seconds is None
            else Decimal(str(_validate_float("window_seconds", window_seconds, allow_zero=False)))
        )
        self._busy_timeout_ms = _validate_int_non_negative("busy_timeout_ms", busy_timeout_ms)
        self._max_busy_retries = _validate_int_non_negative("max_busy_retries", max_busy_retries)
        self._seed_default_caps = bool(seed_default_caps)
        self._reconcile_legacy_caps = reconcile_legacy_caps
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: set[sqlite3.Connection] = set()
        self._memory_conn: sqlite3.Connection | None = None
        self._closed = False
        self._last_reconciliation_receipt: BudgetReconciliationReceipt | None = None
        self._init_db()

    @property
    def last_reconciliation_receipt(self) -> BudgetReconciliationReceipt | None:
        return self._last_reconciliation_receipt

    def _open_connection(self) -> sqlite3.Connection:
        with self._conns_lock:
            if self._closed:
                raise BudgetLedgerError("BudgetLedger is closed")
        return _conn_cell.open_sqlite_connection(self._db_path, self._busy_timeout_ms)

    @contextmanager
    def _connection_scope(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            with self._conns_lock:
                if self._closed:
                    raise BudgetLedgerError("BudgetLedger is closed")
                if self._memory_conn is None:
                    self._memory_conn = self._open_connection()
                    self._conns.add(self._memory_conn)
                conn = self._memory_conn
            yield conn
            return
        conn = self._open_connection()
        with self._conns_lock:
            if self._closed:
                conn.close()
                raise BudgetLedgerError("BudgetLedger is closed")
            self._conns.add(conn)
        try:
            yield conn
        finally:
            with self._conns_lock:
                self._conns.discard(conn)
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _init_db(self) -> None:
        receipt, eff_cap, eff_win = _conn_cell.init_db_with_retry(
            db_path=self._db_path,
            is_memory=self._is_memory,
            is_peer_proxy=self._is_peer_proxy,
            seed_default_caps=self._seed_default_caps,
            busy_timeout_ms=self._busy_timeout_ms,
            max_busy_retries=self._max_busy_retries,
            default_cap_usd=self._default_cap_usd,
            window_seconds=self._window_seconds,
            connection_scope=self._connection_scope,
            should_reconcile_legacy=self._should_reconcile_legacy_caps,
        )
        self._default_cap_usd = eff_cap
        self._window_seconds = eff_win
        self._last_reconciliation_receipt = receipt

    def _run_write_txn(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        return _conn_cell.run_write_txn(self._connection_scope, self._max_busy_retries, fn)

    def _run_read(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        return _conn_cell.run_read(self._connection_scope, self._max_busy_retries, fn)

    def _emit_receipt(self, action: str, effective: bool, t0: float, **detail: Any) -> None:
        detail["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        _emit_budget_capability_receipt(self._db_path, action=action, effective=effective, detail=detail)

    def _ensure_reservations_schema_migrations(self, conn: sqlite3.Connection) -> None:
        _schema_caps.ensure_reservations_schema_migrations(conn)

    def _resolve_scope_config(
        self, conn: sqlite3.Connection, scope_key: str, cap_override: Decimal | None = None
    ) -> tuple[Decimal | None, Decimal | None]:
        return _schema_caps.resolve_scope_config(
            conn,
            scope_key,
            default_cap_usd=self._default_cap_usd,
            window_seconds=self._window_seconds,
            cap_override=cap_override,
        )

    def _reconcile_reservations_in_txn(
        self,
        conn: sqlite3.Connection,
        scope_key: str | None,
        now_ts: float,
        *,
        exclude_reservation_ids: Sequence[str] = (),
    ) -> tuple[int, int, Decimal]:
        return _schema_caps.reconcile_reservations_in_txn(
            conn, scope_key, now_ts, exclude_reservation_ids=exclude_reservation_ids
        )

    def _reap_expired_in_txn(
        self, conn: sqlite3.Connection, scope_key: str | None, now_ts: float
    ) -> int:
        return _schema_caps.reap_expired_in_txn(conn, scope_key, now_ts)

    def _sum_active_reserved(self, conn: sqlite3.Connection, scope_key: str, window_id: str) -> Decimal:
        return _schema_caps.sum_active_reserved(conn, scope_key, window_id)

    def _get_window_spend(self, conn: sqlite3.Connection, scope_key: str, window_id: str) -> Decimal:
        return _schema_caps.get_window_spend(conn, scope_key, window_id)

    def _seed_default_scope_caps_in_conn(
        self, conn: sqlite3.Connection, caps: Mapping[str, tuple[float, float | None]]
    ) -> int:
        return _schema_caps.seed_default_scope_caps_in_conn(conn, caps)

    def _should_reconcile_legacy_caps(self) -> bool:
        if self._is_peer_proxy or self._seed_default_caps:
            return False
        if self._reconcile_legacy_caps is not None:
            return bool(self._reconcile_legacy_caps)
        return self._default_cap_usd is None and _config_requests_uncapped_budget(self._db_path)

    def _reconcile_legacy_default_caps_detailed_in_conn(self, conn: sqlite3.Connection) -> list[str]:
        return _schema_caps.reconcile_legacy_default_caps_detailed_in_conn(conn)

    def _reconcile_legacy_default_caps_in_conn(self, conn: sqlite3.Connection) -> int:
        return _schema_caps.reconcile_legacy_default_caps_in_conn(conn)

    def reconcile_legacy_default_caps(self) -> int:
        return self._run_write_txn(self._reconcile_legacy_default_caps_in_conn)

    def reconcile(
        self, *, scope_key: str | None = None, now: float | None = None
    ) -> BudgetReconciliationReceipt:
        if scope_key is not None:
            _validate_non_empty_str("scope_key", scope_key)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> BudgetReconciliationReceipt:
            now_ts = time.time() if fixed_now is None else fixed_now
            uncapped_cfg = self._should_reconcile_legacy_caps()
            purged = self._reconcile_legacy_default_caps_detailed_in_conn(conn) if uncapped_cfg else []
            expired_cnt, orphaned_cnt, released_usd = self._reconcile_reservations_in_txn(
                conn, scope_key, now_ts
            )
            return BudgetReconciliationReceipt(
                db_path=str(self._db_path),
                uncapped_config=uncapped_cfg,
                purged_legacy_caps=len(purged),
                purged_scope_keys=tuple(purged),
                reconciled_expired_reservations=expired_cnt,
                reconciled_orphaned_reservations=orphaned_cnt,
                released_reserved_usd=float(released_usd),
                timestamp=now_ts,
            )

        receipt = self._run_write_txn(_op)
        self._last_reconciliation_receipt = receipt
        return receipt

    def seed_default_scope_caps(
        self, caps: Mapping[str, tuple[float, float | None]] | None = None
    ) -> int:
        target = DEFAULT_JEV_SCOPE_CAPS if caps is None else caps
        return self._run_write_txn(lambda conn: self._seed_default_scope_caps_in_conn(conn, target))

    def list_scope_caps(self) -> dict[str, tuple[float, float | None]]:
        return self._run_read(_schema_caps.list_scope_caps_in_conn)

    def set_cap(self, scope_key: str, cap_usd: float, *, window_seconds: float | None = None) -> None:
        _validate_non_empty_str("scope_key", scope_key)
        cap_str = _format_decimal(_to_decimal("cap_usd", cap_usd))
        win_str = (
            "global"
            if window_seconds is None
            else _format_decimal(
                Decimal(str(_validate_float("window_seconds", window_seconds, allow_zero=False)))
            )
        )
        self._run_write_txn(lambda conn: _schema_caps.set_cap_in_conn(conn, scope_key, cap_str, win_str))

    def set_cap_usd(self, scope_key: str, cap_usd: float, *, window_seconds: float | None = None) -> None:
        self.set_cap(scope_key, cap_usd, window_seconds=window_seconds)

    def reserve(
        self,
        agent_id: str,
        scope_key: str,
        estimated_usd: float,
        lease_ttl_s: float = 60.0,
        *,
        cap_usd: float | None = None,
        now: float | None = None,
        owner_pid: int | None = None,
        conversation_id: str | None = None,
    ) -> ReservationHandle:
        _validate_non_empty_str("agent_id", agent_id)
        _validate_non_empty_str("scope_key", scope_key)
        est = _to_decimal("estimated_usd", estimated_usd)
        ttl = _validate_float("lease_ttl_s", lease_ttl_s, allow_zero=False)
        cap_override = None if cap_usd is None else _to_decimal("cap_usd", cap_usd)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)
        eff_pid, eff_conv_id = _resolve_owner_identity(owner_pid, conversation_id)
        t0 = time.perf_counter()
        handle = self._run_write_txn(
            lambda conn: _txns.reserve_in_txn(
                conn,
                agent_id=agent_id,
                scope_key=scope_key,
                est=est,
                ttl=ttl,
                now_ts=time.time() if fixed_now is None else fixed_now,
                cap_override=cap_override,
                default_cap_usd=self._default_cap_usd,
                window_seconds=self._window_seconds,
                should_reconcile_legacy=self._should_reconcile_legacy_caps(),
                eff_pid=eff_pid,
                eff_conv_id=eff_conv_id,
            )
        )
        self._emit_receipt(
            "reserve",
            True,
            t0,
            scope_key=handle.scope_key,
            reservation_id=handle.reservation_id,
            estimated_usd=handle.estimated_usd,
        )
        return handle

    def reserve_scopes(
        self,
        agent_id: str,
        scope_keys: Sequence[str],
        estimated_usd: float,
        lease_ttl_s: float = 60.0,
        *,
        cap_overrides: Mapping[str, float] | None = None,
        now: float | None = None,
        allow_zero: bool = False,
        owner_pid: int | None = None,
        conversation_id: str | None = None,
    ) -> list[ReservationHandle]:
        _validate_non_empty_str("agent_id", agent_id)
        if not scope_keys:
            raise ValueError("scope_keys must be a non-empty sequence")
        deduped = list(dict.fromkeys(_validate_non_empty_str("scope_key", sk) for sk in scope_keys))
        if estimated_usd is None:
            raise ValueError("estimated_usd must be a finite number")
        est = Decimal(str(_validate_float("estimated_usd", estimated_usd, allow_zero=allow_zero)))
        ttl = _validate_float("lease_ttl_s", lease_ttl_s, allow_zero=False)
        parsed_overrides = {
            sk: _to_decimal(f"cap_overrides[{sk!r}]", cap_val)
            for sk, cap_val in (cap_overrides or {}).items()
        }
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)
        eff_pid, eff_conv_id = _resolve_owner_identity(owner_pid, conversation_id)
        return self._run_write_txn(
            lambda conn: _txns.reserve_scopes_in_txn(
                conn,
                agent_id=agent_id,
                deduped_scopes=deduped,
                est=est,
                ttl=ttl,
                now_ts=time.time() if fixed_now is None else fixed_now,
                parsed_overrides=parsed_overrides,
                default_cap_usd=self._default_cap_usd,
                window_seconds=self._window_seconds,
                should_reconcile_legacy=self._should_reconcile_legacy_caps(),
                eff_pid=eff_pid,
                eff_conv_id=eff_conv_id,
            )
        )

    def _open_peer_ledger(self, peer_path: Path) -> BudgetLedger:
        return BudgetLedger(
            peer_path,
            default_cap_usd=None,
            window_seconds=None,
            busy_timeout_ms=self._busy_timeout_ms,
            max_busy_retries=self._max_busy_retries,
            seed_default_caps=False,
            _is_peer_proxy=True,
        )

    def _lookup_peer_db_for_reservation(
        self, reservation_id: str
    ) -> tuple[Path | None, str | None, list[tuple[Path, str]]]:
        return _peer_routing.lookup_peer_db_for_reservation(
            self._db_path, self._explicit_peer_db_paths, self._busy_timeout_ms, reservation_id
        )

    def _find_peer_db_for_reservation(self, reservation_id: str) -> Path | None:
        return _peer_routing.find_peer_db_for_reservation(
            self._db_path, self._explicit_peer_db_paths, self._busy_timeout_ms, reservation_id
        )

    def _reconcile_missing_commit_in_txn(
        self, conn: sqlite3.Connection, reservation_id: str, actual: Decimal, now_ts: float, reconcile_scope: str
    ) -> CommitReceipt:
        return _txns.reconcile_missing_commit_in_txn(
            conn,
            reservation_id,
            actual,
            now_ts,
            reconcile_scope,
            default_cap_usd=self._default_cap_usd,
            window_seconds=self._window_seconds,
        )

    def _commit_reservation_in_txn(
        self,
        conn: sqlite3.Connection,
        reservation_id: str,
        actual: Decimal,
        now_ts: float,
        *,
        allow_expired: bool,
        allow_missing: bool = True,
        reconcile_missing_scope: str | None = None,
    ) -> CommitReceipt | None:
        return _txns.commit_reservation_in_txn(
            conn,
            reservation_id,
            actual,
            now_ts,
            allow_expired=allow_expired,
            allow_missing=allow_missing,
            reconcile_missing_scope=reconcile_missing_scope,
            default_reconcile_missing_scope=self._reconcile_missing_scope,
            default_cap_usd=self._default_cap_usd,
            window_seconds=self._window_seconds,
        )

    def commit_scopes(
        self,
        handles: Sequence[ReservationHandle | str],
        actual_usd: float,
        *,
        now: float | None = None,
        allow_expired: bool = True,
        allow_missing: bool = True,
        reconcile_missing_scope: str | None = None,
        _search_peers: bool = True,
    ) -> list[CommitReceipt]:
        actual = _to_decimal("actual_usd", actual_usd)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)
        res_ids = [
            h.reservation_id if isinstance(h, ReservationHandle) else _validate_non_empty_str("reservation_id", h)
            for h in handles
        ]
        if not res_ids:
            return []
        eff_scope = (
            _validate_non_empty_str("reconcile_missing_scope", reconcile_missing_scope)
            if reconcile_missing_scope is not None
            else self._reconcile_missing_scope
        )
        t0 = time.perf_counter()
        if _search_peers and allow_missing:
            peer_receipts = _peer_routing.maybe_commit_scopes_on_peer(
                db_path=self._db_path,
                res_ids=res_ids,
                actual_usd=actual_usd,
                now=now,
                allow_missing=allow_missing,
                eff_reconcile_scope=eff_scope,
                run_read=self._run_read,
                lookup_peer=self._lookup_peer_db_for_reservation,
                open_peer_ledger=self._open_peer_ledger,
            )
            if peer_receipts is not None:
                self._emit_receipt(
                    "commit_scopes", True, t0, count=len(peer_receipts), actual_usd=float(actual), reconciled_cross_worktree=True
                )
                return peer_receipts

        def _op(conn: sqlite3.Connection) -> list[CommitReceipt]:
            now_ts = time.time() if fixed_now is None else fixed_now
            self._reconcile_reservations_in_txn(conn, None, now_ts, exclude_reservation_ids=res_ids)
            receipts: list[CommitReceipt] = []
            for rid in res_ids:
                receipt = self._commit_reservation_in_txn(
                    conn, rid, actual, now_ts, allow_expired=allow_expired, allow_missing=allow_missing, reconcile_missing_scope=eff_scope
                )
                if receipt is None:
                    raise ReservationStateError(f"Cannot commit expired reservation {rid!r}")
                receipts.append(receipt)
            return receipts

        receipts = self._run_write_txn(_op)
        self._emit_receipt(
            "commit_scopes",
            any(r.scope_key != "missing" for r in receipts),
            t0,
            count=len(receipts),
            actual_usd=float(actual),
            reconciled_cross_worktree=False,
        )
        return receipts

    def rollback_scopes(
        self,
        handles: Sequence[ReservationHandle | str],
        reason: str = "",
        *,
        allow_missing: bool = True,
        _search_peers: bool = True,
    ) -> int:
        res_ids = [
            h.reservation_id if isinstance(h, ReservationHandle) else _validate_non_empty_str("reservation_id", h)
            for h in handles
        ]
        if not res_ids:
            return 0
        t0 = time.perf_counter()
        if _search_peers and allow_missing:
            peer_rolled = _peer_routing.maybe_rollback_scopes_on_peer(
                res_ids=res_ids,
                reason=reason,
                run_read=self._run_read,
                lookup_peer=self._lookup_peer_db_for_reservation,
                open_peer_ledger=self._open_peer_ledger,
            )
            if peer_rolled is not None:
                self._emit_receipt("rollback_scopes", peer_rolled > 0, t0, rolled_count=peer_rolled, reconciled_cross_worktree=True)
                return peer_rolled
        rolled_total = self._run_write_txn(
            lambda conn: _txns.rollback_scopes_in_txn(conn, res_ids, reason, time.time(), allow_missing=allow_missing)
        )
        self._emit_receipt("rollback_scopes", rolled_total > 0, t0, rolled_count=rolled_total, reconciled_cross_worktree=False)
        return rolled_total

    def commit(
        self,
        reservation_id: str,
        actual_usd: float,
        *,
        now: float | None = None,
        allow_expired: bool = True,
        allow_missing: bool = True,
        reconcile_missing_scope: str | None = None,
        _search_peers: bool = True,
    ) -> CommitReceipt:
        _validate_non_empty_str("reservation_id", reservation_id)
        actual = _to_decimal("actual_usd", actual_usd)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)
        eff_scope = (
            _validate_non_empty_str("reconcile_missing_scope", reconcile_missing_scope)
            if reconcile_missing_scope is not None
            else self._reconcile_missing_scope
        )
        t0 = time.perf_counter()
        if _search_peers and allow_missing:
            peer_receipt = _peer_routing.maybe_commit_on_peer(
                reservation_id=reservation_id,
                actual_usd=actual_usd,
                now=now,
                allow_missing=allow_missing,
                eff_reconcile_scope=eff_scope,
                run_read=self._run_read,
                lookup_peer=self._lookup_peer_db_for_reservation,
                open_peer_ledger=self._open_peer_ledger,
            )
            if peer_receipt is not None:
                self._emit_receipt(
                    "commit", True, t0, reservation_id=reservation_id, scope_key=peer_receipt.scope_key, actual_usd=peer_receipt.actual_usd, reconciled_cross_worktree=True
                )
                return peer_receipt

        def _op(conn: sqlite3.Connection) -> CommitReceipt | None:
            now_ts = time.time() if fixed_now is None else fixed_now
            self._reconcile_reservations_in_txn(conn, None, now_ts, exclude_reservation_ids=(reservation_id,))
            return self._commit_reservation_in_txn(
                conn, reservation_id, actual, now_ts, allow_expired=allow_expired, allow_missing=allow_missing, reconcile_missing_scope=eff_scope
            )

        result = self._run_write_txn(_op)
        if result is None:
            raise ReservationStateError(f"Cannot commit expired reservation {reservation_id!r}")
        self._emit_receipt(
            "commit", result.scope_key != "missing", t0, reservation_id=reservation_id, scope_key=result.scope_key, actual_usd=result.actual_usd, reconciled_cross_worktree=False
        )
        return result

    def settle_reservation(
        self, reservation_id: str, actual_usd: float, *, now: float | None = None, allow_expired: bool = True
    ) -> CommitReceipt:
        return self.commit(reservation_id, actual_usd, now=now, allow_expired=allow_expired)

    def settle_expired(self, reservation_id: str, actual_usd: float, *, now: float | None = None) -> CommitReceipt:
        return self.commit(reservation_id, actual_usd, now=now, allow_expired=True)

    def rollback(
        self, reservation_id: str, reason: str = "", *, allow_missing: bool = True, _search_peers: bool = True
    ) -> bool:
        _validate_non_empty_str("reservation_id", reservation_id)
        t0 = time.perf_counter()
        rolled, missing_locally = self._run_write_txn(
            lambda conn: _txns.rollback_in_txn(conn, reservation_id, reason, time.time(), allow_missing=allow_missing)
        )
        reconciled_peer = False
        if missing_locally and _search_peers and allow_missing:
            peer_path = self._find_peer_db_for_reservation(reservation_id)
            if peer_path is not None:
                reconciled_peer = True
                with self._open_peer_ledger(peer_path) as peer_ledger:
                    rolled = peer_ledger.rollback(reservation_id, reason=reason, allow_missing=True, _search_peers=False)
        self._emit_receipt("rollback", rolled, t0, reservation_id=reservation_id, rolled_back=rolled, reconciled_cross_worktree=reconciled_peer)
        return rolled

    def release_or_expire(self, reservation_id: str, reason: str = "", *, _search_peers: bool = True) -> bool:
        if not isinstance(reservation_id, str) or not reservation_id.strip():
            return False
        t0 = time.perf_counter()
        released, missing_locally = self._run_write_txn(
            lambda conn: _txns.release_or_expire_in_txn(conn, reservation_id, reason, time.time())
        )
        reconciled_peer = False
        if missing_locally and _search_peers:
            peer_path = self._find_peer_db_for_reservation(reservation_id)
            if peer_path is not None:
                reconciled_peer = True
                with self._open_peer_ledger(peer_path) as peer_ledger:
                    released = peer_ledger.release_or_expire(reservation_id, reason=reason, _search_peers=False)
        self._emit_receipt("release_or_expire", released, t0, reservation_id=reservation_id, released=released, reconciled_cross_worktree=reconciled_peer)
        return released

    def reap_expired(self, scope_key: str | None = None, *, now: float | None = None) -> int:
        if scope_key is not None:
            _validate_non_empty_str("scope_key", scope_key)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)
        return self._run_write_txn(
            lambda conn: self._reap_expired_in_txn(conn, scope_key, time.time() if fixed_now is None else fixed_now)
        )

    def current_spend(self, scope_key: str, *, include_all_windows: bool = False, now: float | None = None) -> float:
        _validate_non_empty_str("scope_key", scope_key)
        now_ts = time.time() if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> float:
            if include_all_windows:
                rows = conn.execute("SELECT spent_usd FROM window_spend WHERE scope_key = ?", (scope_key,)).fetchall()
                return float(sum((Decimal(row["spent_usd"]) for row in rows), _ZERO))
            _, eff_win = self._resolve_scope_config(conn, scope_key)
            return float(self._get_window_spend(conn, scope_key, _window_id_for(now_ts, eff_win)))

        return self._run_read(_op)

    def active_reserved(self, scope_key: str, *, now: float | None = None) -> float:
        _validate_non_empty_str("scope_key", scope_key)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> float:
            now_ts = time.time() if fixed_now is None else fixed_now
            self._reap_expired_in_txn(conn, scope_key, now_ts)
            _, eff_win = self._resolve_scope_config(conn, scope_key)
            return float(self._sum_active_reserved(conn, scope_key, _window_id_for(now_ts, eff_win)))

        return self._run_write_txn(_op)

    def snapshot(self, scope_key: str, *, cap_usd: float | None = None, now: float | None = None) -> BudgetSnapshot:
        _validate_non_empty_str("scope_key", scope_key)
        cap_override = None if cap_usd is None else _to_decimal("cap_usd", cap_usd)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)
        return self._run_write_txn(
            lambda conn: _txns.snapshot_in_txn(
                conn,
                scope_key=scope_key,
                now_ts=time.time() if fixed_now is None else fixed_now,
                cap_override=cap_override,
                default_cap_usd=self._default_cap_usd,
                window_seconds=self._window_seconds,
                should_reconcile_legacy=self._should_reconcile_legacy_caps(),
            )
        )

    @contextmanager
    def sync_lease(
        self, agent_id: str, scope_key: str, estimated_usd: float, lease_ttl_s: float = 60.0, *, cap_usd: float | None = None
    ) -> Iterator[LeaseContext]:
        with _lease_ctx.sync_lease_context(self, agent_id, scope_key, estimated_usd, lease_ttl_s, cap_usd=cap_usd) as ctx:
            yield ctx

    @asynccontextmanager
    async def lease(
        self, agent_id: str, scope_key: str, estimated_usd: float, lease_ttl_s: float = 60.0, *, cap_usd: float | None = None
    ) -> AsyncIterator[LeaseContext]:
        async with _lease_ctx.async_lease_context(self, agent_id, scope_key, estimated_usd, lease_ttl_s, cap_usd=cap_usd) as ctx:
            yield ctx

    def aggregate_burn_rate(
        self,
        events: Sequence[Mapping[str, Any]],
        *,
        now_ts: float | None = None,
        burn_rate_window_seconds: float = 300.0,
        burn_rate_alert_usd_per_hour: float = 10.0,
        burn_rate_spike_multiplier: float = 3.0,
        baseline_usd_per_hour: float = 0.0,
        force_python: bool = False,
    ) -> dict[str, Any]:
        return aggregate_token_cost_and_burn_rate(
            events,
            now_ts=now_ts,
            burn_rate_window_seconds=burn_rate_window_seconds,
            burn_rate_alert_usd_per_hour=burn_rate_alert_usd_per_hour,
            burn_rate_spike_multiplier=burn_rate_spike_multiplier,
            baseline_usd_per_hour=baseline_usd_per_hour,
            force_python=force_python,
        )

    def close(self) -> None:
        with self._conns_lock:
            self._closed = True
            conns = list(self._conns)
            self._conns.clear()
            self._memory_conn = None
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        if hasattr(self._local, "conn"):
            delattr(self._local, "conn")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def reconcile_budget_ledger(
    ledger: BudgetLedger, *, scope_key: str | None = None, now: float | None = None
) -> BudgetReconciliationReceipt:
    return ledger.reconcile(scope_key=scope_key, now=now)


def settle_reservation(
    ledger: BudgetLedger, reservation_id: str, actual_usd: float, *, now: float | None = None, allow_expired: bool = True
) -> CommitReceipt:
    return ledger.settle_reservation(reservation_id, actual_usd, now=now, allow_expired=allow_expired)


def settle_expired(
    ledger: BudgetLedger, reservation_id: str, actual_usd: float, *, now: float | None = None
) -> CommitReceipt:
    return ledger.settle_expired(reservation_id, actual_usd, now=now)


def aggregate_token_cost_and_burn_rate(
    events: Sequence[Mapping[str, Any]],
    *,
    now_ts: float | None = None,
    burn_rate_window_seconds: float = 300.0,
    burn_rate_alert_usd_per_hour: float = 10.0,
    burn_rate_spike_multiplier: float = 3.0,
    baseline_usd_per_hour: float = 0.0,
    force_python: bool = False,
) -> dict[str, Any]:
    return _rollup_cell.aggregate_token_cost_and_burn_rate(
        events,
        now_ts=now_ts,
        burn_rate_window_seconds=burn_rate_window_seconds,
        burn_rate_alert_usd_per_hour=burn_rate_alert_usd_per_hour,
        burn_rate_spike_multiplier=burn_rate_spike_multiplier,
        baseline_usd_per_hour=baseline_usd_per_hour,
        force_python=force_python,
        s0_binary_finder=_find_budget_ledger_s0_binary,
        subprocess_runner=subprocess.run,
    )


def rollup_settlement_events(
    events: Sequence[Mapping[str, Any]], *, source: str = "events", fail_closed: bool = False
) -> SettlementRollupReport:
    return _settlement_rollup.rollup_settlement_events(events, source=source, fail_closed=fail_closed)


def rollup_settlement_sqlite(
    db_path: str | Path, *, table: str = "reservations", fail_closed: bool = False
) -> SettlementRollupReport:
    return _settlement_rollup.rollup_settlement_sqlite(db_path, table=table, fail_closed=fail_closed)


def settlement_rollup_to_dict(report: SettlementRollupReport) -> dict[str, Any]:
    return _settlement_rollup.settlement_rollup_to_dict(report)


def format_settlement_rollup_markdown(report: SettlementRollupReport) -> str:
    return _settlement_rollup.format_settlement_rollup_markdown(report)


def evaluate_runaway_loop_breaker(
    events: Sequence[ShiftSpendEvent],
    *,
    repeat_streak_threshold: int = 3,
    velocity_ratio_threshold: float = 3.0,
    z_score_threshold: float = 3.0,
    baseline_window_size: int | None = None,
    evaluated_at_utc: str | None = None,
) -> BreakerDecision:
    return _loop_breaker.evaluate_runaway_loop_breaker(
        events,
        repeat_streak_threshold=repeat_streak_threshold,
        velocity_ratio_threshold=velocity_ratio_threshold,
        z_score_threshold=z_score_threshold,
        baseline_window_size=baseline_window_size,
        evaluated_at_utc=evaluated_at_utc,
    )
