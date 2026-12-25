# Budget Ledger and Resilience Primitives

Pure-standard-library documentation for `fractalpus.budget` (`BudgetLedger`) and `fractalpus.infra` (`CircuitRegistry` / `CircuitBreaker`).

- `fractalpus.budget` provides an atomic, multi-thread and multi-process-safe SQLite-backed budget ledger with reserve/commit/rollback leases, time-windowed spend accounting, and TTL reaping.
- `fractalpus.infra` provides a thread-safe and async-safe circuit breaker registry with a 3-class error taxonomy (`TRANSIENT`, `RATE_LIMIT`, `PERMANENT`), per-key quarantine/backoff, and atomic half-open probe admission.

---

## 1. Architecture & Concurrency Model

### 1.1 `fractalpus.budget` (`SQLite WAL` + `BEGIN IMMEDIATE`)

`BudgetLedger` persists all state in a single SQLite database file configured in write-ahead logging (WAL) mode:

- **PRAGMAs on initialization (`_init_db`):**
  - `PRAGMA busy_timeout=<busy_timeout_ms>;` (default `30000`)
  - `PRAGMA journal_mode=WAL;`
  - `PRAGMA synchronous=NORMAL;`
- **Connection management:**
  - Each thread lazily opens its own `sqlite3.Connection` stored in `threading.local()` with `isolation_level=None` (autocommit disabled in favor of explicit transactions), `check_same_thread=False`, and `sqlite3.Row` row factory.
  - All open connections are tracked in a lock-guarded set (`_conns_lock` + `_conns`) so `close()` cleanly closes every thread's connection. Calling methods after `close()` raises `BudgetLedgerError("BudgetLedger is closed")`.
- **Write serialization (`_run_write_txn`):**
  - Every mutating operation (`set_cap`, `reserve`, `commit`, `rollback`, `reap_expired`, `active_reserved`, `snapshot`) runs inside an explicit `BEGIN IMMEDIATE` / `COMMIT` transaction.
  - On any exception after `BEGIN IMMEDIATE`, `_rollback_quietly` issues `ROLLBACK` (ignoring `"no transaction is active"`).
  - If SQLite raises a busy/locked `OperationalError` (message contains `"locked"` or `"busy"`, or `sqlite_errorcode` is in `{5, 6, 261, 262, 517, 773}`), the transaction is retried up to `max_busy_retries` (default `120`) with jittered exponential backoff:
    - `base = min(0.25, 0.002 * (1.35 ** min(attempt, 20)))`
    - sleeps `random.uniform(0.5 * base, 1.5 * base)` seconds.
- **Read path (`_run_read`):**
  - `current_spend()` executes without `BEGIN IMMEDIATE`, retrying busy/locked `OperationalError` with the same jittered backoff.
- **Exact decimal storage:**
  - Monetary values are converted via `Decimal(str(float_value))` and stored as trimmed `TEXT` strings (`_format_decimal`) to avoid binary floating-point drift across repeated additions.
- **Async boundary:**
  - `BudgetLedger.lease()` is an `@asynccontextmanager` that offloads `self.reserve(...)` and automatic `ctx.rollback(...)` to worker threads via `asyncio.to_thread`, never blocking the event loop on SQLite locks or retries.
  - Manual `ctx.commit(actual_usd)` and `ctx.rollback(reason)` on `LeaseContext` are synchronous methods.
- **Schema:**
  - `scope_caps(scope_key PRIMARY KEY, cap_usd, window_seconds)`
  - `reservations(reservation_id PRIMARY KEY, agent_id, scope_key, window_id, estimated_usd, actual_usd, overage_usd, refund_usd, state, lease_ttl_s, created_at, expires_at, committed_at, rolled_back_at, expired_at, rollback_reason)` with `state CHECK(state IN ('RESERVED','COMMITTED','ROLLED_BACK','EXPIRED'))`
  - `window_spend(scope_key, window_id, spent_usd, PRIMARY KEY (scope_key, window_id))`
  - Indexes: `idx_reservations_scope_window_state` on `(scope_key, window_id, state)` and `idx_reservations_state_expires` on `(state, expires_at)`.

### 1.2 `fractalpus.infra` (Single `CircuitRegistry` + Single `threading.RLock`)

