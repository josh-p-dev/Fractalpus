from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, closing, contextmanager
import ctypes
from dataclasses import dataclass
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import subprocess
import threading
import time
from typing import Any, TypeVar
import uuid

_T = TypeVar("_T")

_BUSY_ERROR_CODES = frozenset({5, 6, 14, 261, 262, 517, 773})
_ZERO = Decimal("0")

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
OPENROUTER_DEEPSEEK_V41_1214_MODEL: str = "deepseek/deepseek-v4.1-flash-1214"
OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL: str = "deepseek/deepseek-v4.1-flash-1214"
OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL: str = "deepseek/deepseek-v4.1-flash-1214:batch"
OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL: str = "deepseek/deepseek-v4.1-flash-1214:tee"
OPENROUTER_DEEPSEEK_V41_1214_ALIAS: str = "~deepseek/deepseek-flash-latest"
OPENROUTER_DEEPSEEK_V41_1214_CONTEXT_WINDOW: int = 1048576
OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M: float = 0.02
OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M: float = 0.10
OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M: float = 0.022
OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M: float = 0.128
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
UNCAPPED_HIGH_WATERMARK_USD: float = 100000.0
_UNCAPPED_BUDGET_TOKENS = frozenset({
    "",
    "unlimited",
    "none",
    "null",
    "uncapped",
    "inf",
    "infinity",
})


def _is_uncapped_budget_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in _UNCAPPED_BUDGET_TOKENS:
            return True
        try:
            num = float(cleaned)
        except ValueError:
            return False
        return math.isfinite(num) and num >= UNCAPPED_HIGH_WATERMARK_USD
    if isinstance(value, (int, float)):
        num = float(value)
        return math.isfinite(num) and num >= UNCAPPED_HIGH_WATERMARK_USD
    return False


def _extract_config_budget_values(data: Mapping[str, Any]) -> list[Any]:
    """Collect configured budget values from a parsed Fractalpus config mapping."""
    values: list[Any] = []
    for key in ("daily_budget_usd", "budget_usd", "cap_usd"):
        if key in data:
            values.append(data.get(key))
    budget_cfg = data.get("budget")
    if isinstance(budget_cfg, Mapping):
        for key in ("daily_budget_usd", "budget_usd", "cap_usd"):
            if key in budget_cfg:
                values.append(budget_cfg.get(key))
    embedded = data.get("embedded_llm")
    if isinstance(embedded, Mapping) and "daily_budget_usd" in embedded:
        values.append(embedded.get("daily_budget_usd"))
    jev_cfg = data.get("jev")
    if isinstance(jev_cfg, Mapping) and "daily_budget_usd" in jev_cfg:
        values.append(jev_cfg.get("daily_budget_usd"))
    return values


def _config_requests_uncapped_budget(db_path: Path) -> bool:
    """Return True unless repo config explicitly sets a low numeric budget cap."""
    try:
        resolved_db = db_path.expanduser().resolve()
    except OSError:
        resolved_db = db_path
    if resolved_db.parent.name == ".ops":
        repo_root = resolved_db.parent.parent
    else:
        repo_root = resolved_db.parent
    cfg_paths = (
        repo_root / ".ops" / "fractalpus.local.json",
        repo_root / ".ops" / "fractalpus.json",
        repo_root / "fractalpus.config.json",
    )
    for cfg_path in cfg_paths:
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, Mapping):
            continue
        values = _extract_config_budget_values(data)
        if values:
            return all(_is_uncapped_budget_value(v) for v in values)
    return True


def estimate_openrouter_cost_usd(
    input_tokens: int | None,
    output_tokens: int | None = 0,
    *,
    model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    cache_hit: bool = False,
) -> float | None:
    """Estimate OpenRouter embedded LLM cost (default DeepSeek V4.1-1214 pricing)."""
    if cache_hit:
        return 0.0
    if input_tokens is None and output_tokens is None:
        return None
    in_tok = 0 if input_tokens is None else _validate_int_non_negative("input_tokens", input_tokens)
    out_tok = 0 if output_tokens is None else _validate_int_non_negative("output_tokens", output_tokens)
    is_batch = isinstance(model, str) and model.endswith(":batch")
    in_rate = (
        OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M
        if is_batch
        else OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M
    )
    out_rate = (
        OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M
        if is_batch
        else OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M
    )
    cost = (
        Decimal(in_tok) * Decimal(str(in_rate)) / Decimal("1000000")
        + Decimal(out_tok) * Decimal(str(out_rate)) / Decimal("1000000")
    )
    return round(float(cost), 10)


def estimate_hosted_jev_cost_usd(
    input_tokens: int | None,
    output_tokens: int | None = 0,
    *,
    cache_hit: bool = False,
) -> float | None:
    """Estimate hosted jev-1.16.0 cost under TypeSafe Std 2027 pricing."""
    if cache_hit:
        return 0.0
    if input_tokens is None and output_tokens is None:
        return None
    in_tok = 0 if input_tokens is None else _validate_int_non_negative("input_tokens", input_tokens)
    out_tok = 0 if output_tokens is None else _validate_int_non_negative("output_tokens", output_tokens)
    cost = (
        Decimal(in_tok) * Decimal(str(TYPESAFE_STD_2027_INPUT_USD_PER_1M)) / Decimal("1000000")
        + Decimal(out_tok) * Decimal(str(TYPESAFE_STD_2027_OUTPUT_USD_PER_1M)) / Decimal("1000000")
    )
    return round(float(cost), 10)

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


class LeaseContext:
    """Context object yielded by BudgetLedger.lease() and BudgetLedger.sync_lease()."""

    def __init__(self, ledger: BudgetLedger, handle: ReservationHandle) -> None:
        self._ledger = ledger
        self._handle = handle
        self._committed = False
        self._rolled_back = False

    @property
    def handle(self) -> ReservationHandle:
        return self._handle

    @property
    def reservation_id(self) -> str:
        return self._handle.reservation_id

    def commit(self, actual_usd: float, *, allow_expired: bool = True) -> CommitReceipt:
        receipt = self._ledger.commit(
            self._handle.reservation_id,
            actual_usd,
            allow_expired=allow_expired,
        )
        self._committed = True
        return receipt

    def rollback(self, reason: str = "") -> bool:
        rolled_back = self._ledger.rollback(self._handle.reservation_id, reason=reason)
        self._rolled_back = True
        return rolled_back


