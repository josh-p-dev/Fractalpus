# Fractalpus Architecture (`v3.4.0`)

Fractalpus is a local-first organizational operating system for multi-agent engineering. It separates durable repository-level governance from runtime harnesses so teams can scale from a single focused shift to a coordinated swarm with deterministic gates, mutable model gearing, zero-trust knowledge exchange, and authorized, replayable computer-use automation.

For the motivation and design principles behind this model, see [ORIGIN_AND_PHILOSOPHY.md](ORIGIN_AND_PHILOSOPHY.md).

![Fractalpus Topology](../assets/fractal-topology-animated.svg)

<!-- FRACTALPUS:AUTOGEN:START -->
> **Synced Snapshot (`v3.4.0`):** Living Organism (`v3.0–v3.3` Sleep Consolidation, RepoGraph Co-Change Disjoint Wave Planner, Box-A/Box-Z Speculative Patch Tournament, Living RSI & hash-sealed holdout receipts) + **MAX CUL v3** (Auto-CUL Visual PR Gate, Windows Rust DXGI `cul_cli.exe`, Playwright Visual QA, offline replay lab) + **Hosted `jev-1.16.0` API** (`https://api.typesafe.ai`, strictly optional with deterministic offline parity) vs **`$0` local deterministic tiers** (UIA/DXGI/DOM/SmartScripts) + **Unlimited Fractal Topology** (`#unlimited` / `null` default caps across all tiers, `sniper_max_files: 10`, `59` top-level CLI commands, `9` core PCP roles, `18` bundled skills, `65` scripts). Deterministically synced via `python -B scripts/sync_living_docs.py --write`.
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
    L0 -. "1-hop hotfix (&lt;= 10 files)" .-> S["Sniper Fast Path<br/>(auto-archived on push)"]
```

- **Zero native `/swarm` workers at `L0`–`L2`:** Under default `l2_enforce_mode: "strict"` and `l2_direct_edit_soft_limit: 0`, `L0`, `L1`, and `L2` delegate exclusively via `fractalpus bus launch-one` and never edit product code or spawn native `/swarm` workers directly. Only Mode A `L3` spawns atomic `/swarm` workers and leaf subagents for disjoint slices.
- **Unlimited parallelism (`#unlimited` / `null` default):** All orchestration tier caps (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`) default to `null` (unlimited) — zero arbitrary slot caps; concurrency is bounded only by strictly disjoint file ownership and host resources.
- **1-hop sniper fast path (`<= 10` files):** Deterministic CI/test fixups affecting up to 10 files (`adaptive_topology.sniper_max_files: 10`) use `fractalpus bus launch-sniper` (single boot, auto-archived immediately on push) instead of multi-tier `L2 -> L3 -> worker` chains.
- **Hard `L4` ceiling:** `L3` is the deepest orchestration tier (`MAX_ORG_DEPTH = 3`); `L4` conversations are never launched.
- **Sidebar pinning & recursive auto-archive hygiene:** Only active `L0` and `L1` conversations are pinned. Every completion, retirement, or shift rotation recursively unpins and archives the conversation and all descendant `L2`/`L3`/sniper chats.
- **Disjoint ownership & shift-relay continuity:** Parallel authors never share a file. Long-running work rotates cleanly across bounded shifts rather than drifting inside a bloated context window.

![Shift Relay](../assets/shift-relay-animated.svg)

### Mutable Model Gearing

Model routing is decoupled from role definitions and stored in user-level config (`~/.config/fractalpus/config.json`) with optional repo-level overrides (`.ops/fractalpus.json`). Teams shift tiers dynamically across four gears—`eco`, `cruise`, `high`, and `overdrive`—matching model cost and reasoning depth to the task without rewriting prompts or org topology.

![Model Gearing Engine](../assets/model-gearing-engine-animated.svg)

