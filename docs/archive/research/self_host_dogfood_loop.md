# Self-Hosting Dogfood Compounding Loop (`v1.8.0`)

> **Status & Grounding Note:** All six `v1.8.0` engine modules referenced below (`cognitive_profiler`, `trace_jit`, `blackboard_g1`, `modality_router`, `skill_compiler`, `federated_tablets`, `evolve_engine`, and `cul_pool`), the orchestrator `fractalpus/self_host_dogfood.py`, and the observer hook `hooks/dogfood_telemetry_hook.py` are now implemented and verified in this worktree. Live multi-wave org traffic ingestion via registered host hooks and real physical/CDP/Xvfb CUL backends remain pending; see Section 5 for the exact Honesty Ladder accounting.

---

## 1. Overview & Closing the Self-Hosting Compounding Gap

Shipping six pure-stdlib `v1.8.0` engines is necessary, **not** sufficient. An org OS that builds a cognitive profiler, a causal graveyard, a skill compiler, a zero-trust federated exchange, a shadow-evolution engine, and an isolated computer-use pool — while continuing to execute its own waves *around* them via ad-hoc prompts and manual memory — pays the engineering cost without receiving the compounding return.

The **self-hosting dogfood loop** closes that gap by routing Fractalpus's own development waves *through* all six engines in sequence:

1. **Observe every tool call cheaply and safely** via the fail-open `hooks/dogfood_telemetry_hook.py` (`PreToolUse` / `PostToolUse`) into `.ops/cognitive_traces.jsonl`.
2. **Profile and memoize recurring execution shapes** with `fractalpus.cognitive_profiler` and `fractalpus.trace_jit` so stable steps earn guarded fast paths while OOD inputs bail out cleanly to Tier 4 reasoning.
3. **Prevent repeat mistakes across agents** with `fractalpus.blackboard_g1` (`StigmergicBlackboard` + `CausalGraveyard`) and compact non-blocking advisories from `.ops/graveyard_scars_index.json`.
4. **Compile verified workflows into System-1 skills** using `fractalpus.modality_router` and `fractalpus.skill_compiler` so deterministic procedures stop burning LLM tokens.
5. **Share verified lessons without trusting prose** via `fractalpus.federated_tablets` content-addressed bundles, symmetric public-hygiene gates, and local re-verification callbacks.
6. **Promote only statistically justified improvements** through `fractalpus.evolve_engine` shadow trials (`SymmetricEProcess`, McNemar, paired bootstrap, and strict Pareto dominance) with honest-negative tracking and rollback pointers.
7. **Verify computer-use execution under isolation and kill-switch guarantees** with `fractalpus.cul_pool` (`CulSessionPool`, monotonic fencing tokens, and non-abstained telemetry).

Each wave produces sanitized, content-addressed receipts that harden the next wave.

---

## 2. Architecture Flow Across Waves

```mermaid
flowchart LR
    H["hooks/dogfood_telemetry_hook.py (PreToolUse / PostToolUse)"] -->|"fail-open append"| CT[".ops/cognitive_traces.jsonl"]
    CT -->|"CognitiveTraceLedger + summarize_traces"| CP["CognitiveProfiler + Trace-JIT (cognitive_profiler / trace_jit)"]
    CP -->|"trace summaries & bailout stats"| BB["StigmergicBlackboard + CausalGraveyard (blackboard_g1)"]
    BB -->|"export compact index"| GI[".ops/graveyard_scars_index.json"]
    GI -->|"non-blocking additionalContext"| H
    BB -->|"verified WAL trajectories"| SC["ModalityRouter + SkillCompiler (modality_router / skill_compiler)"]
    SC -->|"CompiledSkillManifest (SHA-256 sealed)"| FT["FederatedRegistry + export_bundle (federated_tablets)"]
    FT -->|"locally_verified rules & scars"| EV["Shadow-Evolution Engine (evolve_engine)"]
    EV -->|"promote_winner / negative_ledger.jsonl"| CUL["CulSessionPool Verification (cul_pool)"]
    CUL -->|"non-abstained receipts & health"| NW["Next Fractalpus Wave"]
    NW -->|"tool events"| H
```

