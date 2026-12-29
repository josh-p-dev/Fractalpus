# Ghost Hands Compounding Visual QA Engine

The Compounding Visual QA Engine (`fractalpus/ghost_hands/visual_qa_engine.py`) unifies the Ghost Hands modules into a deterministic, `$0`-first local visual and accessibility QA pipeline. It inspects local HTML/SVG artifacts and authorized loopback URLs using pure Python 3.10+ standard library dependencies, escalating to paid Tier-3 vision only on genuine unresolved anomalies within an explicit budget.

- **Epic:** `#495` (Wave 18-J, Epic B-4)
- **Primary Module:** `fractalpus/ghost_hands/visual_qa_engine.py`
- **CLI Entrypoints:** `scripts/fractalpus_cli.py`
- **Dependencies:** Zero external pip packages (Python 3.10+ stdlib only; optional Rust `ghost-hands-cli.exe` DXGI binary)

---

## 1. Architecture & Engine Composition

`VisualQaEngine` composes the Wave 16/17 Ghost Hands primitives directly rather than reimplementing storage, routing, or scheduling:

| Component | Module | Responsibility |
| --- | --- | --- |
| `ElementStore` | `fractalpus/ghost_hands/element_store.py` | SQLite-WAL + FTS5 BM25F indexing (weights `5.0, 3.0, 1.0`) for sub-millisecond p99 Tier-0 locator lookup and failure-driven demotion. |
| `NativeBridge` | `fractalpus/ghost_hands/native_bridge.py` | 4-byte little-endian length-prefixed JSON framing (`MAX_MSG_BYTES = 1 MiB`) with strict loopback origin pinning and fail-fast backpressure (`DEFAULT_MAX_PENDING = 32`). |
| `PoolScheduler` | `fractalpus/ghost_hands/pool_scheduler.py` | Isolated bounded semaphores (`tier0_2_slots >= 100`, `tier3_vision_slots >= 1`), monotonic fencing leases in SQLite WAL, per-origin circuit breakers, Tier-3 USD budget reservation, and kill-switch checks. |
| `CulModalityRouter` | `fractalpus/ghost_hands/modality_router.py` | 4-tier routing across `CACHED_LOCATOR` (0), `A11Y_TREE` (1), `STRUCTURED_DOM` (2), and `VISION_FALLBACK` (3) with terminal-error latching. |
| `scripts.jev_tile_search` | `scripts/jev_tile_search.py` | Boundary-aware text tiling (`tile_text`) and deterministic SHA-256 tile hashing/diffing for local `$0` DOM/visual-tile verification. |
| Rust DXGI probe (optional) | `crates/fractalpus-ghost-hands/target/release/ghost-hands-cli.exe` | Optional native probe (`status` and `capture --hwnd owned-demo`). Falls back cleanly with an honest `rust_cul_status` receipt when absent. |

```mermaid
flowchart TD
    T["Target (HTML, SVG, or loopback URL)"] --> O["NativeBridge.validate_origin"]
    O -- "Non-loopback origin" --> X["BlockedOriginError (fail-closed)"]
    O -- "Authorized local/loopback" --> P["DOM / SVG & A11y Parser"]
    P --> E["ElementStore (SQLite-WAL + FTS5 BM25F)"]
    P --> J["scripts.jev_tile_search (SHA-256 tiles)"]
    E --> R["CulModalityRouter"]
    J --> R
    R --> S["PoolScheduler (Tier 0-2 / Tier 3 isolated)"]
    S -- "Kill switch active" --> K["KillSwitchError (0 retries)"]
    S --> T02["Tiers 0-2: $0 Local Assertions"]
    T02 -- "Unresolved anomaly + paid_budget_usd > 0" --> T3["Tier 3: Vision Fallback"]
    T02 -- "Resolved" --> N["Causal Replay NDJSON (.ops/ghost_hands_outcomes.jsonl)"]
    T3 --> N
    C["Optional Rust ghost-hands-cli.exe DXGI probe"] --> REC["JSON Receipt (ok, metrics, assertions)"]
    N --> REC
```

---

## 2. Python API (`fractalpus/ghost_hands/visual_qa_engine.py`)

### Constants