- **Gear switching & policy:** [GEAR_SHIFTING.md](GEAR_SHIFTING.md) · [MODEL_GEARING_CONFIG.md](MODEL_GEARING_CONFIG.md)
- **CLI surface & ops lifecycle:** [wave11_cli.md](wave11_cli.md) · [OPS_LIFECYCLE.md](OPS_LIFECYCLE.md) · [STRATEGIC_CONTINUITY.md](STRATEGIC_CONTINUITY.md)

---

## 2. Cross-Harness Triad

Fractalpus coordinates up to three complementary runtimes inside one governed workflow:

1. **Primary Orchestration & Execution Swarm:** Runs the `L0 -> L1 -> L2 -> L3` hierarchy, parallel disjoint workers, and board-based coordination.
2. **Peer Sniper Challenger (Strictly Opt-In, Default `peer_sniper_enabled: false`, 1-Pass Cap):** Isolated cross-harness auditor invoked only when explicitly opted in for forensic audits, diff reviews, and adversarial cross-checks (`max_passes_per_pr = 1`, `peer_reviewers.codex.enabled: false`, `peer_reviewers.claude_code.enabled: false` by default). Zero silent external API calls occur.
3. **System-1 Hot-Loop (Optional):** Low-latency hosted `jev-1.16.0` API triage (`https://api.typesafe.ai`, strictly optional with deterministic offline parity) & deterministic offline guardrails for fast classification and watch loops before expensive reasoning tiers engage. Only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local.

![Cross-Harness Triad](../assets/cross-harness-triad-animated.svg)

- **Hot-loop & gates:** [JEV_HOT_LOOP.md](JEV_HOT_LOOP.md) · [JEV_SYSTEM1_GATES.md](JEV_SYSTEM1_GATES.md) · [jev_watch.md](jev_watch.md) · [JEV_LIVE_INTEGRATION.md](JEV_LIVE_INTEGRATION.md)
- **Cross-checks & merge train:** [behavioral_crosscheck.md](behavioral_crosscheck.md) · [MERGE_TRAIN_ASTRA.md](MERGE_TRAIN_ASTRA.md)

---

## 3. Pure-Stdlib Control Plane Primitives

All core governance, budget, code-graph, and memory primitives run on **pure Python 3.10+ standard library** with zero third-party runtime dependencies and fail-closed defaults.

### 3.1 Budget Ledger & Resilience (`fractalpus.budget`, `fractalpus.infra`)

- **`BudgetLedger` (SQLite WAL + `BEGIN IMMEDIATE`):** Multi-thread and multi-process-safe spend accounting using `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA busy_timeout=30000`, and up to `max_busy_retries=120` jittered exponential retries. Monetary values are stored as exact `Decimal` `TEXT` strings across `scope_caps`, `reservations`, and `window_spend` tables. Admission strictly enforces `spent_usd + active_reserved_usd + estimated_usd <= cap_usd` with TTL reaping and automatic lease rollback on exit.
- **3-Class `CircuitRegistry` / `CircuitBreaker`:** Single `threading.RLock`-guarded registry that never holds locks across `await` or user callbacks. Classifies failures via `ErrorClass`:
  - `TRANSIENT`: increments `consecutive_failures` toward `failure_threshold` (default `5`); auto-recovers via atomic epoch-stamped `HALF_OPEN` probes (`half_open_max_calls`).
  - `RATE_LIMIT`: applies exponential backoff with jitter (`rate_limit_base_backoff_s=1.0`, `rate_limit_max_backoff_s=60.0`) per key without permanent quarantine.
  - `PERMANENT`: immediately quarantines the specific key or circuit (`401`/`402`/`403`, billing/quota errors) until `reset()`.
- **Deep dive:** [budget_ledger_and_resilience.md](budget_ledger_and_resilience.md)

### 3.2 Incremental AST `RepoGraph`, `SymbolGuard` & `FactCard`

