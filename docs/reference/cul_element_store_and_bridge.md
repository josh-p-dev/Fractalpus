# Ghost Hands Element Store, Native Bridge, and Tiered Scheduler

Deterministic-first UI element indexing, framed local native messaging, tiered concurrency isolation, and fail-closed routing for the Computer Use Layer (`fractalpus.ghost_hands`).

## 1. Architecture Overview

The `fractalpus.ghost_hands` subsystem resolves UI actions through a strict `Tier 0 -> 1 -> 2 -> 3` escalation ladder (`CulTier`), preferring cached deterministic locators and structured trees before ever touching paid vision inference:

| Tier | Enum Member | Cost Domain | Description |
| :--- | :--- | :--- | :--- |
| `0` | `CACHED_LOCATOR` | Free (`$0.00`) | High-confidence SQLite FTS5/BM25F cached locator hit with valid viewport hash |
| `1` | `A11Y_TREE` | Free (`$0.00`) | Accessibility tree (UIA / AX) query |
| `2` | `STRUCTURED_DOM` | Free (`$0.00`) | Structured DOM query over an authorized local transport |
| `3` | `VISION_FALLBACK` | Paid budget | Visual fallback executed only when Tiers 0–2 miss and paid budget permits |

```mermaid
flowchart LR
    Req["UI Action Request"] --> Guard["Kill-Switch & Origin Pinning"]
    Guard --> T0["Tier 0: CACHED_LOCATOR (SQLite FTS5 / BM25F)"]
    T0 -- "hit (conf >= 0.80, valid viewport)" --> Done["Success (Free)"]
    T0 -- "miss / stale / low conf" --> T1["Tier 1: A11Y_TREE"]
    T1 -- "hit" --> Done
    T1 -- "miss" --> T2["Tier 2: STRUCTURED_DOM (NativeBridge)"]
    T2 -- "hit" --> Done
    T2 -- "miss" --> Budget{"Paid Budget Check"}
    Budget -- "available" --> T3["Tier 3: VISION_FALLBACK (Isolated Pool)"]
    Budget -- "exhausted" --> BE["BudgetExhaustedError"]
    T3 --> Done3["Success (Paid)"]
    Guard -- "TerminalUIError" --> Halt["Fail-Closed Halt (0 retries, 0 Tier-3)"]
    T0 -- "TerminalUIError" --> Halt
    T1 -- "TerminalUIError" --> Halt
    T2 -- "TerminalUIError" --> Halt
```

Terminal errors (`AuthGateError`, `BlockedOriginError`, `PermissionDeniedError`, `KillSwitchError`) bypass all retries and escalations immediately.

## 2. ElementStore (SQLite WAL + FTS5/BM25F)

Implemented in `fractalpus/ghost_hands/element_store.py` (`ElementStore`, `ElementRecord`, `ElementSearchHit`).

### Schema & Pragmas

Each connection is opened with `isolation_level=None` (explicit transaction control) and configured with:

- `PRAGMA journal_mode=WAL` (file-backed stores; skipped for `:memory:`)
- `PRAGMA synchronous=NORMAL`
- `PRAGMA busy_timeout=5000` (configurable via `busy_timeout_ms`)
- `PRAGMA temp_store=MEMORY`

Two tables are kept synchronized on every `upsert()` inside a `BEGIN IMMEDIATE` transaction with bounded jittered exponential backoff retries (`max_busy_retries=40`, per-attempt sleep capped around `50ms` with `0.5–1.5x` jitter) on SQLite `locked`/`busy` errors:

- **`ui_elements_meta`**: `id`, `app_origin`, `route_pattern`, `element_key`, `role_tag`, `attrs`, `visible_text`, `bbox_json`, `viewport_hash`, `locator_json`, `use_count`, `fail_count`, `demoted`, `last_verified_at` with `UNIQUE(app_origin, route_pattern, element_key)`.
- **`ui_elements_fts`**: FTS5 virtual table over `(role_tag, attrs, visible_text)`, synchronized by explicit `rowid = ui_elements_meta.id` (`DELETE` + `INSERT` on upsert).