`CircuitRegistry` owns all circuit breaker state in memory inside a single `_entries: dict[str, _CircuitEntry]` dictionary guarded by a single `threading.RLock` (`self._lock`).

- **Thin handles:** `CircuitBreaker` instances hold only `(registry, name)` and delegate every read, write, and execution helper to the registry's shared lock and state.
- **No lock held across `await` or user callbacks:**
  - `call()`, `acall()`, `guard()`, and `aguard()` acquire the lock only briefly inside `acquire()`, `record_success()`, `record_failure()`, and `release_without_outcome()`.
  - The user callable or `with`/`async with` body always executes outside the lock, so slow I/O, nested calls, or concurrent async tasks never deadlock or serialize on the registry lock.
- **Cancellation safety:**
  - In `call()`, `acall()`, `guard()`, and `aguard()`, `Exception` subclasses are classified and recorded via `record_failure()`.
  - Non-`Exception` `BaseException` subclasses (such as `asyncio.CancelledError`, `KeyboardInterrupt`, or `SystemExit`) call `release_without_outcome(permit)` so half-open probe slots are returned without falsely counting as a failure or tripping the circuit.
- **Injectable clock and RNG:**
  - `CircuitRegistry(clock=time.monotonic, rng=None)` accepts deterministic fakes for unit tests without monkeypatching.

---

## 2. Core Invariants

1. **Zero aggregate overspend on admission:**
   - Inside `BEGIN IMMEDIATE`, `reserve()` reaps expired leases for `scope_key`, resolves the effective cap and window, and rejects the request with `InsufficientBudgetError` whenever:
     ```text
     spent_usd + active_reserved_usd + estimated_usd > cap_usd
     ```
   - Because concurrent writers serialize on `BEGIN IMMEDIATE`, aggregate reserved + spent budget in a `(scope_key, window_id)` bucket cannot exceed `cap_usd` during admission.
   - *Note:* `commit()` records post-hoc `actual_usd` and does not reject overages (`actual_usd > estimated_usd`); it records the difference in `CommitReceipt.overage_usd` (or `refund_usd` when `actual_usd < estimated_usd`).

2. **Exact single-count spend across window rollovers:**
   - `window_id` is `"global"` when `window_seconds` is `None`, or `f"w:{int(now_ts // float(window_seconds))}"` otherwise.
   - Each reservation stores its `window_id` at `reserve()` time. When `commit()` runs—even after a window boundary has elapsed—it updates `window_spend` for that reservation's original `window_id`.
   - The conditional update `WHERE reservation_id = ? AND state = 'RESERVED'` ensures each reservation can be committed at most once; double commits raise `ReservationStateError`.
   - `current_spend(scope_key, include_all_windows=False)` reads only the active window; pass `include_all_windows=True` to sum across all historical windows.

3. **Lease TTL reaping & auto-rollback:**
   - `_reap_expired_in_txn` transitions any `RESERVED` row with `expires_at <= now_ts` to `EXPIRED` (setting `expired_at = now_ts`).
   - Reaping runs automatically inside `reserve()`, `reap_expired()`, `active_reserved()`, and `snapshot()`.
   - `sync_lease()` and `lease()` automatically roll back any reservation that has neither been committed nor rolled back on exit, with reason `"exception"` if an exception escaped or `"uncommitted_exit"` on normal exit. When a lease was already rolled back or expired before exit, `rollback()` returns `False` (it does not raise `ReservationStateError`).