| Constant | Default Value | Purpose |
| --- | --- | --- |
| `DEFAULT_ELEMENT_STORE_DB` | `Path(".ops") / "cache" / "cul_elements.db"` | Default SQLite-WAL + FTS5 element index path. |
| `DEFAULT_TRACE_PATH` | `Path(".ops") / "cul_outcomes.jsonl"` | Default causal replay NDJSON output path. |
| `ESTIMATED_VISION_TOKENS_PER_CALL` | `1500` | Estimated vision tokens avoided per assertion resolved in Tiers 0-2. |

### `VisualQaEngine`

```python
class VisualQaEngine:
    def __init__(
        self,
        *,
        db_path: str | Path = DEFAULT_ELEMENT_STORE_DB,
        trace_path: str | Path | None = None,
        kill_switch_path: str | Path | None = None,
        ghost-hands-cli_bin: str | Path | None = None,
        paid_budget_usd: float = 0.0,
        tier0_2_slots: int = 128,
        tier3_vision_slots: int = 8,
    ) -> None: ...

    def inspect_target(
        self,
        target: str | Path,
        *,
        out_path: str | Path | None = None,
    ) -> dict[str, Any]: ...

    def close(self) -> None: ...
    def __enter__(self) -> VisualQaEngine: ...
    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...
```

`inspect_target(...)`:
- Accepts a local HTML/SVG file path or an authorized `http://127.0.0.1:<port>/...` or `http://localhost:<port>/...` URL.
- Rejects non-loopback HTTP/HTTPS URLs fail-closed with `BlockedOriginError` before opening any socket.
- Indexes parsed DOM/SVG and accessibility elements into `ElementStore`, runs concurrent BM25F queries to measure `element_store_p99_ms`, evaluates Tier 0-2 assertions (layout/dimensions/`viewBox`, contrast/colors, missing element/`alt`/`aria`/title, clipping/overflow, and SHA-256 tile-hash diffing via `scripts.jev_tile_search`), escalates to Tier 3 only on genuine unresolved anomalies respecting `paid_budget_usd`, probes `ghost-hands-cli.exe`, verifies kill-switch fail-closed behavior, and appends causal replay NDJSON records when `trace_path` is configured.
- Optionally writes the JSON receipt to `out_path`.

#### `inspect_target` Receipt Fields

| Key | Type | Description |
| --- | --- | --- |
| `ok` | `bool` | `True` when inspection completed without fatal/terminal errors. |
| `command` | `"visual-qa"` | Fixed command identifier. |
| `target` | `str` | Normalized file path or loopback URL inspected. |
| `target_kind` | `"html" \| "svg" \| "localhost_url"` | Detected target classification. |
| `elements_indexed` | `int` | Number of DOM/SVG elements written to `ElementStore`. |
| `element_store_p99_ms` | `float` | Measured p99 latency of concurrent BM25F queries (ms). |
| `assertions` | `list[dict[str, Any]]` | Each item has `id`, `kind`, `passed`, `tier`, `zero_dollar_local`, `detail`. |
| `anomalies` | `list[dict[str, Any]]` | Unresolved anomalies detected during assertion checks. |
| `tier_breakdown` | `dict[str, int]` | Counts keyed by `tier0`, `tier1`, `tier2`, `tier3`. |
| `zero_dollar_local_resolution_rate` | `float` | Fraction (`0.0..1.0`) of assertions resolved in Tiers 0-2. |
| `estimated_vision_tokens_saved` | `int` | Local resolutions multiplied by `ESTIMATED_VISION_TOKENS_PER_CALL`. |
| `pool_scheduler_sqlite_busy_count` | `int` | Count of surfaced `SQLITE_BUSY` errors (target: `0`). |
| `kill_switch_fail_closed_verified` | `bool` | Whether fail-closed `KillSwitchError` handling (`0` retries) was verified. |
| `rust_cul_status` | `dict[str, Any]` | `available`, `healthy`, `binary_path`, `status_output`, `owned_demo_capture`. |
| `tile_verification` | `dict[str, Any]` | `tile_count`, `tile_hashes`, `jev_tile_search_used`. |
| `trace_path` | `str \| None` | Destination NDJSON path, if tracing was enabled. |
| `trace_records_written` | `int` | Number of causal replay records appended. |

### Top-Level Helper Functions

- **`run_visual_qa(target, *, out_path=None, db_path=DEFAULT_ELEMENT_STORE_DB, trace_path=None, kill_switch_path=None, ghost-hands-cli_bin=None, paid_budget_usd=0.0) -> dict[str, Any]`**
  Context-managed wrapper around `VisualQaEngine.inspect_target(...)`.