- **`RepoGraph` (`scripts/repo_graph.py`):** Per-repo SQLite WAL + FTS5 code graph at `<repo_root>/.ops/cache/code_graph.db` using `tokenize="unicode61 tokenchars '_'"` so snake_case identifiers stay intact. `update_incremental()` skips files whose `(mtime_ns, content_sha256)` are unchanged. `search_bm25f()` applies column weights `(name: 10.0, signature: 3.0, rel_path: 2.0, kind: 1.0)` with tie-break boosts and clarity confidence scoring.
- **`SymbolGuard` (`scripts/symbol_guard.py`):** Symlink-loop-safe containment (`_MAX_SYMLINK_HOPS = 16`), AST definition checks, and line-range validation returning a 5-value status taxonomy (`VALID`, `HALLUCINATED_PATH`, `HALLUCINATED_SYMBOL`, `IMPORTED_NOT_DEFINED`, `LINE_OUT_OF_RANGE`) with deterministic top-5 Levenshtein suggestions.
- **`FactCard` (`scripts/fact_card.py`):** Extracts canonical `ast_sha256` (without line/column attributes), enforces a sparsity guardrail (`sparse_mode = symbol_count < 3` -> `"docstring_only"`), classifies symbols into 5 `semantic_role` values (`threshold`, `limit`, `config`, `model`, `internal`), and verifies prose ownership claims via `check_grounding()`.
- **Deep dive:** [repo_graph_and_symbol_guard.md](repo_graph_and_symbol_guard.md)

### 3.3 World Contract, Pivot Controller, Quorum Policy & Calibration

- **`OrgPhysicsContract` & `OrgRuntimeBounds` (`fractalpus.bus_contract`):** Frozen contract locking `allowed_tiers = ("L0", "L1", "L2", "L3")` and `max_depth = 3`, paired with atomically validated mutable bounds (`max_inflight_tasks`, `max_payload_bytes`, `max_brief_chars`, `max_replan_passes`).
- **`PivotController` (`fractalpus.pivot_controller`):** Strictly monotonic, thread-safe FSM (`RUNNING -> PIVOT_REQUESTED -> REPLANNING -> COMMITTED | ESCALATED`). Blocks baseline synthesis while a pivot is in flight and rechecks state after `baseline_synthesis()` so committed plans can never be silently overwritten.
- **`QuorumBallot`, `FreshnessGate`, `PolicyGate` & `IntegrityCheck` (`fractalpus.quorum_policy`):**
  - `QuorumBallot`: blind, diverse-model voting that rejects homogeneous panels (`< 2` distinct model families), escalates ties, and enforces a strict `>` quorum ratio.
  - `FreshnessGate`: 64 KiB streaming SHA-256 with constant-time `hmac.compare_digest`.
  - `PolicyGate`: immediately discards free-text `context` (`del context`) and validates only structured paths and `argv` sequences.
  - `IntegrityCheck`: AST-aware stub/TODO scanner (exempting `Protocol`, `@overload`, `@abstractmethod`) plus strict ISO-8601 UTC timestamp validation.
- **`CalibrationStore` (`fractalpus.evolve_calibration`):** Append-only RFC-8259-safe JSONL store (`allow_nan=False`, quarantining non-finite confidences as `SUSPICIOUS`) with `min_samples = 20` gating and deterministic F1 / Youden's *J* threshold selection.
- **Deep dive:** [world_contract_pivot_quorum.md](world_contract_pivot_quorum.md)

### 3.4 Role Overlays, `O(1)` Memory Rollups & Blind Review