---

## 3. How Each of the Six `v1.8.0` Engines Compounds Across Waves

### 3.1 Cognitive Profiler & Trace-JIT (`fractalpus.cognitive_profiler`, `fractalpus.trace_jit`)

- **Verified symbols:**
  - `fractalpus.cognitive_profiler`: `CognitiveTraceLedger`, `CognitiveTraceRecord`, `BindingClassification`, `ObserverOutcome`, `ReadResult`, `SpendBudgetGate`, `SpendDecision`, `SignatureSummary`, `CognitiveProfiler`, `summarize_traces`, `canonical_json`, `canonical_digest`.
  - `fractalpus.trace_jit`: `ReadSetMemoGraph`, `IRTGuard`, `non_null_guard`, `schema_guard`, `range_guard`, `digest_guard`, `TraceStep`, `SnapBailout`, `TraceExecutionResult`, `GuardedTrace`, `AblationArmMetrics`, `AblationReport`, `run_stack_descent_ablation`.
- **Compounding role:**
  - `CognitiveTraceLedger` appends canonical JSONL lines to `.ops/cognitive_traces.jsonl` with isolated observer boundaries (`record_safely`, `observe_safely`) so telemetry failures never drop already-paid work.
  - `summarize_traces` and `CognitiveProfiler` compute per-signature promotion/demotion recommendations (`PROMOTION_MIN_COUNT = 5`, `PROMOTION_MIN_PASS_RATE = 0.95`, `PROMOTION_MAX_RESIDUAL_SLOTS = 1`, `PROMOTION_MAX_BRANCH_VARIANTS = 4`, `DEMOTION_WINDOW_SIZE = 20`, `DEMOTION_MAX_BAILOUT_RATE = 0.15`).
  - `ReadSetMemoGraph` skips unchanged recomputations via canonical SHA-256 `read_digest` early-cutoff and output backdating.
  - `GuardedTrace` checks every `IRTGuard` pre-side-effect and captures a `SnapBailout` to `fallback_t4` when out-of-distribution inputs appear, keeping spend bounded through `SpendBudgetGate` exact-integer microdollar accounting.

### 3.2 Stigmergic Blackboard & Causal Graveyard (`fractalpus.blackboard_g1`)

- **Verified symbols:**
  - `StigmergicBlackboard`, `BlackboardEntry`, `DeliveryRecord` (`publish`, `deliver`, `acknowledge_consumed`, `pending_for_consumer`, `query_ranked`, `render_injection`, `save`, `load`).
  - `CausalGraveyard`, `CausalScar` (`record_scar`, `invalidate_scar`, `is_valid_at`, `update_guard_e_value`, `query_active`, `causal_ancestry`, `causal_descendants`, `save`, `load`).
  - `PlanCrossoverEngine`, `PlanBranch`, `DistinguishingInput`, `CrossoverResult`, `PeerReputationLedger`, `ExecutionReceipt`, `PeerAuditRecord`.
- **Compounding role:**
  - `StigmergicBlackboard` coordinates parallel agents via TTL-decayed, salience-ranked artifacts under a strict `< 800`-char injection budget (`DEFAULT_INJECTION_BUDGET_CHARS = 799`), filtering expired entries before any custom ranker runs and tracking independent `(artifact_id, consumer_id)` delivery vs. consumption.
  - `CausalGraveyard` stores bi-temporal scars (`valid_at` / `invalid_at`) with cycle-checked causal ancestry. Noisy false-positive guards are monitored by an anytime-valid sequential e-process (`quarantine_threshold = 20.0`, `alpha = 0.05`) so valid repeat-mistake guards stay active while noisy guards auto-quarantine.
  - Active scars export to `.ops/graveyard_scars_index.json` so `hooks/dogfood_telemetry_hook.py` can inject compact non-blocking advisories directly into matching tool calls.
  - **Integration note on `query_graveyard_for_brief`:** Implemented in `fractalpus/self_host_dogfood.py` (not in `fractalpus/blackboard_g1.py`) as `query_graveyard_for_brief(globs, tags=(), ops_dir=None, limit=5)` paired with `format_brief_scar_advisories(advisories)`. It reads `<ops_dir>/graveyard_scars_index.json` when present and falls back gracefully to `DEFAULT_SEED_SCARS` when `ops_dir` is `None` or unseeded.