On conflict, `upsert()` preserves existing `use_count`, `fail_count`, and `demoted` counters while refreshing element metadata, bbox, viewport hash, locator, and `last_verified_at`.

### BM25F Ranking & Clarity Confidence Gate

Queries are tokenized on whitespace, double-quote escaped, and joined with `OR` for safe FTS5 `MATCH` execution. `search()` computes:

```sql
bm25(ui_elements_fts, 5.0, 3.0, 1.0) AS raw_bm25
```

Weights emphasize structural identity over prose:

- `role_tag`: `5.0`
- `attrs`: `3.0`
- `visible_text`: `1.0`

Because SQLite's `bm25()` returns negative values (more negative = stronger match), scores are negated to non-negative values (`max(0.0, -raw_bm25)`). Top-hit clarity measures separation from the runner-up:

- Single hit with `s1 > 0.0`: `gap_top2 = 1.0` (otherwise `0.0`)
- Multiple hits with `s1 > 0.0`: `gap_top2 = clamp((s1 - s2) / s1, 0.0, 1.0)` (otherwise `0.0`)
- `clarity_score = confidence = math.sqrt(gap_top2)` (so an exact tie yields `0.0`, while a unique positive match yields `1.0`)

Non-top hits in the returned list receive `gap_top2 = 0.0`, `clarity_score = 0.0`, and `confidence = 0.0`.

### Tier-0 Lookup, Viewport Invalidation & Demotion

- **`lookup_tier0(query, *, app_origin, route_pattern, viewport_hash, min_confidence=0.80)`** returns the top hit only if all gates pass:
  1. `not top.record.demoted`
  2. `top.record.fail_count < self.max_fail_count` (default `max_fail_count=2`)
  3. `top.record.viewport_hash == viewport_hash`
  4. `top.bbox_valid` is `True` (stored bbox is non-`None` and viewport matches)
  5. `top.confidence >= min_confidence`
- **Viewport hash invalidation**: `get(..., viewport_hash=...)` and `search(..., viewport_hash=...)` set `record.bbox = None` and `bbox_valid = False` whenever `stored_vp != viewport_hash`.
- **Staleness demotion**: `record_failure()` increments `fail_count` and sets `demoted = 1` once `fail_count >= max_fail_count`. `record_success()` increments `use_count`, resets `fail_count = 0` and `demoted = 0`, and refreshes `last_verified_at`.

## 3. NativeBridge Framing & Origin Pinning

Implemented in `fractalpus/ghost_hands/native_bridge.py` (`NativeBridge`, `normalize_origin`, `encode_frame`, `decode_frame`).

### Binary Length-Prefixed Framing

- **Header**: 4-byte unsigned little-endian `uint32` (`FRAME_HEADER_STRUCT = struct.Struct("<I")`).
- **Body**: Compact UTF-8 JSON object (`dict`) serialized with `separators=(",", ":")`, `ensure_ascii=False`, `allow_nan=False`.
- **Size limit**: `MAX_MSG_BYTES = 1024 * 1024` (1 MiB), enforced on both outbound `encode_frame()` and inbound `decode_frame()` calls. Oversized frames raise `BridgeFrameSizeError`.
- **Backpressure**: `DEFAULT_MAX_PENDING = 32` concurrent in-flight calls. Exceeding `max_pending` fails fast with `BridgeBackpressureError` rather than buffering unbounded requests.
- **Sync / Async API**: `call()` runs synchronously; `acall()` validates the origin/frame, acquires a pending slot, and dispatches via `asyncio.to_thread(...)`.

### Strict Origin Normalization & Pinning

`normalize_origin(origin)` rejects non-strings, empty strings, whitespace or ASCII control characters (`ord(ch) < 0x20` or `0x7F`), malformed URLs, non-HTTP/HTTPS schemes, embedded userinfo (`username`/`password`), missing hostnames, and out-of-range ports (`1..65535`). Valid hostnames are lowercased (IPv6 literals bracketed) and default ports (`http:80`, `https:443`) are stripped.

