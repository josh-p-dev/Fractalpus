# Fractalpus Architecture (`v5.21.12`)

Fractalpus is a local-first organizational operating system for multi-agent engineering. It separates durable repository-level governance from runtime harnesses so teams can scale from a single focused shift to a coordinated swarm with deterministic gates, mutable model gearing, zero-trust knowledge exchange, and authorized, replayable computer-use automation.

For the motivation and design principles behind this model, see [ORIGIN_AND_PHILOSOPHY.md](reference/ORIGIN_AND_PHILOSOPHY.md).

![Fractalpus Topology](../assets/fractal-topology-animated.svg)

<!-- FRACTALPUS:AUTOGEN:START -->
> **Synced Snapshot (`v5.21.12`):** Self-registering Cellular Kernel (`10` registered organ probes, Honesty Ladder `LIVE_VERIFIED` receipts via `fractalpus capabilities --verify-live`), Dual-Mode Native Blood Core (`59` crates in `fractalpus-native/`, pinned Blood `v0.0.23`, fail-closed Python fallback) + **3-Layer Anti-Brick Shield** (`python -I -S -B` hook isolation canary, atomic A/B rollback, watchdog), Procedural Cerebellum Auto-Compiler, `fractalpus architect` Amdahl Scan, `fractalpus exorcise`, and config-driven model routing (L0 `gemini-4-neon-xhigh`, L1 `gemini-helium-high`, L2 `gemini-helium-medium`, L3 `gemini-helium-medium`, Worker `gemini-helium-low`) + **Project Ghost Hands** (Pragmatic 3-Substrate: Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`; Auto-Ghost-Hands Visual PR Gate, Playwright Visual QA, offline replay lab) + **Hosted `jev-1.16.0` Auto-Transmission** (`https://api.typesafe.ai`, default-ON, deterministic offline parity) vs **`$0` local deterministic tiers** (UIA/DXGI/DOM/SmartScripts) + **Shift Budgets** (`150/175` turns sub-L0, `150/175` turns L0) + **Unlimited Fractal Topology** (`#unlimited` / `null` default caps across all tiers, coupling-based 1-hop sniper fast path, `210` top-level CLI commands, `16` core PCP roles, `46` bundled skills, `81` scripts, `1560` `fractalpus/` Python modules, `59` native Blood crates). Deterministically synced via `python -B scripts/sync_living_docs.py --write`.
<!-- FRACTALPUS:AUTOGEN:END -->

---

## 1. Strict 4-Tier Org Topology & Mutable Gearing

Fractalpus enforces a strict four-tier command hierarchy with atomic execution leaves:

```mermaid
flowchart TD
    L0["L0: Portfolio Strategy<br/>(pinned, zero /swarm workers)"] --> L1["L1: Domain Lead<br/>(pinned, zero /swarm workers)"]
    L1 --> L2["L2: Feature Coordinator<br/>(unpinned, zero /swarm workers,<br/>l2_enforce_mode: strict)"]
    L2 --> L3["L3: Mode A Scoped Shift Executor<br/>(unpinned, hard L4 ceiling)"]
    L3 --> W["Atomic Subagents &amp; /swarm Workers<br/>(disjoint file ownership)"]
    L0 -. "1-hop hotfix (&lt;= 20 files)" .-> S["Sniper Fast Path<br/>(auto-archived on push)"]
```

- **Zero native `/swarm` workers at `L0`–`L2`:** Under default `l2_enforce_mode: "strict"` and `l2_direct_edit_soft_limit: 0`, `L0`, `L1`, and `L2` delegate exclusively via `fractalpus bus launch-one` and never edit product code or spawn native `/swarm` workers directly. Only Mode A `L3` spawns atomic `/swarm` workers and leaf subagents for disjoint slices.
- **Unlimited parallelism (`#unlimited` / `null` default):** All orchestration tier caps (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`) default to `null` (unlimited) — zero arbitrary slot caps; concurrency is bounded only by strictly disjoint file ownership and host resources.
- **1-hop sniper fast path (`<= 20` files):** Deterministic CI/test fixups affecting up to 20 files (`topology.sniper_max_files: 20`, `adaptive_topology.sniper_max_files: 20`) use `fractalpus bus launch-sniper` (single boot, auto-archived immediately on push) instead of multi-tier `L2 -> L3 -> worker` chains.
- **Hard `L4` ceiling:** `L3` is the deepest orchestration tier (`MAX_ORG_DEPTH = 3`); `L4` conversations are never launched.
- **Sidebar pinning & recursive auto-archive hygiene:** Only active `L0` and `L1` conversations are pinned. Every completion, retirement, or shift rotation recursively unpins and archives the conversation and all descendant `L2`/`L3`/sniper chats.
- **Disjoint ownership & shift-relay continuity:** Parallel authors never share a file. Long-running work rotates cleanly across bounded shifts rather than drifting inside a bloated context window.

![Shift Relay](../assets/shift-relay-animated.svg)

### Mutable Model Gearing

Model routing is decoupled from role definitions and stored in user-level config (`~/.config/fractalpus/config.json`) with optional repo-level overrides (`.ops/fractalpus.json`). Teams shift tiers dynamically across four gears—`eco`, `cruise`, `high`, and `overdrive`—matching model cost and reasoning depth to the task without rewriting prompts or org topology.

![Model Gearing Engine](../assets/model-gearing-engine-animated.svg)

- **Gear switching & policy:** [GEAR_SHIFTING.md](guide/GEAR_SHIFTING.md) · [MODEL_GEARING_CONFIG.md](reference/MODEL_GEARING_CONFIG.md)
- **CLI surface & ops lifecycle:** [wave11_cli.md](archive/research/wave11_cli.md) · [OPS_LIFECYCLE.md](reference/OPS_LIFECYCLE.md) · [STRATEGIC_CONTINUITY.md](reference/STRATEGIC_CONTINUITY.md)

---

## 2. Cross-Harness Triad

Fractalpus coordinates up to three complementary runtimes inside one governed workflow:

1. **Primary Orchestration & Execution Swarm:** Runs the `L0 -> L1 -> L2 -> L3` hierarchy, parallel disjoint workers, and board-based coordination.
2. **Peer Sniper Challenger (Strictly Opt-In, Default `peer_sniper_enabled: false`, 1-Pass Cap):** Isolated cross-harness auditor invoked only when explicitly opted in for forensic audits, diff reviews, and adversarial cross-checks (`max_passes_per_pr = 1`, `peer_reviewers.codex.enabled: false`, `peer_reviewers.claude_code.enabled: false` by default). Zero silent external API calls occur.
3. **System-1 Hot-Loop (Optional):** Low-latency hosted `jev-1.16.0` API triage (`https://api.typesafe.ai`, strictly optional with deterministic offline parity) & deterministic offline guardrails for fast classification and watch loops before expensive reasoning tiers engage. Only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local.

![Cross-Harness Triad](../assets/cross-harness-triad-animated.svg)

- **Hot-loop & gates:** [JEV_HOT_LOOP.md](reference/JEV_HOT_LOOP.md) · [JEV_SYSTEM1_GATES.md](reference/JEV_SYSTEM1_GATES.md) · [jev_watch.md](reference/jev_watch.md) · [JEV_LIVE_INTEGRATION.md](reference/JEV_LIVE_INTEGRATION.md)
- **Cross-checks & merge train:** [behavioral_crosscheck.md](reference/behavioral_crosscheck.md) · [MERGE_TRAIN_ASTRA.md](reference/MERGE_TRAIN_ASTRA.md)

---

## 3. Pure-Stdlib Control Plane Primitives

All core governance, budget, code-graph, and memory primitives run on **pure Python 3.10+ standard library** with zero third-party runtime dependencies and fail-closed defaults.

### 3.1 Budget Ledger & Resilience (`fractalpus.budget`, `fractalpus.infra`)

- **`BudgetLedger` (SQLite WAL + `BEGIN IMMEDIATE`):** Multi-thread and multi-process-safe spend accounting using `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA busy_timeout=30000`, and up to `max_busy_retries=120` jittered exponential retries. Monetary values are stored as exact `Decimal` `TEXT` strings across `scope_caps`, `reservations`, and `window_spend` tables. Admission strictly enforces `spent_usd + active_reserved_usd + estimated_usd <= cap_usd` with TTL reaping and automatic lease rollback on exit.
- **3-Class `CircuitRegistry` / `CircuitBreaker`:** Single `threading.RLock`-guarded registry that never holds locks across `await` or user callbacks. Classifies failures via `ErrorClass`:
  - `TRANSIENT`: increments `consecutive_failures` toward `failure_threshold` (default `5`); auto-recovers via atomic epoch-stamped `HALF_OPEN` probes (`half_open_max_calls`).
  - `RATE_LIMIT`: applies exponential backoff with jitter (`rate_limit_base_backoff_s=1.0`, `rate_limit_max_backoff_s=60.0`) per key without permanent quarantine.
  - `PERMANENT`: immediately quarantines the specific key or circuit (`401`/`402`/`403`, billing/quota errors) until `reset()`.
- **Deep dive:** [budget_ledger_and_resilience.md](reference/budget_ledger_and_resilience.md)

### 3.2 Incremental AST `RepoGraph`, `SymbolGuard` & `FactCard`

- **`RepoGraph` (`scripts/repo_graph.py`):** Per-repo SQLite WAL + FTS5 code graph at `<repo_root>/.ops/cache/code_graph.db` using `tokenize="unicode61 tokenchars '_'"` so snake_case identifiers stay intact. `update_incremental()` skips files whose `(mtime_ns, content_sha256)` are unchanged. `search_bm25f()` applies column weights `(name: 10.0, signature: 3.0, rel_path: 2.0, kind: 1.0)` with tie-break boosts and clarity confidence scoring.
- **`SymbolGuard` (`scripts/symbol_guard.py`):** Symlink-loop-safe containment (`_MAX_SYMLINK_HOPS = 16`), AST definition checks, and line-range validation returning a 5-value status taxonomy (`VALID`, `HALLUCINATED_PATH`, `HALLUCINATED_SYMBOL`, `IMPORTED_NOT_DEFINED`, `LINE_OUT_OF_RANGE`) with deterministic top-5 Levenshtein suggestions.
- **`FactCard` (`scripts/fact_card.py`):** Extracts canonical `ast_sha256` (without line/column attributes), enforces a sparsity guardrail (`sparse_mode = symbol_count < 3` -> `"docstring_only"`), classifies symbols into 5 `semantic_role` values (`threshold`, `limit`, `config`, `model`, `internal`), and verifies prose ownership claims via `check_grounding()`.
- **Deep dive:** [repo_graph_and_symbol_guard.md](reference/repo_graph_and_symbol_guard.md)

### 3.3 World Contract, Pivot Controller, Quorum Policy & Calibration

- **`OrgPhysicsContract` & `OrgRuntimeBounds` (`fractalpus.bus_contract`):** Frozen contract locking `allowed_tiers = ("L0", "L1", "L2", "L3")` and `max_depth = 3`, paired with atomically validated mutable bounds (`max_inflight_tasks`, `max_payload_bytes`, `max_brief_chars`, `max_replan_passes`).
- **`PivotController` (`fractalpus.pivot_controller`):** Strictly monotonic, thread-safe FSM (`RUNNING -> PIVOT_REQUESTED -> REPLANNING -> COMMITTED | ESCALATED`). Blocks baseline synthesis while a pivot is in flight and rechecks state after `baseline_synthesis()` so committed plans can never be silently overwritten.
- **`QuorumBallot`, `FreshnessGate`, `PolicyGate` & `IntegrityCheck` (`fractalpus.quorum_policy`):**
  - `QuorumBallot`: blind, diverse-model voting that rejects homogeneous panels (`< 2` distinct model families), escalates ties, and enforces a strict `>` quorum ratio.
  - `FreshnessGate`: 64 KiB streaming SHA-256 with constant-time `hmac.compare_digest`.
  - `PolicyGate`: immediately discards free-text `context` (`del context`) and validates only structured paths and `argv` sequences.
  - `IntegrityCheck`: AST-aware stub/TODO scanner (exempting `Protocol`, `@overload`, `@abstractmethod`) plus strict ISO-8601 UTC timestamp validation.
- **`CalibrationStore` (`fractalpus.evolve_calibration`):** Append-only RFC-8259-safe JSONL store (`allow_nan=False`, quarantining non-finite confidences as `SUSPICIOUS`) with `min_samples = 20` gating and deterministic F1 / Youden's *J* threshold selection.
- **Deep dive:** [world_contract_pivot_quorum.md](reference/world_contract_pivot_quorum.md)

### 3.4 Role Overlays, `O(1)` Memory Rollups & Blind Review

- **`RoleOverlay` (`scripts/role_overlay.py`):** Immutable, bounded suffix overlays (`DEFAULT_MAX_OVERLAY_CHARS = 800`) validated against 15 forbidden override phrases and stamped with a SHA-256 digest.
- **`MemoryRollup` (`scripts/memory_rollup.py`):** `O(1)` delta compaction seeking directly to authoritative `rollup.json["byte_offset"]` over newline-terminated UTF-8 JSONL, with case-safe `<scope_id>__<sha256[:8]>` isolation, `45` daily / `16` weekly retention, `MAX_ROLLUP_BYTES = 20480`, and dual-budget `recall_budgeted()` (`DEFAULT_RECALL_MAX_CHARS = 700`).
- **`BaselineScorer` (`scripts/baseline_scorer.py`):** Strict leave-one-out scorer excluding the target sample before slicing `prior[-window:]`.
- **`BlindExcerpt` (`scripts/blind_excerpt.py`):** Clean-room secret/email/path redaction, cross-platform lock-file queue transactions, finite positive TTLs, and hard deletion of `excerpt` and `metadata["excerpt"]` on finalization or expiry.
- **Deep dive:** [overlays_rollups_and_blind_review.md](reference/overlays_rollups_and_blind_review.md)

### 3.5 Swarm-Native Cellular Kernel, Push-First Comms v2 & Living Brain

- **Swarm-Native Cellular Kernel:** Drop-in, self-registering subsystems replace monolithic registries across:
  - `fractalpus/commands/` — modular CLI cells (`architect_cmd.py`, `board_cmd.py`, `bus_cmd.py`, `hands_cmd.py`, `doctor_cmd.py`, `exorcise_cmd.py`, `gear_cmd.py`, `profile_cmd.py`, `smartscripts_cmd.py`, `status_cmd.py`, `upgrade_cmd.py`) powering the Unified Living CLI domain surface (`fractalpus --help` exposes `15` clean domain verbs, including `fractalpus config` and `fractalpus stack-profile`, with `--all` compatibility for the full command set) and the `<3s` Universal Stack-Aware `init` Auto-Profiler.
  - `fractalpus/comms/` — **Push-First Comms v2** event-driven messaging plane (`fractalpus bus send|directory|inbox|done`): resolves logical `@role`/`#topic` addresses via `.ops/bus_directory.json`, delivers durable messages to `.ops/bus_inbox/`, pushes unread wakeups at turn boundaries via `hooks/stop_push_hook.py`, and coordinates liveness through a singleton `autopilot` heartbeat daemon with zero per-agent `bus watch` polling.
  - `fractalpus/architect/` — polyglot Amdahl Contention Radar (`contention_radar.py`) and Strangler-Fig god-file decomposer (`strangler_planner.py`).
  - `fractalpus/bus/` — independent conversation bus (`launch.py`, `watch.py`, `retire.py`, `rebind.py`, `reap_orphans.py`, `status.py`, `worktrees.py`).
  - `fractalpus/vitals/` — modular health & hygiene checks (`checks_core.py`, `checks_topology.py`, `checks_hygiene.py`, `checks_astra.py`, `friction_radar.py`, `calibration.py`, `runner.py`).
  - `fractalpus/specialization/` — evolving role overlays, bandit selector, squads, and firewall (`archetypes.py`, `auto_evolver.py`, `bandit.py`, `overlays.py`, `squads.py`, `firewall.py`, `jev_scorer.py`).
- **1-Process-Per-Phase Hook Dispatcher:** Consolidates multi-spawn lifecycle hook overhead into a single Python process per hook phase (`SessionStart`, `PreToolUse`, `PostToolUse`, `Stop`, `SubagentStop`), reducing hot-path latency while keeping fail-open telemetry and `hooks/stop_push_hook.py` push delivery deterministic.
- **Procedural Cerebellum & SmartScripts v2 Hybrid DAG (`fractalpus/smartscripts/`):** Compiles verified action trajectories (`trajectory_cerebellum.py`, `cerebellum_compiler.py`) into deterministic local replay graphs (`dag.py`, `dag_executor.py`, `healer.py`, `breakers.py`, `jev_s1_adapter.py`). Deterministic tiers execute locally at `$0`, escalating only on drift to optional hosted `jev-1.16.0` API vision healing.
- **Hosted `jev-1.16.0` Auto-Transmission & Active Defaults:** Configured in `fractalpus.config.json` with `gear_state.auto_transmission: true`, `default: "cruise"`, `fanout_cap: null`, `adaptive_routing.mode: "active"`, `ghost_hands.enabled: true`, `jev.enabled: true`, `jev.model: "jev-1.16.0"`, and `#unlimited` (`null`) topology caps (`sniper_max_files: 20`). Live `fractalpus.config.json` model defaults: `l0: gemini-4-neon-xhigh`, `l1: gemini-helium-high`, `l2: gemini-helium-medium`, `l3: gemini-helium-medium`, `l3_subagent/worker/subagent: gemini-helium-low`, `peer_sniper: gpt-6.3-astra` (`peer_sniper_enabled: false`). Hosted `jev-1.16.0` (`https://api.typesafe.ai`) is strictly optional with deterministic offline parity.
- **Layer-4 Sleep Autophagy (`fractalpus/consolidation/`):** Post-release sleep consolidation (`sleep_engine.py`), entropy reaping (`autophagy.py`), evolving overlays (`overlay_evolver.py`), reflex harvesting (`reflex_harvester.py`), and shift compaction (`shift_compactor.py`).
- **3-Axis Non-Ceiling Frontier Eval Arena (`fractalpus/arena/`, `fractalpus/frontier_arena_v2.py`):** Continuous regression and falsification gating across `frontier_tasks.py`, `ghost_hands_arena.py`, `singularity_arena.py`, and `friction_to_pr.py`.
- **Canonical Org Matrix:** `5` levels × `16` core roles and `46` bundled skills (see Synced Snapshot above for live CLI/script/module/Blood-crate counts).
- **Mechanical Anti-Stub & Anti-Theater Enforcer:** `scripts/borax_stub_audit.py --fail-on-p0` runs in `org_vitals --assert-live` + CI alongside `fractalpus/self_host_dogfood.py` and automatic wheel-to-plugin `SessionStart` upgrades.

### 3.6 Dual-Mode Native Blood Core (`fractalpus-native/`) & 3-Layer Anti-Brick Shield

- **Unified Native Blood Core (`fractalpus-native/`):** Part of Fractalpus's **Pragmatic 3-Substrate** architecture (Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`). Compiles pinned Blood crates with typed `needs`/`fails` effects (`architect`, `autopilot`, `board_ship` [`browser_mcp`, `disjoint`, `lease`], `bus_comms`, `cli`, `hooks`, `kernel`, `mcp`, `memory`, `octopus_brain`, `oracle_rsi`, `quality_gates`, `smartscripts`, `wire_mesh`; count dynamically tracked in Synced Snapshot above). Prebuilt 3-OS binaries (`windows-x86_64`, `macos-arm64`, `linux-x86_64`) use two distinct verification paths:
  - **Runtime binary dispatch (`scripts/dual_mode_dispatch.py`):** Verifies binary SHA-256 digests against `fractalpus/native_cutover/manifest.py` before launching native Blood binaries, falling back fail-closed to pure Python on mismatch or unavailability.
  - **Cutover promotion & Pareto verdict gating (`fractalpus/native_cutover/dispatcher.py` + `fractalpus/native_cutover/oracle_gate.py`):** Enforces `NativeParetoOracle` verdict receipts before activating or promoting native cutover lanes.
- **3-Layer Anti-Brick Shield:**
  1. **Layer 1 — Pure-Stdlib Bucket-A Hook Law:** Every lifecycle hook remains strictly pure-stdlib with zero third-party import failures and fail-closed security guards (`hooks/guards/`).
  2. **Layer 2 — `python -I -S -B` Hook Isolation Canary:** `fractalpus/hook_isolation_canary.py` (`python -B -m fractalpus.hook_isolation_canary --plugin-root . --strict --json`) and `scripts/axis_c_consumer_crucible.py` probe staged hooks in isolated `python -I -S -B` subprocesses before promotion.
  3. **Layer 3 — Atomic A/B Plugin Staging & Out-of-Band Watchdog:** Plugin syncs stage atomically with backup preservation and auto-rollback via `fractalpus/autopilot/daemon_supervisor.py` if an isolated canary check fails.

---

## 4. Living RSI, Adaptive Anomaly Detection & CLI Observability

In `v5.21.12`, Fractalpus provides **pure CLI / local-file observability and Living RSI** (`fractalpus/rsi/`) with zero HTTP dashboard server or browser daemon required:

- **Unified Living CLI Surfaces (`scripts/fractalpus_cli.py`, `fractalpus/live_probes.py`):**
  - `fractalpus --help` presents `15` clean domain verbs (including `fractalpus config` and `fractalpus stack-profile`), with `--all` preserving full backwards-compatible access to legacy/extended subcommands.
  - `fractalpus init` runs the `<3s` Universal Stack-Aware `init` Auto-Profiler to detect repository stack, test runners, and governance defaults automatically.
  - `fractalpus status` — inspects plugin version, install mode/target, repo schema, and legacy conflicts.
  - `fractalpus doctor --fix` — validates config, git, `gh` CLI, hooks, repo state, and applies safe non-destructive repairs.
  - `fractalpus capabilities` (and `fractalpus capabilities --verify-live` via `fractalpus/live_probes.py`) — reports installed/repo versions, stale-checkout status, subsystems, and `10/10 ACTIVE_LIVE` organ-probe readiness.
  - `fractalpus top` — live ASCII tree of active agent conversations from local `.ops/` manifests.
- **Living RSI Runtime (`fractalpus/rsi/`):** Includes `daemon.py`, `loop.py`, `autopr.py`, `immutable_rails.py`, `telemetry_miner.py`, `policy_mutator.py`, `reflective_mutator.py`, `ephemeral_promoter.py`, and `anomaly_and_synthesis.py`.
- **Warm-up Adaptive Anomaly Detector:** `AdaptiveAnomalyDetector` transitions from `fallback` (`fallback_rate_threshold=5`) to `adaptive` z-score (`adaptive_z_threshold=3.0`) after dual-criteria warm-up (`warmup_min_samples=100` or `warmup_min_seconds=86400.0`), guarded by `min_count_floor=3` and `cooldown_seconds=60.0`. `ProposalSynthesizer` writes strictly advisory proposals (`advisory_only: true`, `auto_commit: false`) into `.ops/rsi_proposals/`.
- **Full Jeverage SHA-256 / Hash-Sealed Receipts:** Holdout gates (`fractalpus/holdout_gate.py`) and AutoPR pipelines (`fractalpus/rsi/autopr.py`) seal artifacts with canonical SHA-256 digests (`receipt_sha256`, `payload_sha256`, `receipt_sha256s`) and optional HMAC signatures (`hmac_signature`), with `JEV_API_KEY` strictly optional for deterministic offline-safe parity.
- **Deep dives:** [SHADOW-RSI-DAEMON.md](reference/SHADOW-RSI-DAEMON.md) · [W23C_META_RSI_AND_MEGA_M.md](archive/research/W23C_META_RSI_AND_MEGA_M.md) · [W24C_FRONTIER_ARENA_V2.md](archive/research/W24C_FRONTIER_ARENA_V2.md)

---

## 5. Authorized, Zero-Stealth Ghost Hands Computer Use Layer

Fractalpus combines the Rust `fractalpus-ghost-hands` crate (`O v1` NDJSON Replay Lab) with the pure-stdlib Python Ghost Hands control plane (`fractalpus/ghost_hands/` + `fractalpus/ghost_hands_pool.py`), resolving UI actions strictly from cheapest deterministic tier to paid vision:

`Tier 0: CACHED_LOCATOR -> Tier 1: A11Y_TREE -> Tier 2: STRUCTURED_DOM -> Tier 3: VISION_FALLBACK`

![fractalpus-ghost-hands Computer Use Layer](../assets/fractalpus-ghost-hands-animated.svg)

- **`ElementStore` (SQLite WAL + FTS5/BM25F):** Indexes `ui_elements_meta` and `ui_elements_fts` with weights `(role_tag: 5.0, attrs: 3.0, visible_text: 1.0)` and `sqrt(gap_top2)` clarity gating. `lookup_tier0()` requires `min_confidence=0.80`, valid `viewport_hash`, non-demoted status, and `fail_count < max_fail_count` (default `2`).
- **`NativeBridge`:** Authorized local stdio/in-process transport with 4-byte little-endian `uint32` length-prefixed JSON framing, `MAX_MSG_BYTES = 1 MiB`, `DEFAULT_MAX_PENDING = 32` backpressure, and strict immutable `allowed_origins` pinning. Zero listening TCP ports, zero shell execution, zero stealth.
- **`PoolScheduler`:** Dual `BoundedSemaphore` pools isolating deterministic Tiers `0–2` (`tier0_2_slots=128`) from Tier `3` vision (`tier3_vision_slots=8`), backed by SQLite WAL monotonic fencing leases, per-app circuit breakers, and Tier-3 paid budget reservation/commit/refund.
- **`CulSessionPool` & global atomic kill switch:** Isolates concurrent agents on `headless_browser_cdp` and `virtual_display_container` (`max_concurrency=256`, `physical_cursor_shared=False`), while enforcing host-wide `max_concurrency=1` exclusivity for `local_desktop_exclusive`. Monotonic fencing tokens (`type(token) is int`) reject stale/expired/revoked calls. Tripping `.ops/ghost_hands_kill_switch` or `trigger_kill_switch()` revokes all leases in memory first and appends durable JSONL revocation receipts.
- **Modality Router & Skill Compiler:** `ModalityRouter` (`cli_api` -> `browser_dom_uia` -> `ghost_hands_dirty_tile_vision` -> `system2_llm`) pairs with `SkillCompiler` (`min_verified_runs >= 2`, SHA-256-sealed `CompiledSkillManifest`) and `SkillExecutor` (6-step guard pipeline with automatic `system2_fallback`).
- **Ghost Hands `Ghost Hands v4` (Pragmatic 3-Substrate Distribution, Choreography & Hard Privacy Rail):**
  - **Prebuilt Rust Windows Assets (`crates/fractalpus-ghost-hands/` + `binary_installer.py`):** Downloads prebuilt `ghost-hands-cli.exe` / `ghost-handsd.exe` (built from Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI) from allowlisted GitHub HTTPS release endpoints, verifies SHA-256 checksums before archive extraction, rejects zip bombs/unsafe paths, and installs atomically via `os.replace`. Experimental Mojo is losslessly archived at git tag `archive/experimental-mojo`.
  - **3-Tier Desktop Matrix & Real Chrome Swarm Bridge:** `desktop_matrix.py` (isolated Win32 `HDESK`, Watchable Virtual Desktops `2..N`, preemptible Foreground Co-Pilot) paired with `real_browser_bridge.py` + `cdp_channel.py` (loopback `127.0.0.1:9222`, dynamic/unbounded tabs, user tabs untouched).
  - **Multi-App Choreographer & Procedural Cerebellum:** `choreographer.py` + `swarm_choreographer.py` (`ChoreographyGraph` DAG orchestration) compose with `fractalpus/smartscripts/trajectory_cerebellum.py` for deterministic local replay with optional hosted `jev-1.16.0` API drift healing.
  - **Tier A/B Safety & Hard Privacy Rail:** `tier_policy.py` enforces autonomous reversible Tier A vs fail-closed per-surface Tier B pauses and `.ops/ghost_hands_kill_switch`. Real desktop/browser captures stay strictly local/private outside git (`.ops/`, `.ops/captures/`, `*.ghost-hands-capture.png`, `*.ghost-hands-capture.mp4` gitignored); the public repo contains approved synthetic artwork/SVGs only.
  - **Visual QA & Offline Lab:** `fractalpus/ghost_hands/` retains `jev_vision_pyramid.py`, `visual_pr_gate.py`, `ab_diff_runner.py`, `counterfactual_harness.py`, and `ghost_handsd_client.py`. The offline static replay viewer (`docs/ghost-hands/Fractalpus-Ghost-Hands-Lab.html`) is preserved with strict zero-network CSP.
- **Deep dives:** [GHOST-HANDS.md](GHOST-HANDS.md) · [ghost-hands/README.md](ghost-hands/README.md) · [cul_element_store_and_bridge.md](reference/cul_element_store_and_bridge.md) · [cul_multi_agent_pool_b2.md](archive/research/cul_multi_agent_pool_b2.md) · [W23D_CUL_VISUAL_PR_GATE.md](archive/research/W23D_CUL_VISUAL_PR_GATE.md)

---

## 6. `FractalWire` (`FWP`) Agent-to-Agent Protocol

`FractalWire` (`fractalpus/wire_protocol.py` + `hooks/wire_lexicon_guard.py`) compresses repeated inter-agent coordination payloads using real BPE token calibration (`tiktoken` `cl100k_base` / `o200k_base`, never `len // 4`) to prevent symbol-soup backfire.

```mermaid
flowchart LR
    B0["Gen 1 (B0): Markdown Prose"] --> B1["Baseline (B1): Compact JSON"]
    B1 --> C1["Gen 2 (C1): !FWP1 / !FWP1T"]
    C1 --> C2["Gen 2.5 (C2): CodebookEvolver + ConceptRegistry"]
    C2 --> C3["Gen 3-4 (C3): !FWP3 EvidenceGraph + EventSubscriptionBus"]
```

- **Fail-closed registers:** `!FWP1` (strict bijective key/enum frames with SHA-256 lexicon hash), `!FWP1T` (telegraphic causal shorthand with registered `$MACRO` and `C:<CONCEPT_ID>` tokens), and `!FWP3` (versioned `EvidenceGraph` delta pointers). Unknown hashes, macros, concepts, or steganographic payloads raise `WireProtocolError`.
- **`SidecarDecoderSentinel` & `SpookyAlert`:** Performs a `$0` deterministic decode pass first, invokes an optional sidecar callback only when `deterministic_coverage < 1.0`, and emits `SpookyAlert` objects (`OPAQUE_DRIFT`, `UNKNOWN_SIGIL`, `POLICY_EVASION`, `ROUNDTRIP_MISMATCH`) for structured event/alert logging and CLI inspection.
- **Gen-4 `EventSubscriptionBus`:** Evaluates declarative predicates on `EvidenceGraph` transitions and fires `StigmergicTrigger` actions with `llm_tokens_used = 0`.
- **Honest offline benchmark (`tiktoken:cl100k_base`, 16 messages, `live_llm_mode: false`):**
  - Generation-time primed: `C3` achieves **`+91.6%` payload / `+90.4%` E2E token reduction** vs. `B0` (`267` vs. `2782` total tokens, `5/16` messages eliminated at `0` tokens, `100.0%` fidelity).
  - Post-hoc `25%` hook retry rate: `C1` (`-4.5%`) and `C2` (`-12.9%`) turn net negative, while `C3` retains **`+76.4%` E2E reduction** (`656` vs. `2782`). Prefer generation-time priming (`FRACTALPUS_WIRE_ENFORCE=audit`) over post-hoc retry blocking.
- **Deep dive:** [fractalwire_agent_comms.md](reference/fractalwire_agent_comms.md)

---

## 7. Self-Hosting Dogfood Loop & RSI Flywheel

Fractalpus tracks self-improvement strictly through a **6-stage causal ladder**:

`DETECTED -> DECIDED -> ENFORCED -> TRANSFERRED -> REPLICATED -> ACCELERATED`

![RSI Flywheel](../assets/rsi-flywheel-animated.svg)

The **self-hosting dogfood loop** (`fractalpus/self_host_dogfood.py` + `hooks/dogfood_telemetry_hook.py`) routes Fractalpus's own waves through six compounding stdlib engines:

| Stage | Engine Module(s) | Wave 2 Live Receipt Latency | Verified Role |
| :--- | :--- | ---: | :--- |
| 1. Profile & Memoize | `cognitive_profiler.py`, `trace_jit.py` | `16.577 ms` | JSONL trace ledger, `ReadSetMemoGraph` early-cutoff, `IRTGuard` snap-bailout to T4 |
| 2. Stigmergy & Scars | `blackboard_g1.py`, `self_host_dogfood.py` | `27.262 ms` | TTL-decayed `< 800`-char blackboard + bi-temporal `CausalGraveyard` recall |
| 3. Route & Compile | `modality_router.py`, `skill_compiler.py` | `13.871 ms` | Deterministic-first routing + SHA-256-sealed System-1 skill replay |
| 4. Zero-Trust Exchange | `federated_tablets.py` | `35.660 ms` | Content-addressed bundles, symmetric hygiene gate, local re-verification |
| 5. Shadow Evolution | `evolve_engine.py` | `412.226 ms` | Firewalled held-out trials (`SymmetricEProcess`, McNemar, Pareto dominance, negative ledger) |
| 6. Isolated Ghost Hands Pool | `ghost_hands_pool.py` | `8.067 ms` | Fencing, exclusive contention, kill-switch revocation (simulated control-plane drivers) |

- **Observer hook:** `hooks/dogfood_telemetry_hook.py` is a stdlib-only, strictly fail-open, **`< 5 ms` hot-path** observer (`< 1 ms` target in-process) that sanitizes secrets and local home paths before appending to `.ops/cognitive_traces.jsonl` and emitting compact non-blocking `[GRAVEYARD SCAR]` advisories.
- **Honesty invariant:** `unit_verified != live_verified`. Modeled token savings are labeled separately from measured outcomes, and policy changes revert automatically on negative or contaminated held-out runs.
- **Deep dives:** [self_host_dogfood_loop.md](archive/research/self_host_dogfood_loop.md) · [SELF_HOST_LOOP.md](reference/SELF_HOST_LOOP.md) · [META_RSI_VITALS.md](reference/META_RSI_VITALS.md) · [MUTATION_GATE.md](reference/MUTATION_GATE.md) · [RSI_ASTRA_LOOP.md](reference/RSI_ASTRA_LOOP.md) · [RSI_NORTH_STAR.md](reference/RSI_NORTH_STAR.md) · [RSI_WAVE11_TRANSFER.md](archive/research/RSI_WAVE11_TRANSFER.md)

---

## 8. Additional Deep-Dive Index

| Area | Document |
| :--- | :--- |
| Cognitive Profiler & Trace-JIT | [cognitive_profiler_trace_jit.md](reference/cognitive_profiler_trace_jit.md) |
| Blackboard & Collective IQ | [blackboard_collective_iq.md](reference/blackboard_collective_iq.md) |
| Federated Swarm Protocol | [federated_swarm_protocol_e2.md](archive/research/federated_swarm_protocol_e2.md) |
| Shadow Evolution & Eval Firewall | [shadow_evolution_f2.md](archive/research/shadow_evolution_f2.md) · [eval_firewall_shadow_rsi.md](archive/research/eval_firewall_shadow_rsi.md) |
| Active Executable Tablets & Mechanisms | [active_executable_tablets_j3.md](archive/research/active_executable_tablets_j3.md) · [mechanism_index_h1.md](archive/research/mechanism_index_h1.md) |
| BOED Scientist & Second-Order Recursion | [boed_scientist_i1.md](archive/research/boed_scientist_i1.md) · [second_order_recursion_k1.md](archive/research/second_order_recursion_k1.md) |
| Topology Arena & Tile Search | [topology_arena_l1.md](archive/research/topology_arena_l1.md) · [JEV_TILE_SEARCH_AND_SPOOL.md](reference/JEV_TILE_SEARCH_AND_SPOOL.md) |
| Setup & Frontier Research | [AGENT-SETUP.md](AGENT-SETUP.md) · [FRONTIER-RESEARCH.md](reference/FRONTIER-RESEARCH.md) |