### 3.3 Modality Router & WAL / Workflow Skill Compiler (`fractalpus.modality_router`, `fractalpus.skill_compiler`)

- **Verified symbols:**
  - `fractalpus.modality_router`: `ModalityTier`, `ModalityOutcome`, `ModalityBudget`, `ModalityRoutingError`, `ModalityAttemptResult`, `ModalityEscalationStep`, `ModalityRouteRequest`, `ModalityRouteReceipt`, `ModalityRouter`.
  - `fractalpus.skill_compiler`: `CompilationGateError`, `TrajectoryStep`, `VerificationReceipt`, `WorkflowTrajectory`, `InputParamSpec`, `SkillCondition`, `CompiledSkillManifest`, `SkillCompiler`, `SkillExecutionReceipt`, `SkillExecutor`.
- **Compounding role:**
  - `ModalityRouter` executes the cheapest deterministic tier first (`cli_api` -> `browser_dom_uia` -> `cul_dirty_tile_vision` -> `system2_llm`), enforcing per-tier latency/cost budgets and request-level `max_total_cost_units` with zero silent failures.
  - `SkillCompiler` ingests verified WAL JSONL trajectories (`min_verified_runs >= 2`), enforces strict non-`bool` integer verification checks (`VerificationReceipt.is_deterministically_verified()`), parameterizes inputs, and emits a SHA-256-sealed `CompiledSkillManifest`.
  - `SkillExecutor` runs the 6-step guard pipeline (`rollback_disabled`, `skill_disabled`, input schema validation, preconditions, manifest integrity + template render + `step_runner`, postconditions) and falls back cleanly to `system2_fallback` with structured receipts on any violation.

### 3.4 Zero-Trust Federated Tablets Publisher & Local Verifier (`fractalpus.federated_tablets`)

- **Verified symbols:**
  - `FederatedBundle`, `FederatedRegistry`, `PublisherKeyring`, `VerificationResult`, `BundleRecord`, `SyncReport`, `PruneReport`, `HygieneViolation`, `HygieneViolationError`, `IntegrityError`, `canonical_json_bytes`, `compute_bundle_id`, `scan_bundle_hygiene`, `verify_bundle_integrity`, `export_bundle`.
- **Compounding role:**
  - Reusable rules (`knowledge_tablet`), witness-backed failure records (`graveyard_scar`), and honest benchmark outcomes (`eval_receipt`, preserving `pass`, `fail`, `inconclusive`, and `negative`) are content-addressed with `sha256:<64-hex>` bundle IDs and mandatory `reason` + `expiry_utc`.
  - `scan_bundle_hygiene` runs fail-closed on **both** `export_bundle` and `FederatedRegistry.import_bundle`, blocking secrets, sensitive key names, private key headers, machine-local paths, RFC1918 addresses, and custom forbidden patterns.
  - Receivers ignore `remote_claims` and promote a `knowledge_tablet` to `locally_verified` only after an injected local `tablet_verifier` callback returns `passed=True`. Optional HMAC-SHA256 signing via `PublisherKeyring` authenticates publishers in constant time.

### 3.5 Autonomous Shadow-Evolution Cycle (`fractalpus.evolve_engine`)

- **Verified symbols:**
  - `MutationProposal`, `MutationManifest`, `create_mutation_proposal`, `validate_mutation_proposal`, `HeldOutSplitSpec`, `create_heldout_split`, `verify_split_isolation`, `compute_behavioral_digest`, `load_evaluation_receipt`, `PairedTaskOutcome`, `ShadowTrialReceipt`, `run_paired_shadow_trial`, `NegativeResultLedger`, `PromotionArtifact`, `promote_winner`, `rollback_promotion`, `PruneProposal`, `run_auto_prune`.