def _is_busy_error(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg or "unable to open" in msg:
        return True
    code = getattr(exc, "sqlite_errorcode", None)
    return code in _BUSY_ERROR_CODES


def _is_pid_alive(pid: int) -> bool:
    """Return True if an OS process with ``pid`` is alive (fail-safe on permission errors)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        process_query_limited_info = 0x1000
        still_active = 259
        error_access_denied = 5
        error_invalid_parameter = 87
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(process_query_limited_info, False, int(pid))
            if handle:
                try:
                    exit_code = ctypes.c_ulong()
                    if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                        return int(exit_code.value) == still_active
                    return True
                finally:
                    kernel32.CloseHandle(handle)
            err = ctypes.get_last_error()
            if err == error_access_denied:
                return True
            if err == error_invalid_parameter:
                return False
            return True
        except OSError:
            return True
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _backoff_sleep(attempt: int) -> None:
    base = min(0.25, 0.002 * (1.35 ** min(attempt, 20)))
    time.sleep(random.uniform(0.5 * base, 1.5 * base))


def _validate_non_empty_str(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _validate_float(name: str, value: float, *, allow_zero: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite number")
    if allow_zero:
        if fval < 0.0:
            raise ValueError(f"{name} must be >= 0")
    else:
        if fval <= 0.0:
            raise ValueError(f"{name} must be > 0")
    return fval


def _validate_int_non_negative(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _to_decimal(name: str, value: float) -> Decimal:
    fval = _validate_float(name, value, allow_zero=True)
    return Decimal(str(fval))


def _format_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _window_id_for(now_ts: float, window_seconds: Decimal | None) -> str:
    if window_seconds is None:
        return "global"
    return f"w:{int(now_ts // float(window_seconds))}"


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        if "no transaction is active" not in str(exc).lower():
            raise


def _parse_gitdir_pointer(git_file: Path) -> Path | None:
    """Read a git worktree ``.git`` file's ``gitdir:`` target without spawning git."""
    try:
        raw = git_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("gitdir:"):
            target = stripped[len("gitdir:") :].strip()
            if not target:
                return None
            p = Path(target)
            return p.resolve() if p.is_absolute() else (git_file.parent / p).resolve()
    return None


def _resolve_primary_git_common_dir(repo_root: Path) -> Path | None:
    """Resolve the shared ``.git`` directory for either a primary repo or a linked worktree."""
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if dot_git.is_file():
        gitdir = _parse_gitdir_pointer(dot_git)
        if gitdir is None:
            return None
        commondir_file = gitdir / "commondir"
        if commondir_file.is_file():
            try:
                rel = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                rel = ""
            if rel:
                p = Path(rel)
                resolved = p.resolve() if p.is_absolute() else (gitdir / p).resolve()
                if resolved.is_dir():
                    return resolved
        if gitdir.parent.name == "worktrees" and gitdir.parent.parent.is_dir():
            return gitdir.parent.parent.resolve()
    return None


def resolve_canonical_budget_db_path(db_path: Path | str) -> Path:
    """Resolve a worktree ``.ops/budget_ledger.db`` path to the canonical primary repo DB."""
    raw = str(db_path)
    if raw == ":memory:" or raw.startswith("file::memory:"):
        return Path(db_path)
    p = Path(db_path)
    if p.name != "budget_ledger.db" or p.parent.name != ".ops":
        return p
    env_primary_ops = os.environ.get("FRACTALPUS_PRIMARY_OPS_DIR", "").strip()
    if env_primary_ops:
        return Path(env_primary_ops).expanduser() / p.name
    try:
        resolved = p.expanduser().resolve()
    except OSError:
        resolved = p
    if resolved.parent.name == ".ops":
        common_git = _resolve_primary_git_common_dir(resolved.parent.parent)
        if common_git is not None and common_git.name == ".git":
            return common_git.parent / ".ops" / p.name
    return p


def _discover_peer_ledger_db_paths(
    db_path: Path,
    explicit_peers: Sequence[Path | str] = (),
) -> list[Path]:
    """Discover existing canonical primary and sibling worktree budget_ledger DBs (zero subprocesses)."""
    try:
        self_resolved = db_path.expanduser().resolve()
    except OSError:
        self_resolved = db_path
    db_name = db_path.name
    candidates: list[Path] = []
    seen: set[str] = {str(self_resolved).lower()}

    def _add_candidate(path: Path) -> None:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            return
        key = str(resolved).lower()
        if key in seen:
            return
        if resolved.is_file():
            seen.add(key)
            candidates.append(resolved)

    for peer in explicit_peers:
        _add_candidate(Path(peer))

    env_primary_ops = os.environ.get("FRACTALPUS_PRIMARY_OPS_DIR", "").strip()
    if env_primary_ops:
        _add_candidate(Path(env_primary_ops) / db_name)

    if self_resolved.parent.name == ".ops":
        repo_root = self_resolved.parent.parent
        common_git = _resolve_primary_git_common_dir(repo_root)
        if common_git is not None and common_git.name == ".git":
            primary_repo = common_git.parent
            _add_candidate(primary_repo / ".ops" / db_name)
            wt_meta_dir = common_git / "worktrees"
            if wt_meta_dir.is_dir():
                try:
                    entries = sorted(wt_meta_dir.iterdir(), key=lambda p: p.name)
                except OSError:
                    entries = []
                for wt_entry in entries:
                    gitdir_file = wt_entry / "gitdir"
                    if not gitdir_file.is_file():
                        continue
                    try:
                        raw_wt_git = gitdir_file.read_text(encoding="utf-8", errors="ignore").strip()
                    except OSError:
                        continue
                    if not raw_wt_git:
                        continue
                    wt_git_path = Path(raw_wt_git)
                    if not wt_git_path.is_absolute():
                        wt_git_path = (wt_entry / wt_git_path).resolve()
                    wt_root = wt_git_path.parent if wt_git_path.name == ".git" else wt_git_path
                    _add_candidate(wt_root / ".ops" / db_name)

    return candidates


def _emit_budget_capability_receipt(
    db_path: Path,
    *,
    action: str,
    effective: bool,
    detail: Mapping[str, Any],
) -> None:
    """Emit canonical live_execution capability ledger events for budget_ledger (fail-open)."""
    try:
        resolved_db = db_path.expanduser().resolve()
    except OSError:
        resolved_db = db_path
    if resolved_db.parent.name != ".ops":
        return
    repo_root = resolved_db.parent.parent
    if not (repo_root / ".ops").is_dir():
        return
    try:
        from fractalpus.capability_discovery import record_capability_event

        exec_id = f"budget_{uuid.uuid4().hex[:16]}"
        payload = {"organ": "budget_ledger", "action": action, **dict(detail)}
        inv = record_capability_event(
            repo_root,
            stage="invoked",
            capability_id="organ:budget_ledger",
            execution_id=exec_id,
            provenance="live_execution",
            detail=payload,
        )
        if effective:
            parent_id = inv.get("event_id") if isinstance(inv, Mapping) else None
            record_capability_event(
                repo_root,
                stage="effective",
                capability_id="organ:budget_ledger",
                execution_id=exec_id,
                parent_event_id=parent_id,
                provenance="live_execution",
                detail=payload,
            )
    except Exception:
        return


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
        self._explicit_peer_db_paths: tuple[Path, ...] = tuple(
            Path(p) for p in (peer_db_paths or ())
        )
        self._reconcile_missing_scope: str | None = (
            _validate_non_empty_str("reconcile_missing_scope", reconcile_missing_scope)
            if reconcile_missing_scope is not None
            else None
        )
        self._is_peer_proxy = bool(_is_peer_proxy)

        self._default_cap_usd: Decimal | None = (
            None
            if default_cap_usd is None
            else _to_decimal("default_cap_usd", default_cap_usd)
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
        """Return the most recent boot or explicit reconciliation receipt."""
        return self._last_reconciliation_receipt

    def _open_connection(self) -> sqlite3.Connection:
        with self._conns_lock:
            if self._closed:
                raise BudgetLedgerError("BudgetLedger is closed")
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=self._busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms};")
        except sqlite3.OperationalError:
            pass
        return conn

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

    def _ensure_reservations_schema_migrations(self, conn: sqlite3.Connection) -> None:
        cols = {
            str(row["name"]).lower()
            for row in conn.execute("PRAGMA table_info(reservations)").fetchall()
        }
        if "owner_pid" not in cols:
            conn.execute("ALTER TABLE reservations ADD COLUMN owner_pid INTEGER")
        if "conversation_id" not in cols:
            conn.execute("ALTER TABLE reservations ADD COLUMN conversation_id TEXT")

    def _init_db(self) -> None:
        for attempt in range(self._max_busy_retries + 1):
            try:
                with self._connection_scope() as conn:
                    conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms};")
                    if not self._is_memory:
                        try:
                            conn.execute("PRAGMA journal_mode=WAL;")
                            conn.execute("PRAGMA synchronous=NORMAL;")
                        except sqlite3.OperationalError as wal_exc:
                            if _is_busy_error(wal_exc):
                                raise
                            # Fallback safely on read-only or ephemeral filesystems
                    for stmt in _SCHEMA_SQL:
                        conn.execute(stmt)
                    self._ensure_reservations_schema_migrations(conn)

                    in_txn = False
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        in_txn = True
                        now_ts = time.time()
                        purged_keys: list[str] = []
                        expired_cnt = 0
                        orphaned_cnt = 0
                        released_usd = _ZERO
                        uncapped_cfg = self._should_reconcile_legacy_caps()

                        if self._seed_default_caps:
                            self._seed_default_scope_caps_in_conn(conn, DEFAULT_JEV_SCOPE_CAPS)
                            self._seed_default_scope_caps_in_conn(
                                conn, DEFAULT_EMBEDDED_LLM_SCOPE_CAPS
                            )
                        elif uncapped_cfg:
                            purged_keys = self._reconcile_legacy_default_caps_detailed_in_conn(
                                conn
                            )

                        if not self._is_peer_proxy:
                            (
                                expired_cnt,
                                orphaned_cnt,
                                released_usd,
                            ) = self._reconcile_reservations_in_txn(conn, None, now_ts)

                        if self._is_peer_proxy:
                            meta_rows = conn.execute(
                                "SELECT key, value FROM ledger_meta "
                                "WHERE key IN ('default_cap_usd', 'window_seconds')"
                            ).fetchall()
                            for mrow in meta_rows:
                                if mrow["key"] == "default_cap_usd":
                                    self._default_cap_usd = Decimal(mrow["value"])
                                elif mrow["key"] == "window_seconds":
                                    self._window_seconds = Decimal(mrow["value"])
                        else:
                            if self._default_cap_usd is not None:
                                conn.execute(
                                    """
                                    INSERT INTO ledger_meta (key, value)
                                    VALUES ('default_cap_usd', ?)
                                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                                    """,
                                    (_format_decimal(self._default_cap_usd),),
                                )
                            if self._window_seconds is not None:
                                conn.execute(
                                    """
                                    INSERT INTO ledger_meta (key, value)
                                    VALUES ('window_seconds', ?)
                                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                                    """,
                                    (_format_decimal(self._window_seconds),),
                                )
                        conn.execute("COMMIT")
                        in_txn = False
                        self._last_reconciliation_receipt = BudgetReconciliationReceipt(
                            db_path=str(self._db_path),
                            uncapped_config=uncapped_cfg,
                            purged_legacy_caps=len(purged_keys),
                            purged_scope_keys=tuple(purged_keys),
                            reconciled_expired_reservations=expired_cnt,
                            reconciled_orphaned_reservations=orphaned_cnt,
                            released_reserved_usd=float(released_usd),
                            timestamp=now_ts,
                        )
                    except BaseException:
                        if in_txn:
                            _rollback_quietly(conn)
                        raise
                return
            except (sqlite3.OperationalError, PermissionError) as exc:
                if _is_busy_error(exc) and attempt < self._max_busy_retries:
                    _backoff_sleep(attempt)
                    continue
                raise

    def _run_write_txn(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        for attempt in range(self._max_busy_retries + 1):
            try:
                with self._connection_scope() as conn:
                    in_txn = False
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        in_txn = True
                        result = fn(conn)
                        conn.execute("COMMIT")
                        return result
                    except BaseException:
                        if in_txn:
                            _rollback_quietly(conn)
                        raise
            except (sqlite3.OperationalError, PermissionError) as exc:
                if _is_busy_error(exc) and attempt < self._max_busy_retries:
                    _backoff_sleep(attempt)
                    continue
                raise
        raise RuntimeError("Unreachable retry exhaustion")

    def _run_read(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        for attempt in range(self._max_busy_retries + 1):
            try:
                with self._connection_scope() as conn:
                    return fn(conn)
            except (sqlite3.OperationalError, PermissionError) as exc:
                if _is_busy_error(exc) and attempt < self._max_busy_retries:
                    _backoff_sleep(attempt)
                    continue
                raise
        raise RuntimeError("Unreachable retry exhaustion")

    def _resolve_scope_config(
        self,
        conn: sqlite3.Connection,
        scope_key: str,
        cap_override: Decimal | None = None,
    ) -> tuple[Decimal | None, Decimal | None]:
        row = conn.execute(
            "SELECT cap_usd, window_seconds FROM scope_caps WHERE scope_key = ?",
            (scope_key,),
        ).fetchone()
        cap: Decimal | None
        win: Decimal | None
        if row is not None:
            cap = Decimal(row["cap_usd"])
            if cap_override is not None:
                cap = min(cap, cap_override)
            raw_win = row["window_seconds"]
            if raw_win is None or raw_win == "global":
                win = None
            else:
                win = Decimal(raw_win)
        else:
            cap = self._default_cap_usd if cap_override is None else cap_override
            win = self._window_seconds
        return cap, win

    def _reconcile_reservations_in_txn(
        self,
        conn: sqlite3.Connection,
        scope_key: str | None,
        now_ts: float,
        *,
        exclude_reservation_ids: Sequence[str] = (),
    ) -> tuple[int, int, Decimal]:
        """Reconcile stale TTL-expired and dead-PID orphaned RESERVED rows atomically."""
        excluded = set(exclude_reservation_ids)
        released = _ZERO

        if scope_key is None:
            expired_rows = conn.execute(
                """
                SELECT reservation_id, estimated_usd
                FROM reservations
                WHERE state = 'RESERVED' AND expires_at <= ?
                """,
                (now_ts,),
            ).fetchall()
        else:
            expired_rows = conn.execute(
                """
                SELECT reservation_id, estimated_usd
                FROM reservations
                WHERE scope_key = ? AND state = 'RESERVED' AND expires_at <= ?
                """,
                (scope_key, now_ts),
            ).fetchall()

        expired_count = 0
        for row in expired_rows:
            rid = str(row["reservation_id"])
            if rid in excluded:
                continue
            cur = conn.execute(
                """
                UPDATE reservations
                SET state = 'EXPIRED',
                    expired_at = ?,
                    rollback_reason = COALESCE(rollback_reason, 'stale_ttl_reconciled')
                WHERE reservation_id = ? AND state = 'RESERVED'
                """,
                (now_ts, rid),
            )
            if cur.rowcount == 1:
                expired_count += 1
                released += Decimal(row["estimated_usd"])

        if scope_key is None:
            pid_rows = conn.execute(
                """
                SELECT reservation_id, estimated_usd, owner_pid
                FROM reservations
                WHERE state = 'RESERVED' AND owner_pid IS NOT NULL
                  AND (conversation_id IS NULL OR TRIM(conversation_id) = '')
                """
            ).fetchall()
        else:
            pid_rows = conn.execute(
                """
                SELECT reservation_id, estimated_usd, owner_pid
                FROM reservations
                WHERE scope_key = ? AND state = 'RESERVED' AND owner_pid IS NOT NULL
                  AND (conversation_id IS NULL OR TRIM(conversation_id) = '')
                """,
                (scope_key,),
            ).fetchall()

        orphaned_count = 0
        pid_alive_cache: dict[int, bool] = {}
        for row in pid_rows:
            rid = str(row["reservation_id"])
            if rid in excluded:
                continue
            raw_pid = row["owner_pid"]
            try:
                owner_pid = int(raw_pid)
            except (TypeError, ValueError):
                continue
            alive = pid_alive_cache.get(owner_pid)
            if alive is None:
                alive = _is_pid_alive(owner_pid)
                pid_alive_cache[owner_pid] = alive
            if not alive:
                cur = conn.execute(
                    """
                    UPDATE reservations
                    SET state = 'EXPIRED',
                        expired_at = ?,
                        rollback_reason = COALESCE(rollback_reason, 'orphaned_dead_pid')
                    WHERE reservation_id = ? AND state = 'RESERVED'
                    """,
                    (now_ts, rid),
                )
                if cur.rowcount == 1:
                    orphaned_count += 1
                    released += Decimal(row["estimated_usd"])

        return expired_count, orphaned_count, released

    def _reap_expired_in_txn(
        self,
        conn: sqlite3.Connection,
        scope_key: str | None,
        now_ts: float,
    ) -> int:
        expired_cnt, orphaned_cnt, _ = self._reconcile_reservations_in_txn(
            conn, scope_key, now_ts
        )
        return expired_cnt + orphaned_cnt

    def _sum_active_reserved(
        self,
        conn: sqlite3.Connection,
        scope_key: str,
        window_id: str,
    ) -> Decimal:
        rows = conn.execute(
            """
            SELECT estimated_usd
            FROM reservations
            WHERE scope_key = ? AND window_id = ? AND state = 'RESERVED'
            """,
            (scope_key, window_id),
        ).fetchall()
        total = _ZERO
        for row in rows:
            total += Decimal(row["estimated_usd"])
        return total

    def _get_window_spend(
        self,
        conn: sqlite3.Connection,
        scope_key: str,
        window_id: str,
    ) -> Decimal:
        row = conn.execute(
            """
            SELECT spent_usd
            FROM window_spend
            WHERE scope_key = ? AND window_id = ?
            """,
            (scope_key, window_id),
        ).fetchone()
        if row is None:
            return _ZERO
        return Decimal(row["spent_usd"])

    def _seed_default_scope_caps_in_conn(
        self,
        conn: sqlite3.Connection,
        caps: Mapping[str, tuple[float, float | None]],
    ) -> int:
        inserted = 0
        for scope_key, (cap_usd, window_seconds) in caps.items():
            _validate_non_empty_str("scope_key", scope_key)
            cap = _to_decimal("cap_usd", cap_usd)
            win_str = "global"
            if window_seconds is not None:
                win = Decimal(str(_validate_float("window_seconds", window_seconds, allow_zero=False)))
                win_str = _format_decimal(win)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO scope_caps (scope_key, cap_usd, window_seconds)
                VALUES (?, ?, ?)
                """,
                (scope_key, _format_decimal(cap), win_str),
            )
            if cur.rowcount > 0:
                inserted += cur.rowcount
        return inserted

    def _should_reconcile_legacy_caps(self) -> bool:
        if self._is_peer_proxy or self._seed_default_caps:
            return False
        if self._reconcile_legacy_caps is not None:
            return bool(self._reconcile_legacy_caps)
        return self._default_cap_usd is None and _config_requests_uncapped_budget(self._db_path)

    def _reconcile_legacy_default_caps_detailed_in_conn(
        self, conn: sqlite3.Connection
    ) -> list[str]:
        """Delete stale legacy $1/$2/$0.5 default scope_caps rows without touching explicit caps."""
        rows = conn.execute(
            "SELECT scope_key, cap_usd, window_seconds FROM scope_caps ORDER BY scope_key"
        ).fetchall()
        purged: list[str] = []
        for row in rows:
            scope_key = str(row["scope_key"])
            legacy = LEGACY_DEFAULT_SCOPE_CAPS.get(scope_key)
            if legacy is None:
                continue
            legacy_cap, legacy_win = legacy
            try:
                persisted_cap = Decimal(str(row["cap_usd"]))
            except Exception:
                continue
            if persisted_cap != Decimal(str(legacy_cap)):
                continue
            raw_win = row["window_seconds"]
            if legacy_win is None:
                win_matches = raw_win is None or str(raw_win) == "global"
            else:
                try:
                    win_matches = (
                        raw_win is not None
                        and str(raw_win) != "global"
                        and Decimal(str(raw_win)) == Decimal(str(legacy_win))
                    )
                except Exception:
                    win_matches = False
            if win_matches:
                cur = conn.execute(
                    "DELETE FROM scope_caps WHERE scope_key = ?",
                    (scope_key,),
                )
                if cur.rowcount > 0:
                    purged.append(scope_key)
        return purged

    def _reconcile_legacy_default_caps_in_conn(self, conn: sqlite3.Connection) -> int:
        """Delete stale legacy $1/$2/$0.5 default scope_caps rows without touching explicit caps."""
        return len(self._reconcile_legacy_default_caps_detailed_in_conn(conn))

    def reconcile_legacy_default_caps(self) -> int:
        """Clear exact stale legacy $1/$2/$0.5 scope_caps rows from this ledger DB."""
        return self._run_write_txn(self._reconcile_legacy_default_caps_in_conn)

    def reconcile(
        self,
        *,
        scope_key: str | None = None,
        now: float | None = None,
    ) -> BudgetReconciliationReceipt:
        """Reconcile stale legacy scope_caps and expired/orphaned open reservations atomically."""
        if scope_key is not None:
            _validate_non_empty_str("scope_key", scope_key)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> BudgetReconciliationReceipt:
            now_ts = time.time() if fixed_now is None else fixed_now
            uncapped_cfg = self._should_reconcile_legacy_caps()
            purged_keys = (
                self._reconcile_legacy_default_caps_detailed_in_conn(conn)
                if uncapped_cfg
                else []
            )
            expired_cnt, orphaned_cnt, released_usd = self._reconcile_reservations_in_txn(
                conn, scope_key, now_ts
            )
            return BudgetReconciliationReceipt(
                db_path=str(self._db_path),
                uncapped_config=uncapped_cfg,
                purged_legacy_caps=len(purged_keys),
                purged_scope_keys=tuple(purged_keys),
                reconciled_expired_reservations=expired_cnt,
                reconciled_orphaned_reservations=orphaned_cnt,
                released_reserved_usd=float(released_usd),
                timestamp=now_ts,
            )

        receipt = self._run_write_txn(_op)
        self._last_reconciliation_receipt = receipt
        return receipt

    def seed_default_scope_caps(
        self,
        caps: Mapping[str, tuple[float, float | None]] | None = None,
    ) -> int:
        """Idempotently insert missing scope caps without overwriting existing ones."""
        target = DEFAULT_JEV_SCOPE_CAPS if caps is None else caps
        return self._run_write_txn(
            lambda conn: self._seed_default_scope_caps_in_conn(conn, target)
        )

    def list_scope_caps(self) -> dict[str, tuple[float, float | None]]:
        """Return all persisted scope caps as {scope_key: (cap_usd, window_seconds_or_None)}."""

        def _op(conn: sqlite3.Connection) -> dict[str, tuple[float, float | None]]:
            rows = conn.execute(
                "SELECT scope_key, cap_usd, window_seconds FROM scope_caps ORDER BY scope_key"
            ).fetchall()
            out: dict[str, tuple[float, float | None]] = {}
            for row in rows:
                raw_win = row["window_seconds"]
                win = None if (raw_win is None or raw_win == "global") else float(raw_win)
                out[row["scope_key"]] = (float(row["cap_usd"]), win)
            return out

        return self._run_read(_op)

    def set_cap(
        self,
        scope_key: str,
        cap_usd: float,
        *,
        window_seconds: float | None = None,
    ) -> None:
        _validate_non_empty_str("scope_key", scope_key)
        cap = _to_decimal("cap_usd", cap_usd)
        win_str: str = "global"
        if window_seconds is not None:
            win = Decimal(str(_validate_float("window_seconds", window_seconds, allow_zero=False)))
            win_str = _format_decimal(win)
        cap_str = _format_decimal(cap)

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO scope_caps (scope_key, cap_usd, window_seconds)
                VALUES (?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    cap_usd = excluded.cap_usd,
                    window_seconds = excluded.window_seconds
                """,
                (scope_key, cap_str, win_str),
            )

        self._run_write_txn(_op)

    def set_cap_usd(
        self,
        scope_key: str,
        cap_usd: float,
        *,
        window_seconds: float | None = None,
    ) -> None:
        """Explicit USD-named alias for set_cap()."""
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
        eff_conv_id = (
            conversation_id.strip()
            if isinstance(conversation_id, str) and conversation_id.strip()
            else None
        )
        if owner_pid is not None:
            eff_pid: int | None = _validate_int_non_negative("owner_pid", owner_pid)
        elif eff_conv_id is not None:
            eff_pid = None
        else:
            eff_pid = os.getpid()

        def _op(conn: sqlite3.Connection) -> ReservationHandle:
            now_ts = time.time() if fixed_now is None else fixed_now
            if self._should_reconcile_legacy_caps():
                self._reconcile_legacy_default_caps_detailed_in_conn(conn)
            self._reap_expired_in_txn(conn, scope_key, now_ts)
            eff_cap, eff_win = self._resolve_scope_config(conn, scope_key, cap_override)
            if eff_cap is None and not self._should_reconcile_legacy_caps():
                raise InsufficientBudgetError(
                    f"No budget cap configured for scope_key={scope_key!r}"
                )
            window_id = _window_id_for(now_ts, eff_win)
            spent = self._get_window_spend(conn, scope_key, window_id)
            active = self._sum_active_reserved(conn, scope_key, window_id)
            if eff_cap is not None and spent + active + est > eff_cap:
                raise InsufficientBudgetError(
                    f"Insufficient budget for scope={scope_key!r} window={window_id!r}: "
                    f"spent={float(spent)}, active_reserved={float(active)}, "
                    f"requested={float(est)}, cap={float(eff_cap)}"
                )
            reservation_id = uuid.uuid4().hex
            expires_at = now_ts + ttl
            conn.execute(
                """
                INSERT INTO reservations (
                    reservation_id, agent_id, scope_key, window_id,
                    estimated_usd, state, lease_ttl_s, created_at, expires_at,
                    owner_pid, conversation_id
                ) VALUES (?, ?, ?, ?, ?, 'RESERVED', ?, ?, ?, ?, ?)
                """,
                (
                    reservation_id,
                    agent_id,
                    scope_key,
                    window_id,
                    _format_decimal(est),
                    ttl,
                    now_ts,
                    expires_at,
                    eff_pid,
                    eff_conv_id,
                ),
            )
            return ReservationHandle(
                reservation_id=reservation_id,
                agent_id=agent_id,
                scope_key=scope_key,
                estimated_usd=float(est),
                lease_ttl_s=ttl,
                expires_at=expires_at,
                window_id=window_id,
                conversation_id=eff_conv_id,
            )

        t0 = time.perf_counter()
        handle = self._run_write_txn(_op)
        _emit_budget_capability_receipt(
            self._db_path,
            action="reserve",
            effective=True,
            detail={
                "scope_key": handle.scope_key,
                "reservation_id": handle.reservation_id,
                "estimated_usd": handle.estimated_usd,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            },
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
        """Atomically reserve budget across multiple scopes in a single transaction."""
        _validate_non_empty_str("agent_id", agent_id)
        if not scope_keys:
            raise ValueError("scope_keys must be a non-empty sequence")
        deduped: list[str] = []
        seen: set[str] = set()
        for sk in scope_keys:
            _validate_non_empty_str("scope_key", sk)
            if sk not in seen:
                seen.add(sk)
                deduped.append(sk)
        if estimated_usd is None:
            raise ValueError("estimated_usd must be a finite number")
        est = Decimal(str(_validate_float("estimated_usd", estimated_usd, allow_zero=allow_zero)))
        ttl = _validate_float("lease_ttl_s", lease_ttl_s, allow_zero=False)
        parsed_overrides: dict[str, Decimal] = {}
        if cap_overrides is not None:
            for sk, cap_val in cap_overrides.items():
                parsed_overrides[sk] = _to_decimal(f"cap_overrides[{sk!r}]", cap_val)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)
        eff_conv_id = (
            conversation_id.strip()
            if isinstance(conversation_id, str) and conversation_id.strip()
            else None
        )
        if owner_pid is not None:
            eff_pid: int | None = _validate_int_non_negative("owner_pid", owner_pid)
        elif eff_conv_id is not None:
            eff_pid = None
        else:
            eff_pid = os.getpid()

        def _op(conn: sqlite3.Connection) -> list[ReservationHandle]:
            now_ts = time.time() if fixed_now is None else fixed_now
            if self._should_reconcile_legacy_caps():
                self._reconcile_legacy_default_caps_detailed_in_conn(conn)
            checks: list[tuple[str, str]] = []
            for sk in deduped:
                self._reap_expired_in_txn(conn, sk, now_ts)
                cap_override = parsed_overrides.get(sk)
                eff_cap, eff_win = self._resolve_scope_config(conn, sk, cap_override)
                if eff_cap is None and not self._should_reconcile_legacy_caps():
                    raise InsufficientBudgetError(
                        f"No budget cap configured for scope_key={sk!r}"
                    )
                window_id = _window_id_for(now_ts, eff_win)
                spent = self._get_window_spend(conn, sk, window_id)
                active = self._sum_active_reserved(conn, sk, window_id)
                if eff_cap is not None and spent + active + est > eff_cap:
                    raise InsufficientBudgetError(
                        f"Insufficient budget for scope={sk!r} window={window_id!r}: "
                        f"spent={float(spent)}, active_reserved={float(active)}, "
                        f"requested={float(est)}, cap={float(eff_cap)}"
                    )
                checks.append((sk, window_id))

            handles: list[ReservationHandle] = []
            expires_at = now_ts + ttl
            est_str = _format_decimal(est)
            for sk, window_id in checks:
                reservation_id = uuid.uuid4().hex
                conn.execute(
                    """
                    INSERT INTO reservations (
                        reservation_id, agent_id, scope_key, window_id,
                        estimated_usd, state, lease_ttl_s, created_at, expires_at,
                        owner_pid, conversation_id
                    ) VALUES (?, ?, ?, ?, ?, 'RESERVED', ?, ?, ?, ?, ?)
                    """,
                    (
                        reservation_id,
                        agent_id,
                        sk,
                        window_id,
                        est_str,
                        ttl,
                        now_ts,
                        expires_at,
                        eff_pid,
                        eff_conv_id,
                    ),
                )
                handles.append(
                    ReservationHandle(
                        reservation_id=reservation_id,
                        agent_id=agent_id,
                        scope_key=sk,
                        estimated_usd=float(est),
                        lease_ttl_s=ttl,
                        expires_at=expires_at,
                        window_id=window_id,
                        conversation_id=eff_conv_id,
                    )
                )
            return handles

        return self._run_write_txn(_op)

    def _open_peer_ledger(self, peer_path: Path) -> BudgetLedger:
        """Open an owning peer DB preserving the owner's persisted budget policy."""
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
        self,
        reservation_id: str,
    ) -> tuple[Path | None, str | None, list[tuple[Path, str]]]:
        """Locate a peer DB holding ``reservation_id``, distinguishing errors from absence.

        Returns ``(peer_path, reservation_state, lookup_errors)``.
        """
        errors: list[tuple[Path, str]] = []
        for peer_path in _discover_peer_ledger_db_paths(
            self._db_path,
            self._explicit_peer_db_paths,
        ):
            try:
                with closing(
                    sqlite3.connect(
                        str(peer_path),
                        timeout=min(2.0, self._busy_timeout_ms / 1000.0),
                        isolation_level=None,
                        check_same_thread=False,
                    )
                ) as conn:
                    try:
                        conn.execute(f"PRAGMA busy_timeout={min(2000, self._busy_timeout_ms)};")
                    except sqlite3.OperationalError:
                        pass
                    row = conn.execute(
                        "SELECT state FROM reservations WHERE reservation_id = ? LIMIT 1",
                        (reservation_id,),
                    ).fetchone()
                    if row is not None:
                        return peer_path, str(row[0] or "").strip().upper(), errors
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    continue
                errors.append((peer_path, str(exc)))
            except (sqlite3.Error, PermissionError) as exc:
                errors.append((peer_path, str(exc)))
        return None, None, errors

    def _find_peer_db_for_reservation(self, reservation_id: str) -> Path | None:
        """Locate an existing canonical primary or sibling worktree DB holding ``reservation_id``."""
        peer_path, _, _ = self._lookup_peer_db_for_reservation(reservation_id)
        return peer_path

    def _reconcile_missing_commit_in_txn(
        self,
        conn: sqlite3.Connection,
        reservation_id: str,
        actual: Decimal,
        now_ts: float,
        reconcile_scope: str,
    ) -> CommitReceipt:
        """Record an unreserved reconciliation commit atomically while enforcing cap & active holds."""
        self._reap_expired_in_txn(conn, reconcile_scope, now_ts)
        eff_cap, eff_win = self._resolve_scope_config(conn, reconcile_scope, None)
        if actual > _ZERO and eff_cap is None:
            raise InsufficientBudgetError(
                f"No budget cap configured for scope_key={reconcile_scope!r}"
            )
        window_id = _window_id_for(now_ts, eff_win)
        existing = self._get_window_spend(conn, reconcile_scope, window_id)
        active = self._sum_active_reserved(conn, reconcile_scope, window_id)
        new_spent = existing + actual
        if actual > _ZERO and eff_cap is not None and new_spent + active > eff_cap:
            raise InsufficientBudgetError(
                f"Reconciliation commit would exceed cap for {reconcile_scope!r}: "
                f"spent={_format_decimal(existing)}, active_reserved={_format_decimal(active)}, "
                f"actual={_format_decimal(actual)}, cap={_format_decimal(eff_cap)}"
            )
        conn.execute(
            """
            INSERT INTO reservations (
                reservation_id, agent_id, scope_key, window_id,
                estimated_usd, actual_usd, overage_usd, refund_usd,
                state, lease_ttl_s, created_at, expires_at, committed_at
            ) VALUES (?, ?, ?, ?, '0', ?, ?, '0', 'COMMITTED', 0.0, ?, ?, ?)
            """,
            (
                reservation_id,
                "reconciled_unreserved",
                reconcile_scope,
                window_id,
                _format_decimal(actual),
                _format_decimal(actual),
                now_ts,
                now_ts,
                now_ts,
            ),
        )
        conn.execute(
            """
            INSERT INTO window_spend (scope_key, window_id, spent_usd)
            VALUES (?, ?, ?)
            ON CONFLICT(scope_key, window_id) DO UPDATE SET
                spent_usd = excluded.spent_usd
            """,
            (reconcile_scope, window_id, _format_decimal(new_spent)),
        )
        return CommitReceipt(
            reservation_id=reservation_id,
            scope_key=reconcile_scope,
            estimated_usd=0.0,
            actual_usd=float(actual),
            overage_usd=float(actual),
            refund_usd=0.0,
            spent_usd_after=float(new_spent),
            window_id=window_id,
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
        row = conn.execute(
            """
            SELECT reservation_id, scope_key, window_id, estimated_usd,
                   actual_usd, overage_usd, refund_usd, state, expires_at, expired_at
            FROM reservations
            WHERE reservation_id = ?
            """,
            (reservation_id,),
        ).fetchone()
        if row is None:
            if allow_missing and actual == _ZERO:
                return CommitReceipt(
                    reservation_id=reservation_id,
                    scope_key="missing",
                    estimated_usd=0.0,
                    actual_usd=0.0,
                    overage_usd=0.0,
                    refund_usd=0.0,
                    spent_usd_after=0.0,
                    window_id="missing",
                )
            eff_scope = (
                reconcile_missing_scope
                if reconcile_missing_scope is not None
                else self._reconcile_missing_scope
            )
            if allow_missing and eff_scope is not None:
                return self._reconcile_missing_commit_in_txn(
                    conn, reservation_id, actual, now_ts, eff_scope
                )
            raise ReservationNotFoundError(f"Reservation not found: {reservation_id!r}")

        state = row["state"]
        if state == "ROLLED_BACK":
            raise ReservationStateError(
                f"Cannot commit reservation {reservation_id!r} in state 'ROLLED_BACK'"
            )

        scope_key = row["scope_key"]
        window_id = row["window_id"]
        est = Decimal(row["estimated_usd"])

        if state == "COMMITTED":
            persisted_actual = Decimal(row["actual_usd"])
            if persisted_actual == actual:
                persisted_overage = (
                    Decimal(row["overage_usd"])
                    if row["overage_usd"] is not None
                    else max(_ZERO, persisted_actual - est)
                )
                persisted_refund = (
                    Decimal(row["refund_usd"])
                    if row["refund_usd"] is not None
                    else max(_ZERO, est - persisted_actual)
                )
                current_spent = self._get_window_spend(conn, scope_key, window_id)
                return CommitReceipt(
                    reservation_id=reservation_id,
                    scope_key=scope_key,
                    estimated_usd=float(est),
                    actual_usd=float(persisted_actual),
                    overage_usd=float(persisted_overage),
                    refund_usd=float(persisted_refund),
                    spent_usd_after=float(current_spent),
                    window_id=window_id,
                )
            raise ReservationStateError(
                f"Reservation {reservation_id!r} already committed with different "
                f"actual_usd={row['actual_usd']} (got {_format_decimal(actual)})"
            )

        is_expired = (state == "EXPIRED") or (
            state == "RESERVED" and float(row["expires_at"]) <= now_ts
        )
        if is_expired:
            if not allow_expired:
                if state == "RESERVED":
                    conn.execute(
                        """
                        UPDATE reservations
                        SET state = 'EXPIRED', expired_at = ?
                        WHERE reservation_id = ? AND state = 'RESERVED'
                        """,
                        (now_ts, reservation_id),
                    )
                    return None
                raise ReservationStateError(
                    f"Cannot commit reservation {reservation_id!r} in state 'EXPIRED'"
                )

            existing = self._get_window_spend(conn, scope_key, window_id)
            new_spent = existing + actual
            if actual > _ZERO:
                eff_cap, _ = self._resolve_scope_config(conn, scope_key, None)
                if eff_cap is not None and new_spent > eff_cap:
                    raise InsufficientBudgetError(
                        f"Late commit would exceed cap for {scope_key!r}: "
                        f"new_spent={_format_decimal(new_spent)} > cap={_format_decimal(eff_cap)}"
                    )

            overage = max(_ZERO, actual - est)
            refund = max(_ZERO, est - actual)
            cur = conn.execute(
                """
                UPDATE reservations
                SET state = 'COMMITTED',
                    actual_usd = ?,
                    overage_usd = ?,
                    refund_usd = ?,
                    committed_at = ?,
                    expired_at = COALESCE(expired_at, ?)
                WHERE reservation_id = ? AND state IN ('RESERVED', 'EXPIRED')
                """,
                (
                    _format_decimal(actual),
                    _format_decimal(overage),
                    _format_decimal(refund),
                    now_ts,
                    now_ts,
                    reservation_id,
                ),
            )
            if cur.rowcount != 1:
                raise ReservationStateError(
                    f"Concurrent state change while committing reservation {reservation_id!r}"
                )

            conn.execute(
                """
                INSERT INTO window_spend (scope_key, window_id, spent_usd)
                VALUES (?, ?, ?)
                ON CONFLICT(scope_key, window_id) DO UPDATE SET
                    spent_usd = excluded.spent_usd
                """,
                (scope_key, window_id, _format_decimal(new_spent)),
            )
            return CommitReceipt(
                reservation_id=reservation_id,
                scope_key=scope_key,
                estimated_usd=float(est),
                actual_usd=float(actual),
                overage_usd=float(overage),
                refund_usd=float(refund),
                spent_usd_after=float(new_spent),
                window_id=window_id,
            )

        if state != "RESERVED":
            raise ReservationStateError(
                f"Cannot commit reservation {reservation_id!r} in state {state!r}"
            )

        overage = max(_ZERO, actual - est)
        refund = max(_ZERO, est - actual)
        if overage > _ZERO:
            eff_cap, _ = self._resolve_scope_config(conn, scope_key, None)
            existing = self._get_window_spend(conn, scope_key, window_id)
            new_spent = existing + actual
            if eff_cap is not None and new_spent > eff_cap:
                raise InsufficientBudgetError(
                    f"Commit overage would exceed cap for {scope_key!r}: "
                    f"new_spent={_format_decimal(new_spent)} > cap={_format_decimal(eff_cap)}"
                )

        cur = conn.execute(
            """
            UPDATE reservations
            SET state = 'COMMITTED',
                actual_usd = ?,
                overage_usd = ?,
                refund_usd = ?,
                committed_at = ?
            WHERE reservation_id = ? AND state = 'RESERVED' AND expires_at > ?
            """,
            (
                _format_decimal(actual),
                _format_decimal(overage),
                _format_decimal(refund),
                now_ts,
                reservation_id,
                now_ts,
            ),
        )
        if cur.rowcount != 1:
            raise ReservationStateError(
                f"Concurrent state change while committing reservation {reservation_id!r}"
            )

        existing = self._get_window_spend(conn, scope_key, window_id)
        new_spent = existing + actual
        conn.execute(
            """
            INSERT INTO window_spend (scope_key, window_id, spent_usd)
            VALUES (?, ?, ?)
            ON CONFLICT(scope_key, window_id) DO UPDATE SET
                spent_usd = excluded.spent_usd
            """,
            (scope_key, window_id, _format_decimal(new_spent)),
        )
        return CommitReceipt(
            reservation_id=reservation_id,
            scope_key=scope_key,
            estimated_usd=float(est),
            actual_usd=float(actual),
            overage_usd=float(overage),
            refund_usd=float(refund),
            spent_usd_after=float(new_spent),
            window_id=window_id,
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
        """Atomically commit multiple reservations in a single transaction."""
        actual = _to_decimal("actual_usd", actual_usd)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)
        res_ids = [
            h.reservation_id if isinstance(h, ReservationHandle) else _validate_non_empty_str("reservation_id", h)
            for h in handles
        ]
        if not res_ids:
            return []
        eff_reconcile_scope = (
            _validate_non_empty_str("reconcile_missing_scope", reconcile_missing_scope)
            if reconcile_missing_scope is not None
            else self._reconcile_missing_scope
        )
        t0 = time.perf_counter()

        if _search_peers and allow_missing:
            local_present = self._run_read(
                lambda conn: {
                    r["reservation_id"]
                    for r in conn.execute(
                        f"SELECT reservation_id FROM reservations WHERE reservation_id IN ({','.join('?' for _ in res_ids)})",
                        tuple(res_ids),
                    ).fetchall()
                }
            )
            missing_ids = [rid for rid in res_ids if rid not in local_present]
            if missing_ids:
                peer_by_res: dict[str, Path] = {}
                peer_states: dict[str, str | None] = {}
                lookup_errors: list[tuple[Path, str]] = []
                for rid in missing_ids:
                    peer, p_state, errs = self._lookup_peer_db_for_reservation(rid)
                    if peer is not None:
                        peer_by_res[rid] = peer
                        peer_states[rid] = p_state
                    elif errs:
                        lookup_errors.extend(errs)
                if lookup_errors and len(peer_by_res) < len(missing_ids):
                    bad_path, bad_err = lookup_errors[0]
                    raise sqlite3.OperationalError(
                        f"Cannot confirm absence of cross-worktree reservations; "
                        f"peer ledger unreadable: {bad_path}: {bad_err}"
                    )
                if peer_by_res:
                    distinct_peers = set(peer_by_res.values())
                    has_mixed_owner = bool(local_present) or len(distinct_peers) > 1 or (
                        len(peer_by_res) < len(missing_ids)
                    )
                    if has_mixed_owner:
                        raise ReservationStateError(
                            "Mixed-owner cross-worktree commit_scopes batch cannot be committed "
                            "atomically; settle reservations per owning ledger"
                        )
                    target_peer = next(iter(distinct_peers))
                    for rid in res_ids:
                        if peer_states.get(rid) == "EXPIRED":
                            raise ReservationStateError(
                                f"Cannot commit reservation {rid!r} in state 'EXPIRED'"
                            )
                    with self._open_peer_ledger(target_peer) as peer_ledger:
                        peer_receipts = peer_ledger.commit_scopes(
                            res_ids,
                            actual_usd,
                            now=now,
                            allow_expired=False,
                            allow_missing=allow_missing,
                            reconcile_missing_scope=eff_reconcile_scope,
                            _search_peers=False,
                        )
                    _emit_budget_capability_receipt(
                        self._db_path,
                        action="commit_scopes",
                        effective=True,
                        detail={
                            "count": len(peer_receipts),
                            "actual_usd": float(actual),
                            "reconciled_cross_worktree": True,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                        },
                    )
                    return peer_receipts

        def _op(conn: sqlite3.Connection) -> list[CommitReceipt]:
            now_ts = time.time() if fixed_now is None else fixed_now
            self._reconcile_reservations_in_txn(
                conn,
                None,
                now_ts,
                exclude_reservation_ids=res_ids,
            )
            receipts: list[CommitReceipt] = []
            for reservation_id in res_ids:
                receipt = self._commit_reservation_in_txn(
                    conn,
                    reservation_id,
                    actual,
                    now_ts,
                    allow_expired=allow_expired,
                    allow_missing=allow_missing,
                    reconcile_missing_scope=eff_reconcile_scope,
                )
                if receipt is None:
                    raise ReservationStateError(
                        f"Cannot commit expired reservation {reservation_id!r}"
                    )
                receipts.append(receipt)
            return receipts

        receipts = self._run_write_txn(_op)
        _emit_budget_capability_receipt(
            self._db_path,
            action="commit_scopes",
            effective=any(r.scope_key != "missing" for r in receipts),
            detail={
                "count": len(receipts),
                "actual_usd": float(actual),
                "reconciled_cross_worktree": False,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            },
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
        """Roll back all un-committed handles in a single transaction."""
        res_ids = [
            h.reservation_id if isinstance(h, ReservationHandle) else _validate_non_empty_str("reservation_id", h)
            for h in handles
        ]
        if not res_ids:
            return 0
        t0 = time.perf_counter()
        if _search_peers and allow_missing:
            local_present = self._run_read(
                lambda conn: {
                    r["reservation_id"]
                    for r in conn.execute(
                        f"SELECT reservation_id FROM reservations WHERE reservation_id IN ({','.join('?' for _ in res_ids)})",
                        tuple(res_ids),
                    ).fetchall()
                }
            )
            missing_ids = [rid for rid in res_ids if rid not in local_present]
            if missing_ids:
                peer_by_res: dict[str, Path] = {}
                lookup_errors: list[tuple[Path, str]] = []
                for rid in missing_ids:
                    peer, _, errs = self._lookup_peer_db_for_reservation(rid)
                    if peer is not None:
                        peer_by_res[rid] = peer
                    elif errs:
                        lookup_errors.extend(errs)
                if peer_by_res:
                    distinct_peers = set(peer_by_res.values())
                    if local_present or len(distinct_peers) > 1 or (
                        len(peer_by_res) < len(missing_ids)
                    ):
                        raise ReservationStateError(
                            "Mixed-owner cross-worktree rollback_scopes batch cannot be rolled back "
                            "atomically; roll back reservations per owning ledger"
                        )
                    target_peer = next(iter(distinct_peers))
                    with self._open_peer_ledger(target_peer) as peer_ledger:
                        rolled_total = peer_ledger.rollback_scopes(
                            res_ids,
                            reason=reason,
                            allow_missing=True,
                            _search_peers=False,
                        )
                    _emit_budget_capability_receipt(
                        self._db_path,
                        action="rollback_scopes",
                        effective=rolled_total > 0,
                        detail={
                            "rolled_count": rolled_total,
                            "reconciled_cross_worktree": True,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                        },
                    )
                    return rolled_total
                if lookup_errors:
                    bad_path, bad_err = lookup_errors[0]
                    raise sqlite3.OperationalError(
                        f"Cannot confirm absence of cross-worktree reservations for rollback; "
                        f"peer ledger unreadable: {bad_path}: {bad_err}"
                    )

        def _op(conn: sqlite3.Connection) -> int:
            now_ts = time.time()
            rolled = 0
            for reservation_id in res_ids:
                row = conn.execute(
                    "SELECT state FROM reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                if row is None:
                    if allow_missing:
                        continue
                    raise ReservationNotFoundError(f"Reservation not found: {reservation_id!r}")
                state = row["state"]
                if state == "COMMITTED":
                    raise ReservationStateError(
                        f"Cannot rollback committed reservation {reservation_id!r}"
                    )
                if state in ("ROLLED_BACK", "EXPIRED"):
                    continue
                cur = conn.execute(
                    """
                    UPDATE reservations
                    SET state = 'ROLLED_BACK',
                        rolled_back_at = ?,
                        rollback_reason = ?
                    WHERE reservation_id = ? AND state = 'RESERVED'
                    """,
                    (now_ts, reason, reservation_id),
                )
                rolled += cur.rowcount
            return rolled

        rolled_total = self._run_write_txn(_op)
        _emit_budget_capability_receipt(
            self._db_path,
            action="rollback_scopes",
            effective=rolled_total > 0,
            detail={
                "rolled_count": rolled_total,
                "reconciled_cross_worktree": False,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            },
        )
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
        eff_reconcile_scope = (
            _validate_non_empty_str("reconcile_missing_scope", reconcile_missing_scope)
            if reconcile_missing_scope is not None
            else self._reconcile_missing_scope
        )
        t0 = time.perf_counter()

        if _search_peers and allow_missing:
            local_row = self._run_read(
                lambda conn: conn.execute(
                    "SELECT 1 FROM reservations WHERE reservation_id = ? LIMIT 1",
                    (reservation_id,),
                ).fetchone()
            )
            if local_row is None:
                peer_path, peer_state, lookup_errors = self._lookup_peer_db_for_reservation(
                    reservation_id
                )
                if peer_path is not None:
                    if peer_state == "EXPIRED":
                        raise ReservationStateError(
                            f"Cannot commit reservation {reservation_id!r} in state 'EXPIRED'"
                        )
                    with self._open_peer_ledger(peer_path) as peer_ledger:
                        peer_receipt = peer_ledger.commit(
                            reservation_id,
                            actual_usd,
                            now=now,
                            allow_expired=False,
                            allow_missing=allow_missing,
                            reconcile_missing_scope=eff_reconcile_scope,
                            _search_peers=False,
                        )
                    _emit_budget_capability_receipt(
                        self._db_path,
                        action="commit",
                        effective=True,
                        detail={
                            "reservation_id": reservation_id,
                            "scope_key": peer_receipt.scope_key,
                            "actual_usd": peer_receipt.actual_usd,
                            "reconciled_cross_worktree": True,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
                        },
                    )
                    return peer_receipt
                if lookup_errors:
                    bad_path, bad_err = lookup_errors[0]
                    raise sqlite3.OperationalError(
                        f"Cannot confirm absence of reservation {reservation_id!r}; "
                        f"peer ledger unreadable: {bad_path}: {bad_err}"
                    )

        def _op(conn: sqlite3.Connection) -> CommitReceipt | None:
            now_ts = time.time() if fixed_now is None else fixed_now
            self._reconcile_reservations_in_txn(
                conn,
                None,
                now_ts,
                exclude_reservation_ids=(reservation_id,),
            )
            return self._commit_reservation_in_txn(
                conn,
                reservation_id,
                actual,
                now_ts,
                allow_expired=allow_expired,
                allow_missing=allow_missing,
                reconcile_missing_scope=eff_reconcile_scope,
            )

        result = self._run_write_txn(_op)
        if result is None:
            raise ReservationStateError(f"Cannot commit expired reservation {reservation_id!r}")
        _emit_budget_capability_receipt(
            self._db_path,
            action="commit",
            effective=result.scope_key != "missing",
            detail={
                "reservation_id": reservation_id,
                "scope_key": result.scope_key,
                "actual_usd": result.actual_usd,
                "reconciled_cross_worktree": False,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            },
        )
        return result

    def settle_reservation(
        self,
        reservation_id: str,
        actual_usd: float,
        *,
        now: float | None = None,
        allow_expired: bool = True,
    ) -> CommitReceipt:
        """Idempotently settle a reservation (including expired leases when allow_expired=True)."""
        return self.commit(
            reservation_id,
            actual_usd,
            now=now,
            allow_expired=allow_expired,
        )

    def settle_expired(
        self,
        reservation_id: str,
        actual_usd: float,
        *,
        now: float | None = None,
    ) -> CommitReceipt:
        """Idempotently settle a reservation whose lease expired."""
        return self.commit(
            reservation_id,
            actual_usd,
            now=now,
            allow_expired=True,
        )

    def rollback(
        self,
        reservation_id: str,
        reason: str = "",
        *,
        allow_missing: bool = True,
        _search_peers: bool = True,
    ) -> bool:
        _validate_non_empty_str("reservation_id", reservation_id)
        t0 = time.perf_counter()
        missing_locally = False

        def _op(conn: sqlite3.Connection) -> bool:
            nonlocal missing_locally
            now_ts = time.time()
            row = conn.execute(
                "SELECT state FROM reservations WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                if allow_missing:
                    missing_locally = True
                    return False
                raise ReservationNotFoundError(f"Reservation not found: {reservation_id!r}")
            state = row["state"]
            if state == "COMMITTED":
                raise ReservationStateError(
                    f"Cannot rollback committed reservation {reservation_id!r}"
                )
            if state in ("ROLLED_BACK", "EXPIRED"):
                return False

            cur = conn.execute(
                """
                UPDATE reservations
                SET state = 'ROLLED_BACK',
                    rolled_back_at = ?,
                    rollback_reason = ?
                WHERE reservation_id = ? AND state = 'RESERVED'
                """,
                (now_ts, reason, reservation_id),
            )
            return cur.rowcount == 1

        rolled = self._run_write_txn(_op)
        reconciled_peer = False
        if missing_locally and _search_peers and allow_missing:
            peer_path = self._find_peer_db_for_reservation(reservation_id)
            if peer_path is not None:
                reconciled_peer = True
                with self._open_peer_ledger(peer_path) as peer_ledger:
                    rolled = peer_ledger.rollback(
                        reservation_id,
                        reason=reason,
                        allow_missing=True,
                        _search_peers=False,
                    )
        _emit_budget_capability_receipt(
            self._db_path,
            action="rollback",
            effective=rolled,
            detail={
                "reservation_id": reservation_id,
                "rolled_back": rolled,
                "reconciled_cross_worktree": reconciled_peer,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            },
        )
        return rolled

    def release_or_expire(
        self,
        reservation_id: str,
        reason: str = "",
        *,
        _search_peers: bool = True,
    ) -> bool:
        """Idempotently release or expire a reservation without raising on terminal/missing states."""
        if not isinstance(reservation_id, str) or not reservation_id.strip():
            return False
        t0 = time.perf_counter()
        missing_locally = False

        def _op(conn: sqlite3.Connection) -> bool:
            nonlocal missing_locally
            now_ts = time.time()
            row = conn.execute(
                "SELECT state, expires_at FROM reservations WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                missing_locally = True
                return False
            state = row["state"]
            if state in ("COMMITTED", "ROLLED_BACK", "EXPIRED"):
                return False
            if float(row["expires_at"]) <= now_ts:
                cur = conn.execute(
                    """
                    UPDATE reservations
                    SET state = 'EXPIRED',
                        expired_at = ?
                    WHERE reservation_id = ? AND state = 'RESERVED'
                    """,
                    (now_ts, reservation_id),
                )
                return cur.rowcount == 1
            cur = conn.execute(
                """
                UPDATE reservations
                SET state = 'ROLLED_BACK',
                    rolled_back_at = ?,
                    rollback_reason = ?
                WHERE reservation_id = ? AND state = 'RESERVED'
                """,
                (now_ts, reason, reservation_id),
            )
            return cur.rowcount == 1

        released = self._run_write_txn(_op)
        reconciled_peer = False
        if missing_locally and _search_peers:
            peer_path = self._find_peer_db_for_reservation(reservation_id)
            if peer_path is not None:
                reconciled_peer = True
                with self._open_peer_ledger(peer_path) as peer_ledger:
                    released = peer_ledger.release_or_expire(
                        reservation_id,
                        reason=reason,
                        _search_peers=False,
                    )
        _emit_budget_capability_receipt(
            self._db_path,
            action="release_or_expire",
            effective=released,
            detail={
                "reservation_id": reservation_id,
                "released": released,
                "reconciled_cross_worktree": reconciled_peer,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            },
        )
        return released

    def reap_expired(
        self,
        scope_key: str | None = None,
        *,
        now: float | None = None,
    ) -> int:
        if scope_key is not None:
            _validate_non_empty_str("scope_key", scope_key)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)
        return self._run_write_txn(
            lambda conn: self._reap_expired_in_txn(
                conn, scope_key, time.time() if fixed_now is None else fixed_now
            )
        )

    def current_spend(
        self,
        scope_key: str,
        *,
        include_all_windows: bool = False,
        now: float | None = None,
    ) -> float:
        _validate_non_empty_str("scope_key", scope_key)
        now_ts = time.time() if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> float:
            if include_all_windows:
                rows = conn.execute(
                    "SELECT spent_usd FROM window_spend WHERE scope_key = ?",
                    (scope_key,),
                ).fetchall()
                total = _ZERO
                for row in rows:
                    total += Decimal(row["spent_usd"])
                return float(total)

            _, eff_win = self._resolve_scope_config(conn, scope_key)
            window_id = _window_id_for(now_ts, eff_win)
            return float(self._get_window_spend(conn, scope_key, window_id))

        return self._run_read(_op)

    def active_reserved(
        self,
        scope_key: str,
        *,
        now: float | None = None,
    ) -> float:
        _validate_non_empty_str("scope_key", scope_key)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> float:
            now_ts = time.time() if fixed_now is None else fixed_now
            self._reap_expired_in_txn(conn, scope_key, now_ts)
            _, eff_win = self._resolve_scope_config(conn, scope_key)
            window_id = _window_id_for(now_ts, eff_win)
            return float(self._sum_active_reserved(conn, scope_key, window_id))

        return self._run_write_txn(_op)

    def snapshot(
        self,
        scope_key: str,
        *,
        cap_usd: float | None = None,
        now: float | None = None,
    ) -> BudgetSnapshot:
        _validate_non_empty_str("scope_key", scope_key)
        cap_override = None if cap_usd is None else _to_decimal("cap_usd", cap_usd)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> BudgetSnapshot:
            now_ts = time.time() if fixed_now is None else fixed_now
            if self._should_reconcile_legacy_caps():
                self._reconcile_legacy_default_caps_detailed_in_conn(conn)
            self._reap_expired_in_txn(conn, scope_key, now_ts)
            eff_cap, eff_win = self._resolve_scope_config(conn, scope_key, cap_override)
            if eff_cap is None and not self._should_reconcile_legacy_caps():
                raise InsufficientBudgetError(
                    f"No budget cap configured for scope_key={scope_key!r}"
                )
            window_id = _window_id_for(now_ts, eff_win)
            spent = self._get_window_spend(conn, scope_key, window_id)
            active = self._sum_active_reserved(conn, scope_key, window_id)
            if eff_cap is None:
                return BudgetSnapshot(
                    scope_key=scope_key,
                    window_id=window_id,
                    cap_usd=float("inf"),
                    spent_usd=float(spent),
                    active_reserved_usd=float(active),
                    available_usd=float("inf"),
                )
            available = max(0.0, float(eff_cap - spent - active))
            return BudgetSnapshot(
                scope_key=scope_key,
                window_id=window_id,
                cap_usd=float(eff_cap),
                spent_usd=float(spent),
                active_reserved_usd=float(active),
                available_usd=available,
            )

        return self._run_write_txn(_op)

    @contextmanager
    def sync_lease(
        self,
        agent_id: str,
        scope_key: str,
        estimated_usd: float,
        lease_ttl_s: float = 60.0,
        *,
        cap_usd: float | None = None,
    ) -> Iterator[LeaseContext]:
        handle = self.reserve(
            agent_id,
            scope_key,
            estimated_usd,
            lease_ttl_s,
            cap_usd=cap_usd,
        )
        ctx = LeaseContext(self, handle)
        exc_occurred = False
        try:
            yield ctx
        except BaseException:
            exc_occurred = True
            raise
        finally:
            if not ctx._committed and not ctx._rolled_back:
                reason = "exception" if exc_occurred else "uncommitted_exit"
                try:
                    ctx.rollback(reason=reason)
                except ReservationStateError:
                    if not exc_occurred:
                        raise

    @asynccontextmanager
    async def lease(
        self,
        agent_id: str,
        scope_key: str,
        estimated_usd: float,
        lease_ttl_s: float = 60.0,
        *,
        cap_usd: float | None = None,
    ) -> AsyncIterator[LeaseContext]:
        reserve_task = asyncio.create_task(
            asyncio.to_thread(
                self.reserve,
                agent_id,
                scope_key,
                estimated_usd,
                lease_ttl_s,
                cap_usd=cap_usd,
            )
        )
        try:
            handle = await asyncio.shield(reserve_task)
        except asyncio.CancelledError:
            while not reserve_task.done():
                try:
                    await asyncio.shield(reserve_task)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            if reserve_task.done() and not reserve_task.cancelled() and reserve_task.exception() is None:
                acquired = reserve_task.result()

                def _rollback_on_cancel() -> None:
                    try:
                        self.rollback(acquired.reservation_id, "cancelled_during_acquire")
                    except ReservationStateError:
                        pass

                rb_task = asyncio.create_task(asyncio.to_thread(_rollback_on_cancel))
                while not rb_task.done():
                    try:
                        await asyncio.shield(rb_task)
                    except asyncio.CancelledError:
                        continue
                    except BaseException:
                        break
                if rb_task.done() and not rb_task.cancelled():
                    rb_task.exception()
            raise
        ctx = LeaseContext(self, handle)
        exc_occurred = False
        try:
            yield ctx
        except BaseException:
            exc_occurred = True
            raise
        finally:
            if not ctx._committed and not ctx._rolled_back:
                reason = "exception" if exc_occurred else "uncommitted_exit"
                try:
                    await asyncio.to_thread(ctx.rollback, reason)
                except ReservationStateError:
                    if not exc_occurred:
                        raise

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
        """Aggregate token/cost events and burn-rate anomalies via S0 or Python fallback."""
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

    def __enter__(self) -> BudgetLedger:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def reconcile_budget_ledger(
    ledger: BudgetLedger,
    *,
    scope_key: str | None = None,
    now: float | None = None,
) -> BudgetReconciliationReceipt:
    """Module-level helper delegating to BudgetLedger.reconcile()."""
    return ledger.reconcile(scope_key=scope_key, now=now)


def settle_reservation(
    ledger: BudgetLedger,
    reservation_id: str,
    actual_usd: float,
    *,
    now: float | None = None,
    allow_expired: bool = True,
) -> CommitReceipt:
    """Module-level helper delegating to BudgetLedger.settle_reservation()."""
    return ledger.settle_reservation(
        reservation_id,
        actual_usd,
        now=now,
        allow_expired=allow_expired,
    )


def settle_expired(
    ledger: BudgetLedger,
    reservation_id: str,
    actual_usd: float,
    *,
    now: float | None = None,
) -> CommitReceipt:
    """Module-level helper delegating to BudgetLedger.settle_expired()."""
    return ledger.settle_expired(reservation_id, actual_usd, now=now)


def _find_budget_ledger_s0_binary() -> Path | None:
    """Locate the native S0 budget_ledger_s0 binary if available and not disabled."""
    env_bin = os.environ.get("FRACTALPUS_BUDGET_LEDGER_S0_BIN")
    if env_bin is not None:
        cleaned = env_bin.strip()
        if not cleaned or cleaned.lower() in {"0", "disabled"}:
            return None
        candidate = Path(cleaned)
        return candidate if candidate.is_file() else None

    exe = ".exe" if os.name == "nt" else ""
    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root
        / "fractalpus-native"
        / "budget_ledger_s0"
        / f"budget_ledger_s0{exe}",
        repo_root
        / "fractalpus-native"
        / "budget_ledger_s0"
        / "target"
        / "release"
        / f"budget_ledger_s0{exe}",
        repo_root
        / "fractalpus-native"
        / "budget_ledger_s0"
        / "target"
        / "debug"
        / f"budget_ledger_s0{exe}",
        repo_root
        / "fractalpus-native"
        / "target"
        / "release"
        / f"budget_ledger_s0{exe}",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _coerce_non_neg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def _coerce_non_neg_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(parsed) or parsed < 0.0:
        return 0.0
    return parsed


def _aggregate_token_cost_and_burn_rate_python(
    events: Sequence[Mapping[str, Any]],
    *,
    now_ts: float,
    burn_rate_window_seconds: float,
    burn_rate_alert_usd_per_hour: float,
    burn_rate_spike_multiplier: float,
    baseline_usd_per_hour: float,
) -> dict[str, Any]:
    total_events = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_cached_tokens = 0
    total_cost_usd = 0.0
    total_cache_savings_usd = 0.0
    total_latency_ms = 0.0
    window_events = 0
    window_cost_usd = 0.0
    hosted_jev_cost_usd = 0.0
    openrouter_cost_usd = 0.0
    s0_blood_cost_usd = 0.0

    window_s = max(0.0, float(burn_rate_window_seconds))
    threshold = max(0.0, float(burn_rate_alert_usd_per_hour))
    spike_mult = max(0.0, float(burn_rate_spike_multiplier))
    baseline = max(0.0, float(baseline_usd_per_hour))
    window_start = now_ts - window_s

    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        total_events += 1
        total_input_tokens += _coerce_non_neg_int(ev.get("input_tokens"))
        total_output_tokens += _coerce_non_neg_int(ev.get("output_tokens"))
        total_cached_tokens += _coerce_non_neg_int(ev.get("cached_tokens"))

        raw_cost = ev.get("cost_usd")
        if raw_cost is None:
            raw_cost = ev.get("realized_spend_usd")
        cost_usd = _coerce_non_neg_float(raw_cost)
        total_cost_usd += cost_usd
        total_cache_savings_usd += _coerce_non_neg_float(ev.get("cache_savings_usd"))
        total_latency_ms += _coerce_non_neg_float(ev.get("latency_ms"))

        raw_ts = ev.get("ts")
        if raw_ts is None:
            raw_ts = ev.get("timestamp")
        if raw_ts is not None and not isinstance(raw_ts, bool):
            try:
                ev_ts = float(raw_ts)
            except (TypeError, ValueError):
                ev_ts = float("nan")
            if math.isfinite(ev_ts) and window_s > 0.0 and window_start <= ev_ts <= now_ts:
                window_events += 1
                window_cost_usd += cost_usd

        tier_hint = " ".join(
            str(ev.get(k) or "").strip().lower()
            for k in ("tier", "provider", "source", "scope_key")
        )
        if "jev" in tier_hint:
            hosted_jev_cost_usd += cost_usd
        elif "openrouter" in tier_hint or "s2a" in tier_hint:
            openrouter_cost_usd += cost_usd
        elif "s0" in tier_hint or "blood" in tier_hint:
            s0_blood_cost_usd += cost_usd

    avg_latency_ms = round(total_latency_ms / total_events, 3) if total_events > 0 else 0.0
    burn_rate_usd_per_hour = (
        (window_cost_usd * 3600.0 / window_s) if window_s > 0.0 else 0.0
    )
    spike_ratio = (burn_rate_usd_per_hour / baseline) if baseline > 0.0 else 0.0

    threshold_exceeded = threshold > 0.0 and burn_rate_usd_per_hour >= threshold
    spike_exceeded = baseline > 0.0 and spike_mult > 0.0 and spike_ratio >= spike_mult
    burn_rate_anomaly = threshold_exceeded or spike_exceeded
    if threshold_exceeded and spike_exceeded:
        anomaly_reason = "threshold_and_spike_exceeded"
    elif threshold_exceeded:
        anomaly_reason = "threshold_exceeded"
    elif spike_exceeded:
        anomaly_reason = "spike_exceeded"
    else:
        anomaly_reason = "none"

    return {
        "ok": True,
        "engine": "python_fallback",
        "total_events": total_events,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_cached_tokens": total_cached_tokens,
        "total_cost_usd": round(total_cost_usd, 6),
        "total_cache_savings_usd": round(total_cache_savings_usd, 6),
        "total_latency_ms": round(total_latency_ms, 3),
        "avg_latency_ms": avg_latency_ms,
        "window_events": window_events,
        "window_cost_usd": round(window_cost_usd, 6),
        "burn_rate_usd_per_hour": round(burn_rate_usd_per_hour, 6),
        "burn_rate_anomaly": burn_rate_anomaly,
        "anomaly_reason": anomaly_reason,
        "threshold_usd_per_hour": round(threshold, 6),
        "spike_ratio": round(spike_ratio, 4),
        "hosted_jev_cost_usd": round(hosted_jev_cost_usd, 6),
        "openrouter_cost_usd": round(openrouter_cost_usd, 6),
        "s0_blood_cost_usd": round(s0_blood_cost_usd, 6),
    }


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
    """Aggregate token/cost events and detect burn-rate anomalies via S0 Rust or Python fallback."""
    resolved_now = float(time.time() if now_ts is None else now_ts)
    if not force_python:
        binary = _find_budget_ledger_s0_binary()
        if binary is not None:
            normalized_events: list[dict[str, Any]] = []
            for ev in events:
                if not isinstance(ev, Mapping):
                    continue
                raw_cost = ev.get("cost_usd")
                if raw_cost is None:
                    raw_cost = ev.get("realized_spend_usd")
                raw_ts = ev.get("timestamp")
                if raw_ts is None:
                    raw_ts = ev.get("ts")
                try:
                    ts_val = (
                        float(raw_ts)
                        if raw_ts is not None and not isinstance(raw_ts, bool)
                        else 0.0
                    )
                except (TypeError, ValueError):
                    ts_val = 0.0
                if not math.isfinite(ts_val):
                    ts_val = 0.0
                normalized_events.append(
                    {
                        "provider": str(ev.get("provider") or ""),
                        "model": str(ev.get("model") or ""),
                        "tier": str(ev.get("tier") or ""),
                        "scope_key": str(ev.get("scope_key") or ""),
                        "input_tokens": _coerce_non_neg_int(ev.get("input_tokens")),
                        "output_tokens": _coerce_non_neg_int(ev.get("output_tokens")),
                        "cached_tokens": _coerce_non_neg_int(ev.get("cached_tokens")),
                        "cost_usd": _coerce_non_neg_float(raw_cost),
                        "cache_savings_usd": _coerce_non_neg_float(
                            ev.get("cache_savings_usd")
                        ),
                        "latency_ms": _coerce_non_neg_float(ev.get("latency_ms")),
                        "timestamp": ts_val,
                        "cache_hit": bool(ev.get("cache_hit", False)),
                    }
                )
            payload = {
                "events": normalized_events,
                "now_ts": resolved_now,
                "burn_rate_window_seconds": float(burn_rate_window_seconds),
                "burn_rate_alert_usd_per_hour": float(burn_rate_alert_usd_per_hour),
                "burn_rate_spike_multiplier": float(burn_rate_spike_multiplier),
                "baseline_usd_per_hour": float(baseline_usd_per_hour),
            }
            try:
                from fractalpus.autopilot.cross_os_proc import (
                    windows_silent_subprocess_kwargs,
                )

                proc = subprocess.run(
                    [str(binary), "aggregate"],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    timeout=10.0,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    parsed = json.loads(proc.stdout)
                    if isinstance(parsed, dict) and parsed.get("ok") is True:
                        parsed.setdefault("engine", "blood_s0")
                        parsed.setdefault(
                            "threshold_usd_per_hour",
                            round(max(0.0, float(burn_rate_alert_usd_per_hour)), 6),
                        )
                        return parsed
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
                pass

    return _aggregate_token_cost_and_burn_rate_python(
        events,
        now_ts=resolved_now,
        burn_rate_window_seconds=burn_rate_window_seconds,
        burn_rate_alert_usd_per_hour=burn_rate_alert_usd_per_hour,
        burn_rate_spike_multiplier=burn_rate_spike_multiplier,
        baseline_usd_per_hour=baseline_usd_per_hour,
    )


from fractalpus.budget.ledger_cells.settlement_rollup import (  # noqa: E402
    SettlementBucketRollup as SettlementBucketRollup,
    SettlementRollupReport as SettlementRollupReport,
    format_settlement_rollup_markdown as _format_settlement_rollup_markdown,
    rollup_settlement_events as _rollup_settlement_events,
    rollup_settlement_sqlite as _rollup_settlement_sqlite,
    settlement_rollup_to_dict as _settlement_rollup_to_dict,
)


def rollup_settlement_events(
    events: Sequence[Mapping[str, Any]],
    *,
    source: str = "events",
    fail_closed: bool = False,
) -> SettlementRollupReport:
    """Delegate settlement event rollup to the ``ledger_cells.settlement_rollup`` cell."""
    return _rollup_settlement_events(events, source=source, fail_closed=fail_closed)


def rollup_settlement_sqlite(
    db_path: str | Path,
    *,
    table: str = "reservations",
    fail_closed: bool = False,
) -> SettlementRollupReport:
    """Delegate read-only SQLite settlement rollup to the ``ledger_cells.settlement_rollup`` cell."""
    return _rollup_settlement_sqlite(db_path, table=table, fail_closed=fail_closed)


def settlement_rollup_to_dict(report: SettlementRollupReport) -> dict[str, Any]:
    """Delegate deterministic JSON dict serialization to ``ledger_cells.settlement_rollup``."""
    return _settlement_rollup_to_dict(report)


def format_settlement_rollup_markdown(report: SettlementRollupReport) -> str:
    """Delegate Markdown summary formatting to ``ledger_cells.settlement_rollup``."""
    return _format_settlement_rollup_markdown(report)