- **`RoleOverlay` (`scripts/role_overlay.py`):** Immutable, bounded suffix overlays (`DEFAULT_MAX_OVERLAY_CHARS = 800`) validated against 15 forbidden override phrases and stamped with a SHA-256 digest.
- **`MemoryRollup` (`scripts/memory_rollup.py`):** `O(1)` delta compaction seeking directly to authoritative `rollup.json["byte_offset"]` over newline-terminated UTF-8 JSONL, with case-safe `<scope_id>__<sha256[:8]>` isolation, `45` daily / `16` weekly retention, `MAX_ROLLUP_BYTES = 20480`, and dual-budget `recall_budgeted()` (`DEFAULT_RECALL_MAX_CHARS = 700`).
- **`BaselineScorer` (`scripts/baseline_scorer.py`):** Strict leave-one-out scorer excluding the target sample before slicing `prior[-window:]`.
- **`BlindExcerpt` (`scripts/blind_excerpt.py`):** Clean-room secret/email/path redaction, cross-platform lock-file queue transactions, finite positive TTLs, and hard deletion of `excerpt` and `metadata["excerpt"]` on finalization or expiry.
- **Deep dive:** [overlays_rollups_and_blind_review.md](overlays_rollups_and_blind_review.md)

### 3.5 `v1.10.0` ("The Zero-Stub Singularity") Live Wiring & Enforcers

- **Live Control Plane (`W18-A`, `W18-B`, `W18-C`):** `<5ms` (`4.685ms`) `symbol_guard_hook.py` + all 3 hooks LIVE in `hooks.json` (`W18-A #516`); SQLite-WAL `BudgetLedger`, 3-Class `CircuitRegistry`, `O(1)` `MemoryRollup`, and `PivotController` wired in `org_bus.py` / `org_bus_supervisor.py` (`W18-B #503`); CLI fleet observability + Rust DXGI `cul_cli.exe` + `3/3` signed tablets (`W18-C #515`).
- **Real Live `jev-1.16.0` Coarse-to-Fine Visual Pyramid (`W18-J` + `W18-L` + `W18-O`):** `IoU=0.924`, `83%` tile pruning, `100%` absent abstention, `542×` Tier-3->Tier-0 speedup (`414.88 ms ($0.01) -> 0.7645 ms ($0.00)`) mounted live in `VisualQaEngine` Tier-3, Rust `VisionClient`, and `fractalpus cul find`.
- **Real Self-Healing SmartScripts (`W18-M` + `W18-O`):** `fractalpus script record|compile|run|heal|rollback`, `v1 -> heal -> v2` `$0`-token execution.
- **Mechanical Anti-Stub & Anti-Theater Enforcer (`W18-N` + `W18-O`):** `scripts/borax_stub_audit.py --fail-on-p0` EXIT `0` LIVE in `org_vitals --assert-live` + CI, plus honest `self_host_dogfood.py`.
- **Consumer Auto-Upgrade (`W18-K`) & Helium/`eco` Slugs:** Automatic wheel->plugin `SessionStart` self-upgrade (`1.9.0 -> 1.10.0`) + Helium/`eco` verified model slugs (`gemini-helium-medium|low`) in `fractalpus.config.json`.

---

## 4. Living RSI, Adaptive Anomaly Detection & CLI Observability

In `v3.4.0`, Fractalpus provides **pure CLI / local-file observability and Living RSI** (`fractalpus/rsi/`) with zero HTTP dashboard server or browser daemon required:

- **Dad-Mode CLI Surfaces (`scripts/fractalpus_cli.py`, `fractalpus/live_probes.py`):**
  - `fractalpus status` — inspects plugin version, install mode/target, repo schema, and legacy conflicts.
  - `fractalpus doctor --fix` — validates config, git, `gh` CLI, hooks, repo state, and applies safe non-destructive repairs.
  - `fractalpus capabilities` (and `fractalpus capabilities --verify-live` via `fractalpus/live_probes.py`) — reports installed/repo versions, stale-checkout status, subsystems, and live/offline probe readiness.
  - `fractalpus top` — live ASCII tree of active agent conversations from local `.ops/` manifests.