- **Compounding role:**
  - Every candidate improvement is constrained to a single surface (`routing`, `prompts`, `memory`, or `cul_heuristics`), bounded patch size, explicit `reason`, `expiry_utc` / `max_waves`, and `rollback_pointer`.
  - `run_paired_shadow_trial` verifies the pinned `EvaluatorManifest`, checks held-out split isolation, freezes an `ImproverContract` using `NegativeResultLedger.failed_digests()` *before* scoring the candidate, enforces safety/honesty hard vetoes, and requires strict Pareto dominance alongside anytime-valid significance (`SymmetricEProcess`, `exact_mcnemar_test`, `paired_bootstrap_ci`).
  - Failed candidates stay permanently in `negative_ledger.jsonl` so subsequent waves do not waste budget retrying dead ideas. `promote_winner`, `rollback_promotion`, and `run_auto_prune` manage lifecycle transitions with receipted rollback pointers.
  - The existing `fractalpus evolve` CLI (`propose`, `shadow-run`, `prune`, `status`) is already live in `fractalpus/cli.py`.

### 3.6 Isolated Computer-Use Pool Verification (`fractalpus.cul_pool`)

- **Verified symbols:**
  - `CulSessionPool`, `SessionBackendDriver`, `BackendHandle`, `SessionLease`, `ActionResult`, `HeadlessBrowserCdpDriver`, `VirtualDisplayContainerDriver`, `LocalDesktopExclusiveDriver`, `CulPoolError`, `KillSwitchTrippedError`, `FencingViolationError`, `IsolationViolationError`, `PoolCapacityError`, `ExclusiveLeaseContentionError`, `BackendNotFoundError`.
- **Compounding role:**
  - `CulSessionPool` isolates concurrent agents on per-session backends (`headless_browser_cdp`, `virtual_display_container`) with zero shared physical cursor contention, while enforcing host-wide `max_concurrency=1` exclusivity for `local_desktop_exclusive`.
  - Monotonic integer fencing tokens and monotonic-clock TTLs reject stale, expired, released, revoked, or wrong-type tokens (`FencingViolationError`).
  - The atomic kill switch (`.ops/cul_kill_switch` sentinel + internal flag) revokes all leases in memory first and writes durable JSONL revocation receipts to `.ops/cul_pool_telemetry.jsonl`.
  - `status()["healthy"]` enforces honest non-abstained accounting: if the kill switch is active, all actions abstained, or all actions failed, pool health reports `False`.

---

## 4. CLI Usage & Hook Opt-In Setup

### 4.1 `python -m fractalpus.self_host_dogfood` CLI

Implemented in `fractalpus/self_host_dogfood.py` using flat flags (no subcommands):

| Flag | Default | Purpose |
| :--- | :--- | :--- |
| `--repo-root` | `.` | Repository root to inspect (read-only). |
| `--ops-dir` | `.ops/self_host_dogfood` | Directory where dogfood state, ledgers, tablets, and indexes are written. |
| `--live` | default mode | Run full live-mode verification (mutually exclusive with `--unit-only`). |
| `--unit-only` | `false` | Run unit-safe verification without live subprocesses (mutually exclusive with `--live`). |
| `--json-out` | `None` | Optional path to write the full JSON report (or `{"advisories": [...]}` in recall mode). |
| `--query-globs` | `None` | Comma-separated globs enabling graveyard recall mode instead of running a full cycle. |
| `--query-tags` | `None` | Comma-separated tags used alongside `--query-globs` in graveyard recall mode. |

```bash
# Run full 6-engine live-mode verification and write receipt outside the repo
python -m fractalpus.self_host_dogfood --repo-root . --ops-dir /path/to/ops/self_host_dogfood --live --json-out /path/to/ops/dogfood_live_receipt.json

# Run unit-safe verification without live subprocesses
python -m fractalpus.self_host_dogfood --repo-root . --ops-dir .ops/self_host_dogfood --unit-only

# Query pre-launch Causal Graveyard advisories (recall mode)
python -m fractalpus.self_host_dogfood --ops-dir .ops/self_host_dogfood --query-globs "docs/**,tests/**" --query-tags "pytest,docs"
```