`NativeBridge` pins an immutable `frozenset[str]` of normalized `allowed_origins` at construction and checks every outbound request via `validate_origin()`, raising `BlockedOriginError` on any mismatch or malformed origin.

## 4. Security & Budget Invariants

Defined in `fractalpus/ghost_hands/errors.py`:

- **Authorized local transport only**: `NativeBridge` operates solely over caller-supplied `stdin_stream`/`stdout_stream` stdio pipes or an in-process `transport_handler`. It opens zero TCP listening ports and performs zero shell execution or dynamic JS evaluation.
- **Fail-closed terminal errors**: Subclasses of `TerminalUIError` (`retryable = False`, `terminal = True`):
  - `AuthGateError` (`code="auth_gate"`)
  - `BlockedOriginError` (`code="blocked_origin"`)
  - `PermissionDeniedError` (`code="permission_denied"`)
  - `KillSwitchError` (`code="kill_switch"`)
  
  When raised, execution halts immediately with zero retries, zero tier escalations, and zero Tier-3 vision calls.
- **Retryable errors**: `RetryableUIError` (`StaleLocatorError`, `TransientUIError`) set `retryable = True`, `terminal = False`.
- **Free-tier budget isolation**: `BudgetExhaustedError` (`code="budget_exhausted"` default; `PoolScheduler` sets `code="BUDGET_EXHAUSTED"`, `retryable = False`, `terminal = False`, `blocks_paid_tier_only = True`). With `paid_budget_usd = 0.0`, Tiers 0–2 execute normally at zero cost; any Tier-3 attempt raises `BudgetExhaustedError` without being swallowed as a retryable UI error.
- **Predicates**: `is_terminal_error()`, `is_retryable_error()`, and `is_budget_error()` provide uniform classification across layers.

## 5. PoolScheduler Isolation & Control Plane

Implemented in `fractalpus/ghost_hands/pool_scheduler.py` (`PoolScheduler`, `TierLease`).

### Tier Concurrency Isolation

`PoolScheduler` enforces two separate `threading.BoundedSemaphore` pools so slow or stalled Tier-3 vision requests cannot head-of-line block deterministic Tier 0–2 traffic:

- `tier0_2_slots`: default `128` (enforced minimum `>= 100`)
- `tier3_vision_slots`: default `8` (enforced minimum `>= 1`)

### SQLite WAL Fencing Leases