- **Living RSI Runtime (`fractalpus/rsi/`):** Includes `daemon.py`, `loop.py`, `autopr.py`, `immutable_rails.py`, `telemetry_miner.py`, `policy_mutator.py`, `reflective_mutator.py`, `ephemeral_promoter.py`, and `anomaly_and_synthesis.py`.
- **Warm-up Adaptive Anomaly Detector:** `AdaptiveAnomalyDetector` transitions from `fallback` (`fallback_rate_threshold=5`) to `adaptive` z-score (`adaptive_z_threshold=3.0`) after dual-criteria warm-up (`warmup_min_samples=100` or `warmup_min_seconds=86400.0`), guarded by `min_count_floor=3` and `cooldown_seconds=60.0`. `ProposalSynthesizer` writes strictly advisory proposals (`advisory_only: true`, `auto_commit: false`) into `.ops/rsi_proposals/`.
- **Full Jeverage SHA-256 / Hash-Sealed Receipts:** Holdout gates (`fractalpus/holdout_gate.py`) and AutoPR pipelines (`fractalpus/rsi/autopr.py`) seal artifacts with canonical SHA-256 digests (`receipt_sha256`, `payload_sha256`, `receipt_sha256s`) and optional HMAC signatures (`hmac_signature`), with `JEV_API_KEY` strictly optional for deterministic offline-safe parity.
- **Deep dives:** [SHADOW-RSI-DAEMON.md](SHADOW-RSI-DAEMON.md) · [W23C_META_RSI_AND_MEGA_M.md](W23C_META_RSI_AND_MEGA_M.md) · [W24C_FRONTIER_ARENA_V2.md](W24C_FRONTIER_ARENA_V2.md)

---

## 5. Authorized, Zero-Stealth Computer Use Layer (CUL)

Fractalpus combines the Rust `fractalpus-cul` crate (`O v1` NDJSON Replay Lab) with the pure-stdlib Python CUL control plane (`fractalpus/cul/` + `fractalpus/cul_pool.py`), resolving UI actions strictly from cheapest deterministic tier to paid vision:

`Tier 0: CACHED_LOCATOR -> Tier 1: A11Y_TREE -> Tier 2: STRUCTURED_DOM -> Tier 3: VISION_FALLBACK`

![fractalpus-cul Computer Use Layer](../assets/fractalpus-cul-animated.svg)

- **`ElementStore` (SQLite WAL + FTS5/BM25F):** Indexes `ui_elements_meta` and `ui_elements_fts` with weights `(role_tag: 5.0, attrs: 3.0, visible_text: 1.0)` and `sqrt(gap_top2)` clarity gating. `lookup_tier0()` requires `min_confidence=0.80`, valid `viewport_hash`, non-demoted status, and `fail_count < max_fail_count` (default `2`).
- **`NativeBridge`:** Authorized local stdio/in-process transport with 4-byte little-endian `uint32` length-prefixed JSON framing, `MAX_MSG_BYTES = 1 MiB`, `DEFAULT_MAX_PENDING = 32` backpressure, and strict immutable `allowed_origins` pinning. Zero listening TCP ports, zero shell execution, zero stealth.
- **`PoolScheduler`:** Dual `BoundedSemaphore` pools isolating deterministic Tiers `0–2` (`tier0_2_slots=128`) from Tier `3` vision (`tier3_vision_slots=8`), backed by SQLite WAL monotonic fencing leases, per-app circuit breakers, and Tier-3 paid budget reservation/commit/refund.
- **`CulSessionPool` & global atomic kill switch:** Isolates concurrent agents on `headless_browser_cdp` and `virtual_display_container` (`max_concurrency=256`, `physical_cursor_shared=False`), while enforcing host-wide `max_concurrency=1` exclusivity for `local_desktop_exclusive`. Monotonic fencing tokens (`type(token) is int`) reject stale/expired/revoked calls. Tripping `.ops/cul_kill_switch` or `trigger_kill_switch()` revokes all leases in memory first and appends durable JSONL revocation receipts.
- **Modality Router & Skill Compiler:** `ModalityRouter` (`cli_api` -> `browser_dom_uia` -> `cul_dirty_tile_vision` -> `system2_llm`) pairs with `SkillCompiler` (`min_verified_runs >= 2`, SHA-256-sealed `CompiledSkillManifest`) and `SkillExecutor` (6-step guard pipeline with automatic `system2_fallback`).
- **MAX CUL v3 Visual QA & Offline Lab:** `fractalpus/cul/` includes `jev_vision_pyramid.py`, `visual_pr_gate.py`, `ab_diff_runner.py`, `counterfactual_harness.py`, `cdp_channel.py`, and `culd_client.py`. The offline static replay viewer (`docs/cul/Fractalpus-CUL-Lab.html`) is preserved with strict zero-network CSP.
- **Deep dives:** [cul/README.md](cul/README.md) · [cul_element_store_and_bridge.md](cul_element_store_and_bridge.md) · [cul_multi_agent_pool_b2.md](cul_multi_agent_pool_b2.md) · [W23D_CUL_VISUAL_PR_GATE.md](W23D_CUL_VISUAL_PR_GATE.md)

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
- **Deep dive:** [fractalwire_agent_comms.md](fractalwire_agent_comms.md)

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
| 6. Isolated CUL Pool | `cul_pool.py` | `8.067 ms` | Fencing, exclusive contention, kill-switch revocation (simulated control-plane drivers) |