For shadow-evolution operations already live in `fractalpus/cli.py`, use `fractalpus evolve`:

```bash
fractalpus evolve status --state-dir .ops/evolve --current-wave 17 --dry-run --json
```

### 4.2 Opt-In Hook Registration (`hooks/dogfood_telemetry_hook.py`)

`hooks/dogfood_telemetry_hook.py` is designed as a **stdlib-only, strictly fail-open, `< 5ms` hot-path** observer (target `< 1ms` in-process):

- Always exits `0` and catches all exceptions internally (even on malformed JSON, binary stdin, unreadable paths, or missing `.ops` directories).
- Never blocks or denies tool execution and never emits `permissionDecision: "deny"`.
- Sanitizes secrets and machine-local home paths to `<REDACTED>` / `<USER_HOME>` **before** appending to `<ops_dir>/cognitive_traces.jsonl` and **before** emitting any advisory.
- Reads `<ops_dir>/graveyard_scars_index.json` (with built-in fallback coverage for 5 core scars: `narrow-pytest-doc-regression`, `passive-tablet-premature-closure`, `retrieval-dict-vs-tuple-schema-mismatch`, `windows-file-locked-wheel-reinstall`, `stale-plugin-metadata-version-drift`). When a pattern matches, emits one compact non-blocking JSON line (`{"additionalContext": "[GRAVEYARD SCAR] <scar_id>: <concise advisory>"}`); otherwise exits silently.

Supported opt-in environment variables (used as fallback when stdin is empty/TTY/absent):

| Env Var | Purpose | Default |
| :--- | :--- | :--- |
| `FRACTALPUS_OPS_DIR` | Target `.ops` directory for `cognitive_traces.jsonl` and `graveyard_scars_index.json` | `<workspace>/.ops` or `.ops` |
| `FRACTALPUS_HOOK_EVENT` | Event type label (`PreToolUse`, `PostToolUse`, `tool_call`) | `tool_call` |
| `FRACTALPUS_TOOL_NAME` | Tool name fallback when stdin payload omits it | `""` |
| `FRACTALPUS_TOOL_INPUT` | JSON string or plain text input fallback | `""` |