4. **3-class `ErrorClass` taxonomy:**
   - `classify_error(exc=None, *, status_code=None)` evaluates signals in strict precedence order:
     1. Explicit `status_code` argument (if `int` and not `bool`), else extracted from `exc.status_code`, `exc.status`, `exc.code`, or `exc.response.status_code`:
        - `429` -> `ErrorClass.RATE_LIMIT`
        - `401`, `402`, `403` -> `ErrorClass.PERMANENT`
        - `408` or `500 <= code < 600` -> `ErrorClass.TRANSIENT`
     2. `exc is None` -> `ErrorClass.TRANSIENT`
     3. `isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError))` -> `ErrorClass.TRANSIENT`
     4. Lowercase `f"{type(exc).__name__} {exc}"`:
        - Matches `\b429\b` or any of `"rate limit"`, `"rate_limit"`, `"too many requests"`, `"throttl"`, `"retry-after"`, `"retry_after"` -> `ErrorClass.RATE_LIMIT` (checked before permanent phrases so throttling is never misclassified as permanent).
        - Matches any of `"insufficient_quota"`, `"billing"`, `"account suspended"`, `"invalid api key"`, `"unauthorized"`, `"forbidden"`, `"payment required"` -> `ErrorClass.PERMANENT`
     5. Fallback -> `ErrorClass.TRANSIENT`.
   - **Breaker accounting per class:**
     - `TRANSIENT`: increments `consecutive_failures`; opens circuit when `CLOSED` and `consecutive_failures >= failure_threshold`, or re-opens immediately when `HALF_OPEN` (for a matching epoch permit or `permit=None`). Never marks permanently failed.
     - `RATE_LIMIT`: increments `rate_limit_streak` (per-key if `key` is given, else circuit-level) and sets exponential backoff cooldown with jitter:
       `raw = min(rate_limit_max_backoff_s, rate_limit_base_backoff_s * (2 ** max(0, streak - 1)))`
       `delay = max(retry_after_s_if_larger, max(0.0, raw + raw * rate_limit_jitter_ratio * rng.random()))`.
       Auto-recovers once cooldown expires. Never marks permanently failed.
     - `PERMANENT`: immediately sets `permanently_failed = True` on the specific `key` (or whole circuit if `key is None`) until `reset()` is called.

5. **Atomic half-open probe admission:**
   - When an `OPEN` circuit's `opened_at + timeout_s <= now`, `acquire()` transitions it atomically to `HALF_OPEN`, clears `in_flight_probe_ids`, resets `half_open_in_flight = 0` and `half_open_successes = 0`, and increments `half_open_epoch`.
   - Only up to `config.half_open_max_calls` concurrent probes are granted in `HALF_OPEN`; additional callers receive `CircuitOpenError` with `state=CircuitState.HALF_OPEN` and `reason="half-open probe limit reached"`.
   - Every `CallPermit` carries `_probe_id` and `_epoch`. Outcomes from stale epochs are ignored when releasing probe slots or updating `HALF_OPEN` transitions, preventing delayed responses from corrupting a newer recovery cycle.
   - Once `half_open_successes >= config.success_threshold`, the circuit transitions atomically back to `CLOSED` and increments `half_open_epoch`.

### Known Implementation Caveats

- `CircuitConfig.permanent_threshold` is accepted and validated (`None` or integer `>= 1`; `CircuitConfig.for_provider()` defaults it to `10`), **but it is not currently checked in `CircuitRegistry.record_failure()`**. A single `ErrorClass.PERMANENT` immediately quarantines the key or circuit, and `TRANSIENT` failures never escalate to permanent failure.
- `BudgetLedger.rollback(reservation_id, reason="")` does not accept a `now` override parameter (unlike `reserve`, `commit`, `reap_expired`, `current_spend`, `active_reserved`, and `snapshot`).

---

## 3. API Reference

### 3.1 `fractalpus.budget`

All public symbols exported by `fractalpus.budget.__all__`:

#### Exceptions

| Class | Base | Description |
| --- | --- | --- |
| `BudgetLedgerError` | `Exception` | Base exception for budget ledger errors (also raised when operating on a closed ledger). |
| `InsufficientBudgetError` | `BudgetLedgerError` | Raised when `spent + active_reserved + estimated > cap`. |
| `ReservationNotFoundError` | `BudgetLedgerError` | Raised when `reservation_id` does not exist in `reservations`. |
| `ReservationStateError` | `BudgetLedgerError` | Raised on invalid state transitions (e.g., committing a non-`RESERVED` row, rolling back a `COMMITTED` row, or concurrent state change). |

#### Dataclasses & Context Objects