Every `execute()` / `aexecute()` call acquires a `TierLease` backed by SQLite WAL (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`) inside a `BEGIN IMMEDIATE` transaction (up to `_MAX_TX_RETRIES = 8` with bounded jittered backoff):

- **`pool_meta`**: stores `next_fencing_token`, incremented monotonically on every lease grant.
- **`pool_leases`**: `lease_id`, `worker_id`, `app_origin`, `tier`, `fencing_token` (`UNIQUE`), `acquired_at`, `expires_at`, `released`. Expired un-released leases are swept (`released = 1`) during acquisition, and leases are released in a `finally` block.

### Per-App Circuit Breaker, Kill Switch & Budget Ledger

- **Circuit breaker**: Per-`app_origin` state machine:
  - `CLOSED` -> `OPEN` after `circuit_breaker_threshold` (default `5`) non-terminal failures.
  - `OPEN` -> raises `CulError(..., code="CIRCUIT_OPEN")` until `circuit_breaker_cooldown_sec` (default `30.0s`) elapses, then transitions to `HALF_OPEN`.
  - `HALF_OPEN` -> `CLOSED` on success (`record_app_success`), or immediately back to `OPEN` on failure (`record_app_failure`).
  - Terminal errors increment `terminal_errors` stats and propagate immediately without tripping the circuit breaker.
- **Kill switch**: Optional `kill_switch: Callable[[], bool]` checked both before acquiring a semaphore and immediately after acquiring the semaphore (before leasing/running); active switch raises `KillSwitchError(..., code="KILL_SWITCH_ACTIVE")`.
- **Paid budget ledger**: For Tier 3 only, `execute()` atomically reserves `estimated_cost_usd` before acquiring a slot, commits it to `_paid_spent_usd` on success, and refunds it on any error/cancellation (`remaining_paid_budget_usd = max(0.0, budget - spent - reserved)`). Tiers 0–2 always reserve `0.0`.

## 6. Integration with `ModalityRouter` and `CulSessionPool`

### Plugging into G-2 `ModalityRouter` (Unmodified)

`fractalpus/modality_router.py` routes requests in strict `DEFAULT_MODALITY_ORDER`:

`CLI_API -> BROWSER_DOM_UIA -> CUL_DIRTY_TILE_VISION -> SYSTEM2_LLM`

`make_modality_router_adapters(cul_router, ...)` registers two adapters into `ModalityRouter` without modifying `fractalpus/modality_router.py`:

- **`ModalityTier.BROWSER_DOM_UIA`**: executes Ghost Hands Tiers `0–2` at `$0.00` paid cost.
- **`ModalityTier.CUL_DIRTY_TILE_VISION`**: executes Ghost Hands Tier `3` only under the paid budget.

Because `ModalityRouter.route()` catches adapter exceptions and continues to subsequent tiers, the adapter pair maintains a **bounded per-`task_id` terminal-error latch**. If `BROWSER_DOM_UIA` encounters a `TerminalUIError`, it records the latch for that `task_id` so the subsequent `CUL_DIRTY_TILE_VISION` adapter immediately aborts fail-closed without ever invoking Tier 3.

### Relationship to B-2 `CulSessionPool`

`fractalpus/ghost_hands_pool.py` and `fractalpus/ghost_hands/pool_scheduler.py` own complementary control-plane responsibilities:

| Component | Module | Responsibility |
| :--- | :--- | :--- |
| `CulSessionPool` | `fractalpus/ghost_hands_pool.py` | Isolated/exclusive session backend handles (`headless_browser_cdp`, `virtual_display_container`, `local_desktop_exclusive`), OS-level host desktop lock file, monotonic TTL expiry, kill-switch handle revocation, and durable JSONL action telemetry |
| `PoolScheduler` | `fractalpus/ghost_hands/pool_scheduler.py` | Tier `0–2` vs Tier `3` concurrency semaphores, SQLite WAL fencing leases, per-app circuit breakers, and Tier-3 paid budget reservation/commit/refund |

## 7. Acceptance Test Matrix

The falsifiable acceptance suite in `tests/test_cul_element_store_bridge.py` verifies five core guarantees:

1. **ElementStore ranking, viewport invalidation, and demotion**: BM25F weighting `(5.0, 3.0, 1.0)`, `sqrt(gap_top2)` clarity gating (`1.0` unique hit, `0.0` tie), `lookup_tier0()` gates (`confidence >= 0.80`), `bbox=None` invalidation on viewport mismatch, and demotion at `fail_count >= max_fail_count` with reset on `record_success()`.
2. **NativeBridge framing, limits, and origin pinning**: 4-byte little-endian `uint32` framing round-trip, `BridgeFrameSizeError` at `> MAX_MSG_BYTES`, `BridgeBackpressureError` when exceeding `max_pending`, and strict `normalize_origin()` / allowlist rejection with `BlockedOriginError`.
3. **Fail-closed terminal errors**: `AuthGateError`, `BlockedOriginError`, `PermissionDeniedError`, and `KillSwitchError` halt immediately with zero retries, zero escalations, and zero Tier-3 calls (including through the `ModalityRouter` per-`task_id` terminal-error latch).
4. **Free-tier budget isolation**: `$0.00` paid budget permits Tiers `0–2` to succeed while rejecting Tier `3` with `BudgetExhaustedError` (never swallowed as retryable).
5. **PoolScheduler isolation, leases, and circuit breaker**: Tier-3 saturation does not block Tier `0–2` execution, `pool_meta` / `pool_leases` emit strictly monotonic fencing tokens, and per-app circuit breakers transition `CLOSED -> OPEN -> HALF_OPEN -> CLOSED / OPEN`.