Ready-to-copy hook registration snippet (replace `<USER_HOME>` and `<REPO_ROOT>` with your local paths):

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": ".*",
        "hooks": [
          {
            "type": "command",
            "command": "python -B <REPO_ROOT>/hooks/dogfood_telemetry_hook.py",
            "env": {
              "FRACTALPUS_HOOK_EVENT": "PreToolUse",
              "FRACTALPUS_OPS_DIR": "<USER_HOME>/workspace/.ops"
            }
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": ".*",
        "hooks": [
          {
            "type": "command",
            "command": "python -B <REPO_ROOT>/hooks/dogfood_telemetry_hook.py",
            "env": {
              "FRACTALPUS_HOOK_EVENT": "PostToolUse",
              "FRACTALPUS_OPS_DIR": "<USER_HOME>/workspace/.ops"
            }
          }
        ]
      }
    ]
  }
}
```

---

## 5. Honesty Ladder Accounting

Do **not** conflate unit-verified contracts, live execution, measured benefits, and modeled benefits. Update a cell below only with an attached command receipt from a real run.

The Wave 2 receipt recorded below comes from `dogfood_live_receipt.json` (`ts_utc: 2026-12-20T10:36:49.679239Z`, `overall_status: ok`, `6/6` stages `ok`, total modeled tokens saved across Stages 1 & 3 = `2800`, clearly labeled modeled — not a live SLA). The full live receipt is written outside the repository to the ops directory and is never committed to git.

| Component | `unit_verified` | `live_verified` | `measured_benefit` | `modeled_benefit` |
| :--- | :--- | :--- | :--- | :--- |
| **Cognitive Profiler & Trace-JIT** (`cognitive_profiler.py`, `trace_jit.py`) | Yes — deterministic suite (`tests/test_cognitive_profiler_m1.py`) and `run_stack_descent_ablation()`. | Stage receipt `status: ok` (`latency_ms: 16.577`); live multi-wave org traffic via registered hook is still pending. | `records_ingested: 6` (`deterministic_seed`), `memo_cache_hits: 2`, `observed_jit_zero_token_passes: 1`, `promotion_candidates: 1`. | `estimated_tokens_saved: 2000` (synthetic assumption: 1000 tokens per bypassed T4 call; not a live SLA). |
| **Blackboard & Causal Graveyard** (`blackboard_g1.py`, `self_host_dogfood.py`) | Yes — `tests/test_blackboard_g1.py`; `query_graveyard_for_brief` and `format_brief_scar_advisories` implemented in `fractalpus/self_host_dogfood.py`. | Stage receipt `status: ok` (`latency_ms: 27.262`). | `active_scars_indexed: 5`, `brief_advisories_matched: 3`, `injection_preview_chars: 549` (`< 800`). | `estimated_repeat_incidents_avoided: 0` (qualitative prevention of repeat scar incidents via pre-launch brief recall). |
| **Modality Router & Skill Compiler** (`modality_router.py`, `skill_compiler.py`) | Yes — `tests/test_modality_router_g2.py` and `docs/modality_router_skill_compiler_g2.md`. | Stage receipt `status: ok` (`latency_ms: 13.871`). | `modality_cli_api_hits: 2`, `system1_skills_compiled: 1` (`public-hygiene-gate-v1-0-0`), `system1_replay_hits: 1`. | `estimated_tokens_saved: 800` (modeled assumption: 800 tokens per System-1 replay; not a live SLA). |
| **Federated Tablets Exchange** (`federated_tablets.py`) | Yes — `tests/test_federated_tablets_e2.py`. | Stage receipt `status: ok` (`latency_ms: 35.66`). | `signed_bundles_verified: 3`, `bundles_admitted: 3`, `hygiene_violations: 0`. | Zero-trust local verification + symmetric hygiene gate modeled to prevent poisoned-rule admission and secret leakage. |
| **Shadow-Evolution Engine** (`evolve_engine.py`, `fractalpus evolve`) | Yes — engine module and live CLI parser (`fractalpus/cli.py`). | Stage receipt `status: ok` (`latency_ms: 412.226`), `firewalled_subprocess_used: true`, `split_isolation_ok: true`. | `candidates_evaluated: 2`, `candidates_promoted: 1` (`dogfood_scar_advisory_v1`), `candidates_rejected: 1` (`dogfood_noop_regression_v1`, `candidate_b_mcnemar_p: 0.000488`, reasons `not_pareto_dominant`, `e_process_not_significant`), `negative_ledger_entries: 1`. | Anytime-valid `SymmetricEProcess` (`alpha = 0.05`, threshold `40.0`) + honest-negative ledger modeled to stop noisy promotions and repeat failed trials. |
| **Isolated CUL Pool** (`cul_pool.py`) | Yes — reference drivers enforce real fencing, concurrency, and kill-switch semantics. | Stage receipt `status: ok` (`latency_ms: 8.067`), `driver_mode: isolated_control_plane_simulated` (simulated control-plane drivers; zero physical OS input). | `isolation_checks_passed: 2`, `fencing_check_passed: true`, `exclusive_contention_passed: true`, `kill_switch_revoked_count: 2`. | Zero shared physical cursor contention up to `256` sessions per isolated backend (driver-contract cap, not a load-test SLA). |
| **Telemetry & Scar Hook** (`hooks/dogfood_telemetry_hook.py`) | Implemented on disk; unit test verification runs via `tests/test_self_host_dogfood.py` (no pytest latency receipt recorded yet). | Pending live host registration across Antigravity / Claude / Codex. | None claimed yet. | Fail-open `< 5ms` hot-path design modeled to capture real tool traces without slowing operator loops. |