| Type | Modifiers | Fields / Properties & Defaults |
| --- | --- | --- |
| `ReservationHandle` | `@dataclass(frozen=True, slots=True)` | `reservation_id: str`, `agent_id: str`, `scope_key: str`, `estimated_usd: float`, `lease_ttl_s: float`, `expires_at: float`, `window_id: str` |
| `CommitReceipt` | `@dataclass(frozen=True, slots=True)` | `reservation_id: str`, `scope_key: str`, `estimated_usd: float`, `actual_usd: float`, `overage_usd: float`, `refund_usd: float`, `spent_usd_after: float`, `window_id: str` |
| `BudgetSnapshot` | `@dataclass(frozen=True, slots=True)` | `scope_key: str`, `window_id: str`, `cap_usd: float`, `spent_usd: float`, `active_reserved_usd: float`, `available_usd: float` |
| `LeaseContext` | class | `__init__(self, ledger: BudgetLedger, handle: ReservationHandle) -> None`; properties `handle -> ReservationHandle`, `reservation_id -> str`; methods `commit(self, actual_usd: float) -> CommitReceipt`, `rollback(self, reason: str = "") -> bool` |

#### `BudgetLedger`

| Method | Signature | Description |
| --- | --- | --- |
| `__init__` | `(self, db_path: Path \| str, *, default_cap_usd: float \| None = None, window_seconds: float \| None = None, busy_timeout_ms: int = 30000, max_busy_retries: int = 120) -> None` | Creates parent directories if needed and initializes the SQLite WAL schema. |
| `set_cap` | `(self, scope_key: str, cap_usd: float, *, window_seconds: float \| None = None) -> None` | Upserts the budget cap and optional window duration for `scope_key`. Passing `window_seconds=None` persists `"global"` authoritatively (never falling back to client defaults). `reserve(..., cap_usd=...)` cannot raise an already-persisted cap (`min(persisted_cap, cap_usd)`). |
| `reserve` | `(self, agent_id: str, scope_key: str, estimated_usd: float, lease_ttl_s: float = 60.0, *, cap_usd: float \| None = None, now: float \| None = None) -> ReservationHandle` | Reaps expired leases for `scope_key`, checks remaining budget, and inserts a `'RESERVED'` lease. Raises `ValueError` if no cap is configured, or `InsufficientBudgetError` if over cap. |
| `commit` | `(self, reservation_id: str, actual_usd: float, *, now: float \| None = None) -> CommitReceipt` | Transitions a `'RESERVED'` lease to `'COMMITTED'`, updates `window_spend` for its stored `window_id`, and returns a `CommitReceipt`. Atomically checks `expires_at <= now_ts` inside the transaction, marks expired rows `'EXPIRED'`, commits that state change, and raises `ReservationStateError`. |
| `rollback` | `(self, reservation_id: str, reason: str = "") -> bool` | Transitions a `'RESERVED'` lease to `'ROLLED_BACK'` (returns `True`). Returns `False` if already `'ROLLED_BACK'` or `'EXPIRED'`. Raises `ReservationStateError` if `'COMMITTED'`. |
| `reap_expired` | `(self, scope_key: str \| None = None, *, now: float \| None = None) -> int` | Marks expired `'RESERVED'` leases (`expires_at <= now`) as `'EXPIRED'` and returns the updated row count. |
| `current_spend` | `(self, scope_key: str, *, include_all_windows: bool = False, now: float \| None = None) -> float` | Returns committed spend for the current window, or summed across all windows if `include_all_windows=True`. |
| `active_reserved` | `(self, scope_key: str, *, now: float \| None = None) -> float` | Reaps expired leases for `scope_key` and returns total `estimated_usd` of remaining `'RESERVED'` leases in the current window. |
| `snapshot` | `(self, scope_key: str, *, now: float \| None = None) -> BudgetSnapshot` | Reaps expired leases for `scope_key` and returns a consistent `BudgetSnapshot` (`available_usd = max(0.0, cap - spent - active)`). Raises `ValueError` if no cap is configured. |
| `sync_lease` | `@contextmanager (self, agent_id: str, scope_key: str, estimated_usd: float, lease_ttl_s: float = 60.0, *, cap_usd: float \| None = None) -> Iterator[LeaseContext]` | Reserves a lease and yields a `LeaseContext`, auto-rolling back if not committed or explicitly rolled back on exit. |
| `lease` | `@asynccontextmanager async (self, agent_id: str, scope_key: str, estimated_usd: float, lease_ttl_s: float = 60.0, *, cap_usd: float \| None = None) -> AsyncIterator[LeaseContext]` | Async variant of `sync_lease()` offloading `reserve` and auto-`rollback` via `asyncio.to_thread`. On cancellation during `reserve()`, shields and drains the acquisition thread and rolls back any acquired handle before propagating `CancelledError`. |
| `close` | `(self) -> None` | Marks the ledger closed and closes all tracked thread-local SQLite connections. |
| `__enter__` / `__exit__` | `(self) -> BudgetLedger` / `(self, exc_type: object, exc: object, tb: object) -> None` | Context manager protocol delegating `__exit__` to `close()`. |