- **`run_element_index(source, query, *, db_path=DEFAULT_ELEMENT_STORE_DB, limit=10) -> dict[str, Any]`**
  Indexes elements from `source` and runs a BM25F search for `query`. Returns `ok`, `command` (`"index"`), `source`, `query`, `db_path`, `elements_indexed`, `hits`, `query_latency_ms`, and `p99_latency_ms`.
- **`run_cul_pool_batch(workers, tasks, *, db_path=None, kill_switch_path=None, tier3_vision_slots=4) -> dict[str, Any]`**
  Executes a batch of task dicts across `workers` threads using tier-isolated `PoolScheduler` pools so Tier-3 vision work does not head-of-line block Tier 0-2 work. Returns `ok`, `command` (`"pool"`), `workers`, `tasks_total`, `tasks_succeeded`, `tasks_failed`, `tier0_2_completed`, `tier3_completed`, `tier0_2_p99_ms`, `head_of_line_blocked`, `sqlite_busy_count`, and `results`.
- **`verify_kill_switch_fail_closed(*, db_path=":memory:") -> dict[str, Any]`**
  Confirms that an engaged kill switch raises `KillSwitchError` (a `TerminalUIError`) inside `PoolScheduler` + `CulModalityRouter` with `retries == 0` and `attempts <= 1`.

---

## 3. Modality Routing Tiers

`CulModalityRouter` enforces deterministic-first escalation across `CulTier`:

| Tier | Enum Name | Cost | Mechanism |
| --- | --- | --- | --- |
| Tier 0 | `CACHED_LOCATOR` | `$0` local | `ElementStore.lookup_tier0(...)` with BM25F weights `(5.0, 3.0, 1.0)`, `viewport_hash` validation, `min_confidence = 0.80`, and auto-demotion after `max_fail_count = 2`. |
| Tier 1 | `A11Y_TREE` | `$0` local | Accessibility semantics assertions (`alt`, `aria-*`, `title`, roles, labels). |
| Tier 2 | `STRUCTURED_DOM` | `$0` local | Structural DOM/SVG geometry (`viewBox`, dimensions, overflow/clipping, contrast/colors) and deterministic tile hashing via `scripts.jev_tile_search`. |
| Tier 3 | `VISION_FALLBACK` | Paid (`paid_budget_usd`) | Invoked only when Tiers 0-2 cannot resolve a genuine anomaly and `PoolScheduler` reserves budget (`estimated_cost_usd`). Raises `BudgetExhaustedError` when `paid_budget_usd` is exhausted (blocking paid Tier 3 only). |

### Key Efficiency Metrics

- **`zero_dollar_local_resolution_rate`**: Ratio of assertions resolved locally in Tiers 0-2 to total assertions (`0.0..1.0`).
- **`estimated_vision_tokens_saved`**: Count of Tier 0-2 local resolutions multiplied by `ESTIMATED_VISION_TOKENS_PER_CALL` (`1500`).

---

## 4. CLI Commands

All commands are exposed by `scripts/fractalpus_cli.py` and preserve full backwards compatibility with existing `fractalpus` subcommands.

### `fractalpus hands visual-qa`

```bash
fractalpus hands visual-qa --target <html_file_or_localhost_url> [--out <receipt.json>] [--db <path>] [--trace-out <path>] [--hands-bin <path>] [--json]
```

Runs `run_visual_qa(...)`. Prints structured JSON when `--json` is passed, or a concise human summary otherwise. Exits `0` on `ok=True`, `1` on error, kill-switch halt, or blocked origin.

### `fractalpus hands index`

```bash
fractalpus hands index --source <path_or_url> --query <bm25_query> [--db <path>] [--limit <N>] [--json]
```

Runs `run_element_index(...)` to populate or query the SQLite-WAL FTS5 element store using BM25F ranking. Exits `0` on success, `1` on error.

### `fractalpus hands pool`

```bash
fractalpus hands pool --workers <N> --tasks <json_string_or_file_path> [--db <path>] [--json]
```

Parses `--tasks` as either an inline JSON array string or a path to a JSON file containing a list of task dicts, then invokes `run_cul_pool_batch(...)` across isolated Tier 0-2 and Tier 3 pools. Exits `0` on `ok=True`, `1` on error.

### `fractalpus dogfood run`

```bash
fractalpus dogfood run [--ops-dir <dir>] [--repo-root <dir>] [--unit-only] [--json] [--json-out <path>]
```