- **Observer hook:** `hooks/dogfood_telemetry_hook.py` is a stdlib-only, strictly fail-open, **`< 5 ms` hot-path** observer (`< 1 ms` target in-process) that sanitizes secrets and local home paths before appending to `.ops/cognitive_traces.jsonl` and emitting compact non-blocking `[GRAVEYARD SCAR]` advisories.
- **Honesty invariant:** `unit_verified != live_verified`. Modeled token savings are labeled separately from measured outcomes, and policy changes revert automatically on negative or contaminated held-out runs.
- **Deep dives:** [self_host_dogfood_loop.md](self_host_dogfood_loop.md) · [SELF_HOST_LOOP.md](SELF_HOST_LOOP.md) · [META_RSI_VITALS.md](META_RSI_VITALS.md) · [MUTATION_GATE.md](MUTATION_GATE.md) · [RSI_ASTRA_LOOP.md](RSI_ASTRA_LOOP.md) · [RSI_NORTH_STAR.md](RSI_NORTH_STAR.md) · [RSI_WAVE11_TRANSFER.md](RSI_WAVE11_TRANSFER.md)

---

## 8. Additional Deep-Dive Index

| Area | Document |
| :--- | :--- |
| Cognitive Profiler & Trace-JIT | [cognitive_profiler_trace_jit.md](cognitive_profiler_trace_jit.md) |
| Blackboard & Collective IQ | [blackboard_collective_iq.md](blackboard_collective_iq.md) |
| Federated Swarm Protocol | [federated_swarm_protocol_e2.md](federated_swarm_protocol_e2.md) |
| Shadow Evolution & Eval Firewall | [shadow_evolution_f2.md](shadow_evolution_f2.md) · [eval_firewall_shadow_rsi.md](eval_firewall_shadow_rsi.md) |
| Active Executable Tablets & Mechanisms | [active_executable_tablets_j3.md](active_executable_tablets_j3.md) · [mechanism_index_h1.md](mechanism_index_h1.md) |
| BOED Scientist & Second-Order Recursion | [boed_scientist_i1.md](boed_scientist_i1.md) · [second_order_recursion_k1.md](second_order_recursion_k1.md) |
| Topology Arena & Tile Search | [topology_arena_l1.md](topology_arena_l1.md) · [JEV_TILE_SEARCH_AND_SPOOL.md](JEV_TILE_SEARCH_AND_SPOOL.md) |
| Setup & Frontier Research | [AGENT-SETUP.md](AGENT-SETUP.md) · [FRONTIER-RESEARCH.md](FRONTIER-RESEARCH.md) |