---

### 3.2 `fractalpus.infra`

All public symbols exported by `fractalpus.infra.__all__`:

#### Enums & Exceptions

| Type | Base / Values | Description |
| --- | --- | --- |
| `ErrorClass` | `str, Enum` | `TRANSIENT = "transient"`, `RATE_LIMIT = "rate_limit"`, `PERMANENT = "permanent"` |
| `CircuitState` | `str, Enum` | `CLOSED = "closed"`, `OPEN = "open"`, `HALF_OPEN = "half_open"` |
| `CircuitOpenError` | `Exception` | `__init__(self, name: str, state: CircuitState, *, key: str \| None = None, retry_after_s: float = 0.0, permanently_failed: bool = False, reason: str = "") -> None`. Attributes: `name`, `state`, `key`, `retry_after_s` (clamped `>= 0.0`), `permanently_failed` (`bool`), `reason`. |

#### Dataclasses

| Type | Modifiers | Fields & Defaults |
| --- | --- | --- |
| `CircuitConfig` | `@dataclass(frozen=True)` | `failure_threshold: int = 5`, `timeout_s: float = 30.0`, `half_open_max_calls: int = 1`, `success_threshold: int = 1`, `permanent_threshold: int \| None = None`, `rate_limit_base_backoff_s: float = 1.0`, `rate_limit_max_backoff_s: float = 60.0`, `rate_limit_jitter_ratio: float = 0.2`. Classmethods: `for_provider(cls, timeout_s: float = 300.0, half_open_max_calls: int = 1, permanent_threshold: int \| None = 10, failure_threshold: int = 5, **kwargs: Any) -> CircuitConfig`, `for_operation(cls, timeout_s: float = 30.0, half_open_max_calls: int = 3, permanent_threshold: int \| None = None, failure_threshold: int = 5, **kwargs: Any) -> CircuitConfig`. |
| `CallPermit` | `@dataclass(frozen=True)` | `name: str`, `key: str \| None`, `state_at_acquire: CircuitState`, `is_half_open_probe: bool` (plus internal `_probe_id: int \| None = None` and `_epoch: int = 0`, excluded from `repr` and comparisons). |
| `CircuitSnapshot` | `@dataclass(frozen=True)` | `name: str`, `state: CircuitState`, `consecutive_failures: int`, `half_open_in_flight: int`, `permanently_failed: bool`, `cooldown_remaining_s: float`, `key_states: dict[str, dict[str, object]]` (per-key dict has keys `"permanently_failed"`, `"rate_limit_streak"`, `"cooldown_remaining_s"`, `"cooldown_until"`). |

#### Helper Functions

| Function | Signature | Description |
| --- | --- | --- |
| `classify_error` | `(exc: BaseException \| None = None, *, status_code: int \| None = None) -> ErrorClass` | Classifies an exception and/or HTTP status code into `TRANSIENT`, `RATE_LIMIT`, or `PERMANENT`. |

#### `CircuitRegistry`