Invokes `fractalpus.self_host_dogfood.run_self_host_dogfood_cycle(repo_root=..., ops_dir=..., live_mode=not unit_only)`. Writes `--json-out` atomically when provided. Exits `0` when `overall_status != "error"`, else `1`.

---

## 5. Causal Replay NDJSON Telemetry Schema

Each assertion appends one JSON line to `trace_path` (default: `.ops/ghost_hands_outcomes.jsonl`), compatible with `fractalpus hands replay`:

| Field | Type | Description |
| --- | --- | --- |
| `task_success` | `bool` | `True` if the assertion passed. |
| `dirty_rect_hit` | `bool` | `True` when a localized tile/dirty-rect check matched without full-frame scanning. |
| `preempted` | `bool` | `True` if execution was preempted by scheduler/kill-switch policy. |
| `abstained` | `bool` | `True` if the router abstained (e.g., paid Tier 3 disabled or budget exhausted). |
| `action_latency_ms` | `float` | Wall-clock duration of the assertion check in milliseconds. |
| `tier` | `int` | `CulTier` integer (`0`, `1`, `2`, or `3`). |
| `assertion_id` | `str` | Stable identifier of the assertion. |
| `target` | `str` | Inspected local path or loopback URL. |
| `zero_dollar_local` | `bool` | `True` for Tiers 0-2; `False` for Tier 3. |
| `timestamp_utc` | `str` | ISO-8601 UTC timestamp of record emission. |

---

## 6. Safety Rails

1. **Authorized Local Operator Only:** Strictly transparent, owned-window local inspection. Zero stealth, zero anti-bot evasion, zero fingerprint spoofing, and zero CAPTCHA bypass.
2. **Loopback Origin Pinning:** `NativeBridge.validate_origin(...)` normalizes and validates every HTTP/HTTPS target against loopback origins (`127.0.0.1`, `localhost`, `[::1]`). Any non-loopback origin raises `BlockedOriginError` fail-closed before opening a socket.
3. **Kill-Switch Fail-Closed:** When the kill switch is engaged, `PoolScheduler` and `CulModalityRouter` raise `KillSwitchError` (a `TerminalUIError` with `retryable = False`, `terminal = True`) immediately with `0` retries and `attempts <= 1`. Terminal errors are latched per task so subsequent adapters never retry them.
4. **Zero External Dependencies:** Pure Python 3.10+ standard library; no third-party pip packages required.
5. **No Open External Ports:** Never binds or exposes non-loopback network listeners.

---

## 7. Live Verification Workflow

Use repository-local targets with temporary DB and trace paths so verification runs stay isolated from `.ops/`:

```bash
# 1. Inspect the local Ghost Hands HTML lab
fractalpus hands visual-qa \
  --target docs/ghost-hands/Fractalpus-Ghost Hands-Lab.html \
  --db .ops/tmp/visual_qa_lab.db \
  --trace-out .ops/tmp/visual_qa_lab.jsonl \
  --out .ops/tmp/visual_qa_lab_receipt.json \
  --json

# 2. Inspect the animated SVG topology asset
fractalpus hands visual-qa \
  --target assets/fractal-topology-animated.svg \
  --db .ops/tmp/visual_qa_svg.db \
  --trace-out .ops/tmp/visual_qa_svg.jsonl \
  --json

# 3. Query indexed elements with BM25F
fractalpus hands index \
  --source docs/ghost-hands/Fractalpus-Ghost Hands-Lab.html \
  --query "button submit" \
  --db .ops/tmp/visual_qa_lab.db \
  --limit 5 \
  --json

# 4. Run a tier-isolated pool batch
fractalpus hands pool \
  --workers 4 \
  --tasks '[{"id":"t0-check","tier":0},{"id":"t3-vision","tier":3}]' \
  --db .ops/tmp/visual_qa_pool.db \
  --json
```

### Optional Rust DXGI Probe (`ghost-hands-cli.exe`)

When built, `VisualQaEngine` discovers the optional Rust DXGI capture binary in this order:
1. Explicit `ghost-hands-cli_bin` argument (or CLI `--hands-bin <path>`)
2. `CUL_CLI_BIN` environment variable
3. Repo-relative `crates/fractalpus-ghost-hands/target/release/ghost-hands-cli.exe`

When available, the engine runs `status` and `capture --hwnd owned-demo` and records the result under `rust_cul_status`. When absent, `rust_cul_status.available` is reported honestly as `false` and the pure-Python Tier 0-2 inspection completes normally.