| Method | Signature | Description |
| --- | --- | --- |
| `__init__` | `(self, *, clock: Callable[[], float] = time.monotonic, rng: random.Random \| None = None) -> None` | Creates a registry with a single `threading.RLock`, optional clock, and optional RNG. |
| `register` | `(self, name: str, config: CircuitConfig) -> CircuitBreaker` | Creates or updates a circuit's `CircuitConfig` and returns a bound `CircuitBreaker`. |
| `get` | `(self, name: str, config: CircuitConfig \| None = None) -> CircuitBreaker` | Returns a bound `CircuitBreaker`, registering with `config` (or default `CircuitConfig()`) if absent. |
| `acquire` | `(self, name: str, *, key: str \| None = None) -> CallPermit` | Grants a `CallPermit` (transitioning `OPEN` -> `HALF_OPEN` if `timeout_s` has elapsed) or raises `CircuitOpenError`. Keyed `acquire()` enforces both circuit-wide and key-level rate-limit cooldowns. |
| `record_success` | `(self, name: str, *, key: str \| None = None, permit: CallPermit \| None = None) -> None` | Releases probe slot (half-open permits are strictly single-use), resets failure/rate-limit streaks using generation checks so stale successes cannot clear newer cooldowns, and closes `HALF_OPEN` once `success_threshold` is met. |
| `record_failure` | `(self, name: str, error_class: ErrorClass, *, key: str \| None = None, retry_after_s: float \| None = None, permit: CallPermit \| None = None) -> None` | Releases probe slot and applies `TRANSIENT`, `RATE_LIMIT` (preserving `max(existing_deadline, now + delay)`), or `PERMANENT` accounting. |
| `release_without_outcome` | `(self, permit: CallPermit) -> None` | Releases a half-open probe slot without recording success or failure. |
| `snapshot` | `(self, name: str) -> CircuitSnapshot` | Returns a defensive point-in-time `CircuitSnapshot`. |
| `is_permanently_failed` | `(self, name: str, *, key: str \| None = None) -> bool` | Returns `True` if the circuit or specified `key` is quarantined as permanently failed. |
| `state` | `(self, name: str) -> CircuitState` | Returns the current `CircuitState` (`CLOSED` if unregistered). |
| `reset` | `(self, name: str, *, key: str \| None = None) -> None` | Resets a single `key` (removing its `_KeyState`) or resets the entire circuit to `CLOSED` and clears all keys. |
| `call` | `(self, name: str, fn: Callable[..., _T], *args: Any, key: str \| None = None, classifier: Callable[[BaseException], ErrorClass] = classify_error, **kwargs: Any) -> _T` | Executes a synchronous callable guarded by `name`. |
| `acall` | `async (self, name: str, fn: Callable[..., Awaitable[_T]], *args: Any, key: str \| None = None, classifier: Callable[[BaseException], ErrorClass] = classify_error, **kwargs: Any) -> _T` | Executes an async callable guarded by `name`. |
| `guard` | `@contextmanager (self, name: str, *, key: str \| None = None, classifier: Callable[[BaseException], ErrorClass] = classify_error) -> Iterator[CallPermit]` | Synchronous context manager guarding a block with `name`. |
| `aguard` | `@asynccontextmanager async (self, name: str, *, key: str \| None = None, classifier: Callable[[BaseException], ErrorClass] = classify_error) -> AsyncIterator[CallPermit]` | Async context manager guarding a block with `name`. |

#### `CircuitBreaker`

Bound handle returned by `CircuitRegistry.register()` / `CircuitRegistry.get()`. All methods delegate to the parent registry for `self.name`:

| Member | Signature |
| --- | --- |
| `__init__` | `(self, registry: CircuitRegistry, name: str) -> None` |
| `name` (property) | `-> str` |
| `config` (property) | `-> CircuitConfig` |
| `acquire` | `(self, *, key: str \| None = None) -> CallPermit` |
| `record_success` | `(self, *, key: str \| None = None, permit: CallPermit \| None = None) -> None` |
| `record_failure` | `(self, error_class: ErrorClass, *, key: str \| None = None, retry_after_s: float \| None = None, permit: CallPermit \| None = None) -> None` |
| `release_without_outcome` | `(self, permit: CallPermit) -> None` |
| `snapshot` | `(self) -> CircuitSnapshot` |
| `is_permanently_failed` | `(self, *, key: str \| None = None) -> bool` |
| `state` | `(self) -> CircuitState` |
| `reset` | `(self, *, key: str \| None = None) -> None` |
| `call` | `(self, fn: Callable[..., _T], *args: Any, key: str \| None = None, classifier: Callable[[BaseException], ErrorClass] = classify_error, **kwargs: Any) -> _T` |
| `acall` | `async (self, fn: Callable[..., Awaitable[_T]], *args: Any, key: str \| None = None, classifier: Callable[[BaseException], ErrorClass] = classify_error, **kwargs: Any) -> _T` |
| `guard` | `(self, *, key: str \| None = None, classifier: Callable[[BaseException], ErrorClass] = classify_error)` |
| `aguard` | `(self, *, key: str \| None = None, classifier: Callable[[BaseException], ErrorClass] = classify_error)` |

---

## 4. Usage Examples

Each example below is self-contained and cleans up its temporary SQLite database automatically.

### 4.1 Synchronous Lease + Circuit Breaker

```python
from pathlib import Path
import tempfile

from fractalpus.budget import BudgetLedger, InsufficientBudgetError
from fractalpus.infra import CircuitConfig, CircuitOpenError, CircuitRegistry


def fake_llm_call(prompt: str, *, fail_status: int | None = None) -> tuple[str, float]:
    if fail_status is not None:
        exc = RuntimeError(f"upstream HTTP {fail_status}")
        exc.status_code = fail_status  # type: ignore[attr-defined]
        raise exc
    return f"echo:{prompt}", 0.12


def main() -> None:
    registry = CircuitRegistry()
    breaker = registry.register(
        "model-provider",
        CircuitConfig.for_provider(failure_threshold=2, timeout_s=0.05),
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "ledger.sqlite"
        with BudgetLedger(db_path, default_cap_usd=1.00, window_seconds=3600.0) as ledger:
            ledger.set_cap("mission-alpha", cap_usd=0.50, window_seconds=3600.0)

            # Successful reserve -> call -> commit (with refund of unused estimate)
            with ledger.sync_lease("agent-1", "mission-alpha", estimated_usd=0.25) as lease:
                text, actual_cost = breaker.call(fake_llm_call, "hello", key="key-a")
                receipt = lease.commit(actual_cost)
                assert text == "echo:hello"
                assert receipt.refund_usd > 0.0

            # Auto-rollback when a guarded call raises
            try:
                with ledger.sync_lease("agent-1", "mission-alpha", estimated_usd=0.20):
                    breaker.call(fake_llm_call, "boom", fail_status=401, key="key-bad")
            except RuntimeError:
                pass

            assert breaker.is_permanently_failed(key="key-bad")
            assert not breaker.is_permanently_failed(key="key-a")

            # Quarantined key fails fast without spending budget
            try:
                breaker.acquire(key="key-bad")
            except CircuitOpenError as err:
                assert err.permanently_failed is True

            # Budget cap enforcement
            try:
                ledger.reserve("agent-1", "mission-alpha", estimated_usd=0.45)
            except InsufficientBudgetError:
                pass

            snap = ledger.snapshot("mission-alpha")
            assert snap.spent_usd == 0.12
            assert snap.active_reserved_usd == 0.0
            assert snap.available_usd == 0.38
            print("sync ok:", snap, breaker.snapshot())


if __name__ == "__main__":
    main()
```

### 4.2 Asynchronous Lease + Guarded Recovery

```python
import asyncio
from pathlib import Path
import tempfile

from fractalpus.budget import BudgetLedger
from fractalpus.infra import CircuitConfig, CircuitOpenError, CircuitRegistry, CircuitState


async def fake_async_call(should_fail: bool = False) -> tuple[str, float]:
    await asyncio.sleep(0.01)
    if should_fail:
        raise TimeoutError("request timed out")
    return "ok", 0.15


async def main() -> None:
    registry = CircuitRegistry()
    breaker = registry.register(
        "async-worker",
        CircuitConfig.for_operation(
            failure_threshold=1,
            timeout_s=0.05,
            half_open_max_calls=1,
            success_threshold=1,
        ),
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "async_ledger.sqlite"
        with BudgetLedger(db_path, default_cap_usd=2.00) as ledger:
            # First call times out -> lease auto-rolls back, circuit opens
            try:
                async with ledger.lease("worker-1", "job-1", estimated_usd=0.50):
                    await breaker.acall(fake_async_call, should_fail=True)
            except TimeoutError:
                pass

            assert breaker.state() is CircuitState.OPEN
            try:
                async with breaker.aguard():
                    await fake_async_call()
            except CircuitOpenError as err:
                assert err.state is CircuitState.OPEN

            # Wait for cooldown -> single half-open probe closes the circuit
            await asyncio.sleep(0.06)
            async with ledger.lease("worker-1", "job-1", estimated_usd=0.50) as lease:
                async with breaker.aguard():
                    result, cost = await fake_async_call(should_fail=False)
                receipt = await asyncio.to_thread(lease.commit, cost)
                assert result == "ok"
                assert receipt.actual_usd == 0.15

            assert breaker.state() is CircuitState.CLOSED
            print("async ok:", ledger.snapshot("job-1"), breaker.snapshot())


if __name__ == "__main__":
    asyncio.run(main())
```
