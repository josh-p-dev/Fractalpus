# Fractalpus (`v3.8.0`) — Agent-Native Setup & Configuration Reference

**Plain-English intro:** If you've ever watched a single AI coding session lose the plot halfway through a big feature, overwrite its own work, or burn tokens re-explaining the repo, Fractalpus fixes that. It turns any repository into a coordinated multi-agent team with strict file ownership, automatic context recovery, built-in safety guardrails, and GitHub Issues as shared memory — using pure Python 3.10+ stdlib with zero third-party dependencies.

This guide is for both human maintainers and autonomous AI agents (Antigravity, Codex, Claude Code, Cursor, or custom harnesses) installing, configuring, and verifying **Fractalpus `v3.8.0`** (*Octopus fractalis agenticus*).

> **For Agents Reading This Repo:** If a user asks you to set up, onboard, configure, tune, or upgrade Fractalpus in their repository, **follow [`AGENT-ONBOARDING-INTERVIEW.md`](AGENT-ONBOARDING-INTERVIEW.md) first**. It provides the Phase 0 auto-inspection checklist, Day-1 branching setup interview, and Day-2+ lifecycle routing table, linking back here only for deep schema/CLI details.

> **Flagship docs:** [`../README.md`](../README.md) · [`ARCHITECTURE.md`](ARCHITECTURE.md) · [`FRONTIER-RESEARCH.md`](FRONTIER-RESEARCH.md) · [`../llms.txt`](../llms.txt) (ultra-compact machine manifest).

---

## 1. Prerequisites

- **Python 3.10+** (pure stdlib — zero third-party packages required)
- **Git** (for feature-branch/PR workflow and `worktree` hygiene)
- **GitHub CLI (`gh`)** *(optional, recommended)* — enables `fractalpus board` Epics, Sub-Issues, `audit`, and `fractalpus doctor` board checks
- **Antigravity / Codex / compatible harness** supporting `hooks.json` lifecycle hooks (`SessionStart`, `PreInvocation`, `PreToolUse`)

---

## 2. Cross-OS Installation

### Self-Contained Wheel Install (Recommended — Zero Clone)

Fractalpus packages a collision-free `fractalpus/` Python namespace (`fractalpus.cli`, `fractalpus.org_bus`, `fractalpus.gh_board`, `fractalpus.config_loader`, `fractalpus.migrations`, `fractalpus.hooks`) with the complete plugin tree bundled inside `fractalpus/_plugin_root/` via the in-tree PEP 517 backend (`fractalpus/_build_backend.py`) and wheel data files including `share/fractalpus/assets/logo.svg` (sourced from `assets/logo.svg`). Top-level `scripts/` and `hooks/` packages are never installed into downstream `site-packages/`.

**Option A — Pinned `v3.8.0` Release Wheel (One-Liner):**

```bash
pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v3.8.0/fractalpus-3.8.0-py3-none-any.whl
fractalpus install --mode copy
fractalpus doctor --repo /path/to/your-repo
```

**Option B — Track `main` Directly:**

```bash
pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy
fractalpus doctor --repo /path/to/your-repo
```

### Editable Local Clone (For Contributors)

Clone the repository and install the `fractalpus` console entry point (zero runtime dependencies):

```bash
git clone https://github.com/josh-p-dev/Fractalpus.git
cd Fractalpus
pip install -e .
```

*(If you skip `pip install -e .`, invoke any command directly via `python -m fractalpus.cli <command>`.)*

### Link or Copy Into Your Plugins Directory

```bash
# Default: symlink into Antigravity's plugins directory
fractalpus install

# Explicit copy mode (recommended on Windows without Developer Mode / symlink rights)
fractalpus install --mode copy --force

# Custom destination (e.g., repo-local team sharing)
fractalpus install --target /path/to/your-repo/.agents/plugins/fractalpus --mode copy
```

| OS | Notes |
| :--- | :--- |
| **Windows (PowerShell 5.1+)** | If `fractalpus install` cannot create a symlink due to OS permissions, rerun with `--mode copy`. Separate commands with `;` rather than `&&` in PowerShell 5.1; keep worktrees/caches off system drives via `paths.worktree_root`. |
| **macOS** | Symlink mode works out of the box. Ensure `python3` or `python` points to Python 3.10+. |
| **Linux** | Symlink mode works out of the box. `hooks.json` automatically falls back from `python` to `python3` (`python ... \|\| python3 ...`). |

---

## 3. Bootstrap Any Repository (`fractalpus init`)

```bash
fractalpus init --auto                    # defaults to current directory (.)
fractalpus init --auto /path/to/your-repo # or pass an explicit path
```

Useful flags:

| Flag | Purpose |
| :--- | :--- |
| `--auto` | Day-1 polyglot profiling across root and nested package manifests; auto-wires `merge_train.default_test_cmd` (detected test runner(s), never defaulting to `pytest` for non-Python repos) and stack-seeded `merge_train.high_risk_globs` (consumed by `merge_train.assess_risk`); auto-detects `github.repo` (`owner/repo`) from `git remote get-url origin` (SSH or HTTPS) and enables `github.enforce_issue_binding: true` and `require_sub_issues_per_wave: true` when configured, or sets both to `false` (local-first) when `github.repo` is empty/unconfigured |
| `--interactive` | Run guided interactive setup prompts |
| `--github-repo <owner/name>` | Bind the repository's GitHub Issues board (`github.repo`) |
| `--worktree-root <dir>` | Write machine-local worktree root into gitignored `.ops/fractalpus.local.json` |
| `--ops-runtime-dir <dir>` | Write machine-local runtime ops directory into gitignored `.ops/fractalpus.local.json` |
| `--project <name>` | Override the project name stamped into `AGENTS.md` and `.ops/` |
| `--mission <text>` | Seed the initial mission statement in `.ops/MISSION.json` |
| `--preset <name>` | Apply a preset (`balanced`, `frontier-heavy`, `budget-fast`) to `.ops/fractalpus.json` immediately |
| `--codex-hooks` | Stamp portable `.codex/hooks.json` + `.codex/run_hook.py` (zero hardcoded machine paths) |
| `--force` | Overwrite existing generated files |

Files stamped by `fractalpus init`:

- `AGENTS.md` — Lean `< 1,000`-token Layer-2 project cartridge (with Cross-Harness Org Kernel)
- `.ops/fractalpus.json` — Portable per-repo override config (inherits all unset keys from plugin defaults)
- `.ops/fractalpus.lock.json` — Day-1 plugin/config lockfile so `fractalpus doctor` passes `config_lock_sync` immediately
- `.ops/fractalpus.local.json` — Optional gitignored machine-local overrides (`paths.worktree_root`, `paths.ops_runtime_dir`, etc.)
- `.ops/MISSION.json` — Mechanical mission authority gate (`status`, `scope_repo`, `superseded_by`)
- `.ops/CURRENT.md` — Compact live status board auto-injected on `SessionStart`
- `.ops/pcp/project.md` — Project-specific overlay composed automatically by `/pcp`
- `.codex/` *(with `--codex-hooks`)* — Portable cross-harness hook bridge

### Day-1 Polyglot `init --auto` & Offline-Safe `doctor`

- **Polyglot profiling (`init --auto`):** Zero-config discovery across root and nested monorepo package manifests (**Python / TS / Rust / Go**), auto-wiring `merge_train.default_test_cmd` with the detected test runner(s) (never falling back to `pytest` on non-Python repositories) and seeding `merge_train.high_risk_globs` routed through `scripts/ci_router.py` and consumed by `merge_train.assess_risk`. When `git remote get-url origin` resolves to a GitHub `owner/repo` (SSH or HTTPS), `github.repo` is populated with `github.enforce_issue_binding: true` and `require_sub_issues_per_wave: true`; when `github.repo` is empty/unconfigured, both flags default to `false` for local-first operation.
- **Offline-safe diagnostics (`fractalpus doctor`):** Reports detected repository binaries on `PATH` under `repo_toolchains` (`PASS`/`WARN`) and surfaces optional accelerators (`jev`, `astra`) under `accelerators` as `ready` or `degraded_offline_safe` (advisory only — never `FAIL`). Pass `--fix` to auto-fix `.ops/fractalpus.lock.json` version drift and orphaned staging directories.
- **Capability discovery & bridges (`fractalpus discover`):** Probes agent harnesses, toolchains, and primitive gaps, and exports/checks idempotent cross-harness bridges (`--export-bridges [--harnesses codex,claude,cursor,generic] [--dry-run] [--check]`). See [`CROSS_HARNESS_DISCOVERY.md`](CROSS_HARNESS_DISCOVERY.md).
- **Helium `eco` defaults:** Default `eco` gear tier routing locks `l1` and `l2` to `gemini-helium-medium` and `l3`, `l3_subagent`, `worker`, and `subagent` to `gemini-helium-low`.

<!-- FRACTALPUS:AUTOGEN:START -->
> **Live Release Summary (`v3.8.0` — Auto-Synced):**
> - **Parallelism Default:** `#unlimited` (`null`) across all tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`, `default_max_l2_per_l1`) — zero arbitrary slot caps; bounded only by disjoint file ownership and physical backpressure.
> - **Hosted vs. Local Tier Split:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`, strictly optional with deterministic offline parity); only local deterministic tiers (**UIA / DXGI / DOM / SmartScripts**) run at `$0` local.
> - **Verified Surface Parity:** `82` top-level `fractalpus` CLI commands · `5` PCP levels × `9` core PCP roles · `18` bundled skills · `68` scripts.
> - **Latest Highlights (`v3.8.0` from `CHANGELOG.md`):**
>   - **Wave 12 Monolith Extinction (`#2168`, `#2206`, `#2215`):** Shattered the Top-3 Amdahl contention locks (`19,505 -> 727` LOC across `fractalpus/commands/cli_cells/`, `fractalpus/bus_cells/`, and…
>   - **Rev 39/40 Hyper-Parallelism, Never-Freeze Ops & QualityMaxx Defaults (`#2184`, `#2173`, `#2172`, `#2196`, `#2204`/`#2214`, `#2169`/`#2207`, `#2174`, `#2192`, `#2205`, `#2208`, `#2216`):** Shipped elastic…
>   - **Ghost Hands v2 Body (`#2197`, `#2199`, `#2181`, `#2188`, `#2193`, `#2195`, `#2179`):** Shipped Cross-HDESK Choreography Barriers + Focus-Theft Guard, Transactional Visual Assertions & Rollback, Set-of-Mark…
>   - **Self-Evolving Brain, Economics, Proof & Bridges (`#2162`, `#2180`, `#2200`, `#2175`, `#2176`, `#2164`, `#2201`, `#2178`, `#2194`, `#2183`, `#2185`, `#2189`, `#2191`, `#2187`, `#2202`, `#2170`, `#2177`…
> - **Single-Source Sync Gate:** `python -B scripts/sync_living_docs.py --write` (deterministic, offline-safe CI parity check).
<!-- FRACTALPUS:AUTOGEN:END -->

### What Shipped in `v3.3.0` ("Wave 6 Sleep Consolidation, Always-On Static Gates, Auto-CUL Visual Gate, RepoGraph Wave Planner & Crucible Cures")

7 merged Wave 6 PRs (`0080b11..4988358`, `65 files changed, +29,611 / -962`):

- **Sleep Consolidation & Living Brain Engine (`#1696`, `41fe18e`):** Auto-graveyard antibody injection, cognitive-trace to `$0` SmartScript mining, GEPA evolving specialization overlays, watch/shift compaction, and post-release sleep consolidation.
- **Always-On CI Invariants & Bus/Hook Hardening (`#1716`, `7a5ae82`):** Pinned always-on CI invariants in `fast-gate-static`, `<9s` parallel `pre-pr-verify` `$0` SmartScript, `#1663` bus watch leak cure, `#1679` Mode A L3 sync, and hardened CoS / RED rotation guards.
- **Auto-CUL Visual PR Gate, Hosted Jev Triage & Light-Mode SVGs (`#1713`, `e629398`):** Auto-CUL Visual PR Gate, sub-200ms hosted Jev API (`https://api.typesafe.ai`, `jev-1.16.0`) pre-PR triage, and Light-Mode SVG polish across `assets/`.
- **RepoGraph Co-Change Wave Planner & Speculative Patch Tournament (`#1717`, `b2df265`):** Disjoint wave planning (`464ms`, `0` overlaps) and Box-A/Box-Z Speculative Patch Tournament (`6.43x` speedup).
- **Wave 6-4 Crucible Bug Eradication & Live Cost Telemetry (`#1719`, `8571a1f`):** Linked-worktree `.ops/` inheritance (`#1675`), CRLF SmartScripts integrity (`#1676`), `memory_rollup` tiny-cap & proxy (`#1677`), nested polyglot detection & wheel-safe `worktree_gc` (`#1678`), `gh_board` CLI polish (`#1680`), and truthful hosted Jev API `cost_usd_est` summation plus `$0` SmartScripts telemetry in `fractalpus/status_reader.py`.
- **Static Bare-Import Gate & Hosted Jev Wording Hygiene (`#1744`, `b5ca362`):** Pinned `tests/test_no_bare_scripts_import.py` into `fast-gate-static` & `pre-pr-verify` SmartScript and scrubbed legacy wording across `scripts/org_vitals.py`, `docs/JEV-SETUP.md`, `docs/JEV-SYSTEM1-ROUTER.md`, and `assets/fractalpus-cul-animated.svg`.
- **Thread-Safe Parallel Sibling Module Loader (`#1752`, `4988358`):** Process-wide per-key `threading.RLock` registry in `scripts/_sibling_loader.py` eliminating the parallel `sys.modules` partial-initialization race in `capabilities --verify-live` (raising `SingularityArena` Domain 1 pass rate `0.800 -> 1.000`, `13/13 = 100%`).
- **Verified Receipts (`4988358`):** Fast Delta Gate `14/14 PASS` in `74.38s` (`113/113 WIRED_LIVE`, `0` anti-theater, `1,072` hygiene files `0` findings, `immutable_rails` `32/32`, `clean_room` `39.81s`, `capabilities --verify-live` `1900.1ms` / internal `1229.32ms` `17 LIVE + 6 UNIT / 0 FAILED`, `status` `237.86ms`, hosted Jev API `153.43ms` text / `183.66ms` vision raw-SHA matched, `cul_cli.exe` `16.72ms`) and live `SingularityArena` `v3.2.0 -> 4988358` `PASS` (`exit 0`, `e-value: 0.5`, Aggregate `0.923 -> 1.000` `13/13`, `d2_memory_rollup_rps` `1742.56 -> 2160.27 rec/s` `+24%`, Domain 3 `0.92x`, `0` Visual FP/FN).

### What Shipped in `v3.2.0` ("Wave 5 Singularity Triad, Fast CI, Living RSI, Bulletproof Bus, Downstream UX & Flagship README")

8 merged Wave 5 + README Mega Overhaul PRs (`917d9c4..572799f`, `90 files changed, +29,652 / -3,233`):

- **v3.x Visual Studio (`#1646`, `65f86d2`):** 11 modernized dark/light animated & hero SVGs (`assets/**`, `11/11` `VisualPrGate` PASS at `$0.00`).
- **Frontier Singularity Triad (`#1664`, `55fd972`; `#1674`, `536d095`):** Uncheatable `v3.N` vs `v3.N+1` Multi-Domain Holdout Arena (`scripts/singularity_arena.py`) and Autonomous Friction-to-PR Immune System (`scripts/friction_to_pr.py`, `docs/SINGULARITY-ARENA.md`), zero `sys.path` mutations.
- **`<45s` AST-Incremental & `<30s` Docs/Release PR CI (`#1669`, `540e44d`):** `RepoGraph.fast_impact_tests` (`0.13s` cold), parallel static gate, dynamic shard matrix, and fast-path docs/release routing.
- **Living RSI & SmartScripts Mastery (`#1660`, `4489c77`):** `rsi cycle` wheel packaging, `rsi consult` disk fallbacks & index sync, `TelemetryMiner` Wave 1–4 schema alignment, positive `rsi propose` audit events, and live Jev motif labeling.
- **Bulletproof Bus Supervisor (`#1667`, `edda717`):** `>180s` subtree stall detector, background-task awareness, `cmd_launch` default `resolved_cwd`, repeatable `--manifest` status, non-editable wheel module aliasing, and unified `1–10`-file sniper pulse.
- **Zero-Friction Downstream UX, CUL Visual QA & Jev Facades (`#1666`, `570b2bf`):** `v3-doctor` 0-WARN day-1 onboarding, human Dad-Mode `v3-status`, real `cul visual-qa` Playwright pipeline + `95x+` `VisualPrGate` speedup, public `fractalpus.jev_adapter` / `fractalpus.jev_receipts` facades, auto-resize/chunked Jev vision, and conformal `jev calibrate`.
- **Flagship `README.md` & Lean `llms.txt` Overhaul (`#1681`, `572799f`):** Dark/Light hero, `0/28` table overflows, 10 collapsed reference vaults, and `-58.5%` byte `llms.txt`.
- **Verified Receipts (`572799f` / `570b2bf`):** Fast Delta Gate `14/14 PASS` in `65.71s` (`104/104 WIRED_LIVE`, `0` anti-theater, `1,040` hygiene files `0` findings, `immutable_rails` `32/32`, `clean_room` `34.92s`, `capabilities --verify-live` `1441.28ms` `17 LIVE + 6 UNIT`, `status` `184.26ms`, live Jev `182.85ms` text / `130.47ms` vision, `cul_cli.exe` `16.67ms`) and live `SingularityArena` `v3.1.0 -> 570b2bf` `PASS` (`13/13 = 100%`, `29.77s -> 28.35s`, `d1_status_median_ms` `381.09 -> 289.31ms`).

### What Shipped in `v3.1.0` ("Adaptive Topology, Worktree Hygiene, Fast CI/Release, Live RSI & Fast Status")

5 merged Wave 4 PRs (`cf9d928..917d9c4`, `45 files changed, +6,637 / -243`):

- **Adaptive Topology (`#1596`, `8cec55e`):** Direct `L1 chief_of_staff` merge/tag/release/upgrade/hook-sync operations and widened `<=10`-file 1-hop snipers (`topology.sniper_max_files`).
- **Worktree Hygiene & CLI Ergonomics (`#1592`, `936572e`):** Pure-Python linked-worktree `.ops/` config inheritance (`resolve_primary_repo_root`), `ci_router` test isolation, harmonized `fractalpus bus` CLI flags (`--registry-out`, `--repo-root`), and `fractalpus board pr-closes`.
- **Fast CI & `<3m` Release Pipeline (`#1594`, `627caa5`):** `120x` `memory_rollup` speedup, `.ops/fractalpus.json` test override isolation guard, and `release.yml` CI Fast-gate SHA reuse skipping redundant pytest on already-green commits.
- **Live RSI, SmartScripts & `AGENTS.md` Lockstep (`#1599`, `a2bf0e8`):** Live RSI/SmartScripts/GEPA dogfood fixes (`reflective_mutator`, `retire`, `telemetry_miner`, `smartscripts` miner/recorder/compiler) and byte-exact `templates/AGENTS.project.md.tmpl` / `scripts/migrations.py` lockstep suite.
- **`fractalpus status` Fast-Path Perf Fix (`#1636`, `917d9c4`):** Rejected dunder lookups (`__path__`) in `fractalpus/cli.py:__getattr__` and raised `fractalpus/status_reader.py` `THREADPOOL_MIN_FILES` from `4` to `64`, cutting `python -B -m fractalpus status` from `641.73 ms` down to `192.23 ms` (`~3.3x` faster).
- **Fast Delta Gate Receipt (`14/14 PASS` in `64.57s` on `917d9c4`):** `borax_stub_audit` `99/99 WIRED_LIVE`, `anti_theater_guard` `0` findings, `check_public_hygiene` `1,014` files / `0` findings / `doc_sync_ok=true`, `immutable_rails` `32/32` PASS, `clean_room_acceptance --strict-release-gate --live` `36.49s` PASS, `capabilities --verify-live` `949.53 ms` warm (`16 LIVE_VERIFIED`, `0 FAILED`), `status` `192.23 ms`, live Jev `152.44 ms` text / `156.28 ms` vision, and live `cul_cli.exe` `16.68 ms`.

### What Shipped in `v3.0.0` ("The Collective Intelligence Singularity & Living RSI Organism")

- **Hooks & Envelope Parity:** Synchronized lifecycle hook envelopes, safety rails, and topology hardening across harnesses.
- **Living RSI Organism:** Bi-temporal Causal Graveyard v2, SmartScripts JIT v3.0, and AST-backed `immutable_rails`.
- **Collective IQ Singularity:** `RoleBoundaryFirewall`, adaptive gears, and unified S\* speculative races.
- **MAX CUL & Full Jeverage:** Expanded CUL runtime/visual QA/Web RAG with hash-chained Jev System-1 receipts.
- **Clean-Room UX & Unified CLI Hub:** Simplified v3 diagnostics (`v3-status`, `v3-doctor`, `live-probes`) and unified nested CLI surfaces across all 59 top-level commands.
- **SemVer-Major Borax Purge:** Removed the legacy Web Cockpit UI and legacy shims.

### What Shipped in `v1.11.0` ("The Adaptive Organism")

- **Experiment Scientist (`fractalpus experiment-scientist`):** Pre-registered, paired randomized blind evaluation (`PreRegisteredHypothesis`, `ExperimentScientist`, `ExperimentReceipt`) using anytime-valid `SymmetricEProcess` betting martingales ([`EXPERIMENT-SCIENTIST.md`](EXPERIMENT-SCIENTIST.md)).
- **Adaptive Topology Gearing Router (`fractalpus.topology_router`):** Deterministic pre-dispatch router (`route_topology`, `TopologyDecision`, `LinUCBBandit`, `update_bandit`) combining AdaptOrch $O(|V|+|E|)$ DAG shape classification, AgentConductor density-aware cost penalty, Symphony-Coord online LinUCB contextual bandit, and optional Jev System-1 live feature extraction ([`ADAPTIVE-TOPOLOGY-ROUTER.md`](ADAPTIVE-TOPOLOGY-ROUTER.md)).
- **CEGIS/SyGuS Invention Synthesizer (`fractalpus.invention_synthesizer`):** Bounded pure-expression AST (`MAX_AST_DEPTH=10`, `MAX_EVAL_STEPS=512`, zero `eval`/`exec`), `CEGISSynthesizer`, compositional `H-4` recombination, and hash-pinned, repo-isolated `CapsuleArchive` ([`INVENTION-SYNTHESIZER.md`](INVENTION-SYNTHESIZER.md)).
- **Borax Zero-Shelfware Convergence (`W20-C`):** `DEAD_SHELFWARE` converged `10 -> 0` in `scripts/borax_stub_audit.py` via proxy-shim/bridge BFS traversal and mounting `fractalpus quorum` and `fractalpus shadow-rsi` ([`BORAX-ZERO-SHELFWARE.md`](BORAX-ZERO-SHELFWARE.md)).

### What Shipped in `v1.10.0` ("The Zero-Stub Singularity")

- **Live Control Plane (`W18-A`, `W18-B`, `W18-C`):** `<5ms` (`4.685ms`) `symbol_guard_hook.py` + all 3 hooks LIVE in `hooks.json` (`W18-A #516`); SQLite-WAL `BudgetLedger` + 3-Class `CircuitRegistry` + `O(1)` `MemoryRollup` + `PivotController` wired in `org_bus.py`/`org_bus_supervisor.py` (`W18-B #503`); active-fleet boot (`1,403` lanes) + Rust DXGI `cul_cli.exe` + `3/3` signed tablets (`W18-C #515`).
- **Real Live `jev-1.16.0` Coarse-to-Fine Visual Pyramid (`W18-J` + `W18-L` + `W18-O`):** `IoU=0.924`, `83%` tile pruning, `100%` absent abstention, `542×` Tier-3->Tier-0 speedup (`414.88 ms ($0.01) -> 0.7645 ms ($0.00)`) mounted live in `VisualQaEngine` Tier-3, Rust `VisionClient`, and `fractalpus cul find`.
- **Real Self-Healing SmartScripts (`W18-M` + `W18-O`):** `fractalpus script record|compile|run|heal|rollback`, `v1 -> heal -> v2` `$0`-token execution.
- **Mechanical Anti-Stub & Anti-Theater Enforcer (`W18-N` + `W18-O`):** `scripts/borax_stub_audit.py --fail-on-p0` EXIT `0` LIVE in `org_vitals --assert-live` + CI, plus honest `self_host_dogfood.py`.
- **Consumer Auto-Upgrade (`W18-K`) & Helium/`eco` Slugs:** Automatic wheel->plugin `SessionStart` self-upgrade (`1.9.0 -> 1.10.0`) + Helium/`eco` verified model slugs (`gemini-helium-high|medium|low`) in `fractalpus.config.json`.

### What Shipped in `v1.9.0` ("The Agent-Native Control Plane")

- **PR `#458` (`#413`, `M-3`):** Durable SQLite-WAL `Reserve -> Commit / Rollback` `BudgetLedger` & lock-safe 3-class circuit breakers (`TRANSIENT` / `RATE_LIMIT` / `PERMANENT`).
- **PR `#459` (`#414`, `C-2`):** Bare-metal incremental AST call graph (`repo_graph.py`), BM25F + `sqrt(gap_top2)` clarity search index, `<15ms` pre-edit `symbol_guard.py` (`6.593ms` warm median), and grounded `fact_card.py`.
- **PR `#452` (`#415`, `F-3`):** Immutable `OrgPhysicsContract` vs mutable `OrgRuntimeBounds`, overwrite-proof `PivotController` FSM, diverse `QuorumBallot`, non-bypassable `PolicyGate`, and `CalibrationStore`.
- **PR `#456` (`#416`, `B-3`):** Authorized, zero-stealth CUL SQLite-WAL FTS5/BM25F `ElementStore`, framed stdio `NativeBridge`, tier-isolated `PoolScheduler`, and `CulModalityRouter` (`0 SQLITE_BUSY`, p99 `0.919ms`).
- **PR `#454` (`#417`, `G-3`):** Pure `RoleOverlay`, `O(1)`-delta bounded `MemoryRollup`, leave-one-out `BaselineScorer`, and evidence-safe `BlindExcerpt`.
- **PR `#461` (`#418`, `A-2`):** Adaptive RSI anomaly detector and telemetry aggregation (`1.016ms` p95 at 100k events).
- **PR `#450` (`#419`, `J-3`):** Active Executable Tablets (`C5` + BOED EIG) harness + honest `NEGATIVE` live trial (`1/24=4.17%`, Double Premature Closure + `6/12` budget cannibalization discovery).
- **PR `#455` (`#420`, `D-2`):** Consumer UX, `fractalpus board audit` (`0 P0`, `0 mega_epic_orphan`), Cognitive Profiler/JIT polish, and dynamic `__version__`.
- **PR `#457` (`#440`, `A-3`):** Live self-hosting dogfood loop wiring all 6 `v1.8.0` engines + `1.093ms` fail-open telemetry/graveyard hook (`6/6` stages `ok`, `live_verified: true`).
- **PR `#460` (`#447`, `C-3`):** 4-generation `FractalWire` (`!FWP1`/`!FWP1T`/`!FWP3`, `SidecarDecoderSentinel` + `SpookyAlert`, `ConceptRegistry`, `EventSubscriptionBus`), `wire_lexicon_guard.py`, and honest 5-arm deterministic benchmark (`C3` Gen 3/4 `+90.4%` primed vs `B1` Compact JSON `+31.3%` vs Gen-2 `C1`/`C2` losing under codebook/retry tax, `live_llm_mode=false`).
- **PR `#453` (`#451`):** `org_vitals.py` retired-card filtering & newest-first `PortableAstraReceipt` discovery (clearing `SUBSYSTEM_DORMANT` and `HOLLOW_TELEPHONE_CHAIN`).

### Previously in `v1.8.0`

- **Autonomous Shadow-Evolution RSI Engine (`fractalpus evolve`, `#408`, `F-2`):** Shadow evolution and auto-pruning gate.
- **Multi-Agent Isolated Computer-Use Pool (`cul_pool`, `#410`, `B-2`):** Isolated multi-agent computer-use sessions.
- **Unified Cost-Aware Modality Router & WAL Skill Compiler (`#412`, `G-2`):** Cost-aware modality routing and WAL-backed skill compilation.
- **Stigmergic Blackboard, Bi-Temporal Graveyard & PlanSearch+S* Crossover (`#407`, `G-1`):** Plus civic peer reputation ledger.
- **BOED Active-Inference Loop (`#390`, `I-1`), 5-Topology Organizational Arena (`#391`, `L-1`), Domain-Agnostic Mechanism Index (`#382`, `H-1`), Cognitive Profiler & Trace-JIT (`M-1`, `#377`), `AlchemyGrid-N` Benchmark (`J-1`, `#378`), and 2nd-Order Recursion Matrix (`K-1`, `#379`).**
- **Zero-Trust Federated Open-Source Swarm Protocol (`E-2`, `#411`):** Federated tablets for zero-trust cross-swarm collaboration.

### Previously in `v1.7.0`

- **Zero-config polyglot monorepo auto-discovery:** Nested `Python / TS / Rust / Go` package detection via `fractalpus init --auto` (`scripts/repo_profiler.py`) and polyglot check/high-risk glob routing in `scripts/ci_router.py`.
- **First-class `fractalpus cul`:** Computer Use Layer CLI wrapper, safety hook, optional Rust `cul_cli` binary, owned-window perception, and fail-closed kill-switch (`skills/cul/SKILL.md`, `docs/cul/README.md`).
- **Non-advisory `gate_p0` merge-train crosscheck + Live Jev perception:** `fractalpus train` evaluates `gate_p0` (blocks P0 conflicts/interactions) alongside live Jev event-driven perception (`scripts/merge_train.py`, `scripts/jev_watch.py`).
- **`fractalpus vitals` (`--assert-live`) & mechanical Mega-Epic continuity hooks:** Anti-dormancy vitals checker (`scripts/org_vitals.py`) and automated cold-start/compaction Mega-Epic continuity (`hooks/session_start.py`, `hooks/pcp_recovery_hook.py`).

---

## 4. Native CLI Reference (All 82 Top-Level Commands — v3.8.0)

Fractalpus `v3.8.0` exposes **82 top-level `fractalpus` commands**. Always invoke native `fractalpus` commands rather than internal module paths.

Key nested v3 surfaces:
- **Dad-mode diagnostics:** `fractalpus v3-status`, `fractalpus v3-doctor`, `fractalpus live-probes`, `fractalpus capabilities --verify-live`
- **Jeverage & train:** `fractalpus jev receipts`, `fractalpus jev calibrate`, `fractalpus train autopilot`, `fractalpus train release`
- **CUL:** `fractalpus cul web-rag`, `scout`, `multitab`, `probe`, `defect`, `visual-gate`, `cdp`, `modality`, `validate-trace`
- **Autonomous RSI:** `fractalpus graveyard`, `fractalpus scar [triage|draft-repro]`, `fractalpus smartscripts`, `fractalpus pheromones`, `fractalpus rsi`
- **Collective IQ & Eval/CI:** `fractalpus specialization [select|propose|eval|scorecard]`, `fractalpus route [recommend|ledger|budget]`, `fractalpus race`, `fractalpus capsule`, `fractalpus eval`, `fractalpus ci [affected|local|graph]`

| Command | Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus benchmark` | `[--json] [options]` | Run closed-loop organizational benchmark and fault-injection suite |
| `fractalpus blackboard` | `[--state-dir <dir>] [--json]` | Inspect `StigmergicBlackboard` and `CausalGraveyard` state |
| `fractalpus board` | `bootstrap`, `create`, `link`, `transition`, `comment`, `close`, `board`, `audit`, `apply-plan` | Jira-grade GitHub Epics, native Sub-Issues, status transitions, self-healing drift audit, and wave plan application |
| `fractalpus bus` | `launch`, `launch-one`, `launch-sniper`, `status`, `watch`, `retire`, `rebind`, `validate`, `board-post`, `board-read`, `board-clear`, `audit-worktrees`, `close-wave`, `rotate-shift` | Multi-level conversation bus (forwards verbatim to `org_bus`), ASCII 4-tier tree (`status --tree`), zero-token `watch`, blackboard, worktree audit, and shift lifecycle |
| `fractalpus capabilities` | `[--repo <dir>]`, `[--json]`, `[--out <path>]` | Machine-readable CLI & runtime capability manifest (`--out` writes UTF-8 without BOM) |
| `fractalpus ci-local` | `[--repo <dir>] [--json] [options]` | Run local CI verification gates (lint, unit tests, hygiene) |
| `fractalpus contribute` | `[subcmd] [options]` | Contributor economy ledger, bounty/attestation, and reward accounting |
| `fractalpus crosscheck` | `--base <sha> --a <sha> --b <sha> [options]` | 4-variant behavioral crosscheck CLI backed by `behavioral_crosscheck` ([`docs/wave11_cli.md`](wave11_cli.md)) |
| `fractalpus cul` | `status`, `topology`, `operator --owned-window-demo`, `capture --hwnd owned-demo`, `probe --text <query>`, `find --image <path> --query <text>`, `replay`, `auth`, `kill-switch {engage\|status\|clear}` | Fail-closed Computer Use Layer wrapper (with safety hook & optional Rust `cul_cli` binary) for owned-window perception, transactional input, atomic kill-switch, and `.ops/cul_outcomes.jsonl` telemetry ([`skills/cul/SKILL.md`](../skills/cul/SKILL.md)) |
| `fractalpus hands` | `status`, `desktop`, `act`, `windows`, `capture`, `browse`, `attach`, `policy` | Ghost Hands universal OS Desktop Apps/GUIs across Isolated HDESKs, Virtual Desktops 2..N, and Co-Pilot (FIRST/EQUAL) + Parallel Real Browsers; Tier-A auto / Tier-B human-gated |
| `fractalpus doctor` | `[--repo <dir>] [--fix] [--json]` | Verify config, schema, hooks, `git`/`gh` CLIs, core runtime scripts, `.ops/` health, offline-safe `repo_toolchains` (detected binaries on `PATH` as `PASS`/`WARN`), and advisory `accelerators` (`jev` and `astra` as `ready` vs `degraded_offline_safe` — never `FAIL`); `--fix` auto-fixes lockfile version drift and orphaned staging dirs |
| `fractalpus dogfood` | `run [--ops-dir <dir>] [--repo-root <dir>] [--unit-only] [--json] [--json-out <path>]` | Run the self-host 6-engine dogfood cycle |
| `fractalpus fleet` | `add`, `list`, `remove` | Manage the multi-repo fleet registry for batch upgrades |
| `fractalpus gear` | `show\|set <eco\|cruise\|high\|overdrive> [--scope <org\|epic:N\|slot:name\|path:glob>] [--min-gear ...] [--max-gear ...] [--override]` | Inspect or set automatic transmission gears and envelopes ([`docs/GEAR_SHIFTING.md`](GEAR_SHIFTING.md)) |
| `fractalpus init` | `[repo_dir] [--auto] [--interactive] [--preset <name>] ...` | Bootstrap a repository (defaults to `.`) with `AGENTS.md`, `.ops/` (including Day-1 `.ops/fractalpus.lock.json`), and optional `.codex/` bridge |
| `fractalpus install` | `[--mode symlink\|copy] [--target <dir>] [--force]` | Install the bundled plugin tree into your harness plugins directory |
| `fractalpus jit` | `[--trials <n>] [--json]` | Run Trace JIT stack-descent ablation and guard checks |
| `fractalpus metrics` | `[--ops-dir <dir>] [--json \| --markdown] [--out <path>]` | Aggregate empirical cross-wave RSI & depth telemetry (Swarm RSI reporting) |
| `fractalpus models` | `set`, `show` | View merged effective model config/overrides or atomically update tier slugs and bans |
| `fractalpus onboard` | `[--repo <dir>] [options]` | Guided `<30s` cold onboarding and repository readiness workflow |
| `fractalpus oss-shield` | `[--repo <dir>] [--json] [options]` | Run OSS hygiene and zero-leakage shield checks |
| `fractalpus peer-review` | `enable\|disable\|status\|run [--harness claude-code\|codex] [--pr <num>] [--json]` | Run unified cross-harness PR peer reviews (`scripts/peer_reviewer.py`) |
| `fractalpus preset` | `[--list] <balanced\|frontier-heavy\|budget-fast> [--repo <dir>]` | List or apply curated model and shift-budget presets |
| `fractalpus profile` | `[--ledger <path>] [--json]` | Inspect cognitive trace profiler ledger and spend summaries |
| `fractalpus script` | `record`, `compile`, `run`, `list`, `inspect`, `heal`, `rollback`, `stats` | Record, compile, run, list, inspect, heal, rollback, and stat SmartScripts |
| `fractalpus status` | `[--repo <dir>]` | Inspect plugin version, install mode/target, repo schema, overrides, and legacy conflicts |
| `fractalpus team` | `join`, `lease`, `renew`, `release`, `status`, `branch` | Multi-human co-swarm coordination with GitHub-native TTL leases, fencing tokens, and `swarm/<handle>/<slug>` branches ([`docs/W23E_MULTI_HUMAN_COSWARM.md`](W23E_MULTI_HUMAN_COSWARM.md)) |
| `fractalpus tablets` | `[--registry-dir <dir>] [--json]` | Inspect `FederatedRegistry` tablets and bundle hygiene |
| `fractalpus top` | `[--ops-dir <dir>] [--json]` | Live supervisor & stall-recovery dashboard backed by `org_bus_supervisor.py` |
| `fractalpus train` | `run --branches feature-a feature-b --crosscheck [--crosscheck-policy {advisory,gate,gate_p0}] [--crosscheck-cmd <cmd>]` | Merge-train execution with streamed `ci_router` checks, `gate_p0` default behavioral crosscheck for 2+ branches (`advisory` otherwise), and Live Jev perception ([`docs/wave11_cli.md`](wave11_cli.md)) |
| `fractalpus upgrade` | `[--from-github] [--ref <ref>] [--repo <dir> \| --all-repos] [--dry-run] [--json]` | Pull updates from GitHub (pinning `.ops/fractalpus.lock.json`), run idempotent migrations, and verify with `doctor` |
| `fractalpus vitals` | `[--assert-live] [--strict-advisory] [--json] [--repo-root <path>] [--config <path>]` | Organizational vitals, anti-dormancy, and `borax_stub_audit` checker with `--assert-live` enforcement (`CRITICAL` alarm on `p0_count > 0`), backed by `scripts/org_vitals.py` ([`docs/META_RSI_VITALS.md`](META_RSI_VITALS.md), [`docs/borax_anti_stub_enforcer.md`](borax_anti_stub_enforcer.md)) |
| `fractalpus watch` | `<subcmd> [options]` | Standing evidence watch and idempotent wake CLI backed by `jev_watch` ([`docs/wave11_cli.md`](wave11_cli.md)) |
| `fractalpus worktree` (alias: `fractalpus worktrees`) | `gc \| [subcmd] [options]` | Manage and garbage-collect (`gc`) isolated agent git worktrees |
| `fractalpus wire` | `protocol`, `bridge` | Run wire protocol (`wire_protocol`) or shadow fleet bridge (`wire_fleet_bridge`) commands |
| `fractalpus quorum` | `[--json]` | Run quorum consensus and voting checks |
| `fractalpus shadow-rsi` | `[--json]` | Run shadow RSI cycle and telemetry checks |
| `fractalpus ship` | `[options]` | End-to-end feature-branch ship workflow (tests, hygiene, PR, and merge-train readiness) |
| `fractalpus experiment-scientist` | `--baseline <path> --candidate <path> --output <path>` | Run pre-registered, paired randomized blind evaluation with anytime-valid `SymmetricEProcess` |
| `fractalpus topology` | `[--task-json <json>] [--use-jev] [--state-path <path>] [--self-test]` | Route tasks via Adaptive Topology Gearing Router (`AdaptOrch` + `AgentConductor` + `LinUCBBandit`) |
| `fractalpus autocurriculum` | `[args...]` | Adaptive task curriculum runner (`fractalpus.learning`) |
| `fractalpus capsule` | `[args...]` | Proof-carrying knowledge capsules |
| `fractalpus causal-replay` | `[args...]` | Forwards commands to `fractalpus.causal_replay` |
| `fractalpus ci` | `[affected\|local\|graph]` | Unified CI routing, affected-test selection, and graph inspection |
| `fractalpus eval` | `[args...]` | Continuous frontier eval arena |
| `fractalpus graveyard` | `[args...]` | Bi-temporal causal graveyard & scar recall |
| `fractalpus jev` | `[receipts\|calibrate]` | Jev System-1 receipts and calibration |
| `fractalpus live-probes` | `[--json]` | Run live diagnostic probes |
| `fractalpus pheromones` | `[args...]` | Stigmergic pheromone ledger and decay |
| `fractalpus proof-verify` | `[args...]` | Forwards commands to `fractalpus.proof_verifier` |
| `fractalpus race` | `[args...]` | Multi-candidate race & routing calibration |
| `fractalpus route` | `[recommend\|ledger\|budget]` | Cross-harness routing economy |
| `fractalpus rsi` | `[args...]` | Autonomous RSI cycle and diagnostics |
| `fractalpus scar` | `[triage\|draft-repro]` | Scar triage and repro drafting |
| `fractalpus smartscripts` | `[args...]` | SmartScript catalog and lifecycle |
| `fractalpus specialization` | `[select\|propose\|eval\|scorecard]` | Agent specialization selection & scorecards |
| `fractalpus stigmergy` | `[args...]` | Stigmergic coordination compiler |
| `fractalpus architect` | `[args...]` | Generate architecture & Amdahl contention analysis for repositories and waves |
| `fractalpus exorcise` | `[args...]` | AI-native 5-phase brownfield repository exorcism council |
| `fractalpus v3-doctor` | `[--json]` | `v3.8.0` health and readiness diagnostics |
| `fractalpus v3-status` | `[--json]` | `v3.8.0` concise status summary |
| `fractalpus auction` | `[args...]` | Conflict-Cone Auction Scheduler for disjoint wave/PR allocation |
| `fractalpus autophagy-bot` | `[args...]` | Sleep Autophagy PR Bot for automated cruft and monolith pruning |
| `fractalpus autopilot` | `[args...]` | Autonomous wave and workflow autopilot runner |
| `fractalpus bon-mav` | `[args...]` | Best-of-N Multi-Agent Verification (BoN-MAV) tournament runner |
| `fractalpus cartridge` | `[args...]` | Portable Domain Cartridges and squad speciation manager |
| `fractalpus ci-triage` | `[args...]` | Auto-CI-Triage v2 failure classifier and cure synthesizer |
| `fractalpus evo-daemon` | `[args...]` | Live GEPA+DGM and 4D MAP-Elites self-evolving archive daemon |
| `fractalpus gh-browser-farm` | `[args...]` | Ghost Hands v2 32+ tab real Chrome/Edge browser farm |
| `fractalpus gh-cerebellum` | `[args...]` | Ghost Hands v2 live procedural cerebellum compiler & replay |
| `fractalpus gh-gauntlet` | `[args...]` | Ghost Hands v2 zero-AXTree dogfood gauntlet |
| `fractalpus gh-screenspot` | `[args...]` | ScreenSpot-Pro / OSWorld visual grounding benchmark harness |
| `fractalpus gh-som-zoom` | `[args...]` | Set-of-Mark (SoM) + crop-zoom visual grounding CLI |
| `fractalpus leaderboard` | `[args...]` | Cryptographically signed release-over-release Pareto leaderboard |
| `fractalpus mcp` | `[args...]` | Zero-dependency Living-Organism MCP server and bridge |
| `fractalpus memory` | `[args...]` | HippoRAG-2 bi-temporal provenance hypergraph and PPR recall |
| `fractalpus merkle` | `[args...]` | SLSA-for-Agents Merkle provenance ledger and receipt verifier |
| `fractalpus neuro-pbt` | `[args...]` | Neuro-PBT population-based training and evolution runner |
| `fractalpus stigmergic-board` | `[args...]` | Stigmergic Blackboard coordination and pheromone board |
| `fractalpus supervisor-daemon` | `[args...]` | `120s/240s` Heartbeat Supervisor daemon for non-freezing swarms |
| `fractalpus voi-plan` | `[args...]` | Value-of-Information (VoI) Scout Allocator and wave planner |

> **Merge-train crosscheck:** `fractalpus train run --branches feature-a feature-b --crosscheck [--crosscheck-policy {advisory,gate,gate_p0}] [--crosscheck-cmd <cmd>]` runs the 4-variant behavioral crosscheck during train execution (`--branches` is required; defaults to enabled with `gate_p0` for 2+ branches, `advisory` otherwise) and attaches `crosscheck_result` to the receipt (see [`docs/wave11_cli.md`](wave11_cli.md)).

### Fleet Lifecycle & Upgrade (`v3.8.0`)

See [`UPGRADING.md`](UPGRADING.md) or invoke `/upgrade` ([`skills/upgrade/SKILL.md`](../skills/upgrade/SKILL.md)) for full upgrade & `SessionStart` auto-sync details.

```bash
# Inspect plugin version, install mode/target, repo schema, and legacy conflicts
fractalpus status --repo /path/to/your-repo

# Register/inspect repositories for fleet-wide operations
fractalpus fleet add /path/to/your-repo
fractalpus fleet list
fractalpus fleet remove /path/to/your-repo

# Option A: Zero-clone downstream pull from GitHub (updates .ops/fractalpus.lock.json + doctor)
fractalpus upgrade --from-github --ref main --auto-upgrade --dry-run --json
fractalpus upgrade --from-github --ref main --repo /path/to/your-repo

# Option B: Editable clone pull or fleet-wide upgrade
git pull --ff-only
pip install -e .
fractalpus upgrade --repo /path/to/your-repo
fractalpus upgrade --all-repos --dry-run --json
fractalpus upgrade --all-repos

# Verify health and baseline RSI telemetry
fractalpus doctor --repo /path/to/your-repo
fractalpus metrics --ops-dir /path/to/ops --markdown
fractalpus metrics --ops-dir /path/to/ops --json --out rsi_report.json
```

### Multi-Level Bus (`fractalpus bus`)

Forwards subcommands and flags verbatim to `org_bus` (including `--help`).

```bash
# Inspect the live 4-tier ASCII tree and watchdog zones
fractalpus bus status --tree

# Launch an independent top-level conversation (L1, L2, or Mode A L3)
fractalpus bus launch-one --level L1 --role chief_of_staff --slot l1_cos --title "L1 Chief of Staff" --brief-file <brief.md> --output-dir <run_dir>
fractalpus bus launch-one --level L3 --parent-cid <L2_CID> --role builder --auto-role-layer --slot l3_impl --title "L3 Builder" --brief-file <brief.md> --output-dir <run_dir>

# Wait reactively with zero LLM polling overhead
fractalpus bus watch

# Validate handoff or DONE receipts, rebind children, audit worktrees, and retire cleanly
fractalpus bus validate --kind handoff --file <shift_dir>/SHIFT_HANDOFF.json
fractalpus bus validate --kind done --file <shift_dir>/DONE.json
fractalpus bus rebind --from-parent <OLD_CID> --to-parent <NEW_CID> --out-manifest <manifest.json>
fractalpus bus audit-worktrees
fractalpus bus retire --conversation-id <SHIFT_N_CID> --archive
```

### GitHub Issues Board (`fractalpus board`)

```bash
# Stamp Jira-style status, priority, type, and level labels once per repo
fractalpus board bootstrap --repo owner/name

# Render high-SNR Epics, queues, and active tickets
fractalpus board board --repo owner/name

# Audit board drift, stale statuses, and orphaned issues
fractalpus board audit --repo owner/name

# Create a Sub-Issue linked natively under Epic <N> (or apply a full wave plan)
fractalpus board create --repo owner/name --title "Implement X" --epic <N>
fractalpus board apply-plan --repo owner/name --plan wave_plan.json

# Transition atomically on claim & PR open
fractalpus board transition --repo owner/name --issue <M> --status in-progress
fractalpus board transition --repo owner/name --issue <M> --status in-review --comment "PR #<PR> (<head-SHA>)"

# Close with exact merged SHA receipt
fractalpus board close --repo owner/name --issue <M> --comment "Merged in #<PR> (<main-SHA>)"
```

---

## 5. Strict 4-Tier Topology, 5×9 PCP Matrix & 18 Bundled Skills

Fractalpus `v3.8.0` enforces the **strict 4-tier architecture** (`l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`):

```text
L0 (org_bus:L1) -> L1 (org_bus:L2) -> L2 (org_bus:L3) -> Top-Level Mode A L3 -> Native /swarm Atomic Subagents
```

- **`L0`, `L1`, and `L2`** do NOT spawn native `/swarm` workers for product code edits; under strict mode, **L2 only** delegates downward to Top-Level Mode A **L3** (`level:L3`) through `fractalpus bus launch-one`.
- **Only `L3`** spawns native `/swarm` atomic subagents (`l3-impl`, `l3-test`, `l3-docs`, and read-only `l3-verifier`/`l3-skeptic`) and records `l3_subagents_count >= 1` in `DONE.json`. **`L4+` is hard-blocked.**

### DRY 5×9 (45-Pair) Native PCP Engine

`scripts/pcp_engine.py` compiles **5 PCP levels** (`pcp/levels/*.md`) × **9 PCP roles** (`pcp/roles/*.md`) *(expanded from the historical 5×8 / 40-pair `v1.4.0` baseline)*:

- **5 PCP Levels:** `l0`, `l1`, `l2`, `l3`, `worker`
- **9 PCP Roles:** `architect`, `builder`, `chief_of_staff`, `coordinator`, `integrator`, `mutation_verifier`, `researcher`, `skeptic`, `verifier`

### 18 Bundled Skills (`skills/*/SKILL.md`)

- **Core Orchestration & Tiers:** `init-org`, `upgrade`, `l0`, `l1`, `l2`, `l3`, `chief-of-staff`, `ops-delegate`
- **Planning, Board & Recovery:** `research-plan`, `gh-board`, `pcp`, `shift-handoff`, `rsi-loop`
- **Computer Use & Adversarial QA:** `cul`, `astra-sniper`, `borax-party`, `exorcise`, `peer-reviewer`

### RSI Ethos

> **Friction is a gift.** **Hone autonomic reflex.** **Improve through the work.** **Channel the water.**

---

## 6. Configuration Merge Order (6-Layer Precedence)

`scripts/config_loader.py` deep-merges configuration from lowest to highest priority:

1. **Plugin defaults:** `<PLUGIN_ROOT>/fractalpus.config.json` *(or wheel fallback `<sys.prefix>/share/fractalpus/fractalpus.config.json`)*
2. **User overrides:** `~/.config/fractalpus/config.json` *(or `$FRACTALPUS_USER_CONFIG`)*
3. **Committed repo overrides:** `<repo>/.ops/ORG_CONFIG.json` *(legacy compat)* then `<repo>/.ops/fractalpus.json`
4. **Machine-local gitignored repo override:** `<repo>/.ops/fractalpus.local.json` *(for local drive-specific `paths.*` and `antigravity_project_id`)*
5. **Explicit config file:** `$FRACTALPUS_CONFIG` *(or `explicit_config_path` argument)*
6. **Environment overrides:** `FRACTALPUS_*` environment variables *(and `ANTIGRAVITY_PROJECT_ID`)*

Rule of thumb: **edit only the keys you want to override** in `.ops/fractalpus.json` (portable) or `.ops/fractalpus.local.json` (machine-local). Everything else inherits cleanly from plugin defaults.

---

## 7. Full Config Schema Reference (`schema_version: "1.0"`)

All fields are validated by [`../fractalpus.config.schema.json`](../fractalpus.config.schema.json).

### `models`

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `l0` | `string` | `"gemini-4-neon-high"` | Executive coordinator model (**Central Mantle**) |
| `l1` | `string` | `"gemini-helium-high"` | Domain lead / shift lead model (**Primary Arms**; or `gemini-4-neon-high`) |
| `l2` | `string` | `"gemini-helium-medium"` | Coordination & execution lead model (**Sub-Branches**; geared `high -> low`) |
| `l3` | `string` | `"gemini-helium-medium"` | Mode A scoped `L3` execution & verification lead model (geared `high -> low`) |
| `l3_subagent` | `string` | `"gemini-helium-low"` | Default atomic subagent model spawned by `L3` (`L4` leaf) |
| `worker` | `string` | `"gemini-helium-low"` | Default leaf `/swarm` worker model (`L4` leaf) |
| `subagent` | `string` | `"gemini-helium-low"` | Default leaf subagent model (`L4` leaf) |
| `peer_sniper` | `string` | `"gpt-6.3-astra"` | Cross-harness read-only red-team / audit peer model |
| `peer_sniper_effort` | `enum` | `"high"` | One of `low`, `medium`, `high`, `xhigh`, `max` |
| `allowed_l0_models` | `string[]` | `["gemini-4-carbon-high", "gemini-carbon-high", "gemini-4-neon-xhigh", "gemini-neon-xhigh", "gemini-4-neon-high", "gemini-helium-medium", "gemini-helium-low"]` | Explicit allowlist for `L0` |
| `allowed_child_models` | `string[]` | `["gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-neon-low", "gemini-helium-high", "gemini-helium-medium", "gemini-helium-low"]` | Explicit allowlist for `L1`/`L2`/`L3`/`l3_subagent`/`worker`/`subagent` |
| `allowed_peer_sniper_models` | `string[]` | `["gpt-6.3-astra"]` | Explicit allowlist for peer sniper |
| `aliases` | `object` | `{}` | Optional shorthand alias -> canonical model slug map |
| `role_overrides` | `object` | `{"chief_of_staff": "worker", "researcher": "worker", "skeptic": "worker", "verifier": "worker"}` | Level-agnostic role -> model slug or tier alias map (respecting `banned_models` and `routing.respect_role_overrides`) |

### `banned_models`

| Key | Type | Description |
| :--- | :--- | :--- |
| `universal_substrings` | `string[]` | Case-insensitive substrings blocked across **every** tier including `L0` |
| `child_only_substrings` | `string[]` | Case-insensitive substrings blocked strictly **below** `L0` (e.g., `"carbon"`, `"neon-xhigh"`) |

### `topology`

Controls the strict 4-tier fan-out contract enforced by `hooks/fractal_topology_guard.py`:

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `fanout_law` | `object` | `{"L0": "org_bus:L1", "L1": "org_bus:L2", "L2": "org_bus:L3", "L3": "swarm:subagent"}` | Strict 4-tier delegation law; `L4+` is hard-blocked |
| `enforce_topology_hook` | `boolean` | `true` | Master toggle for `hooks/fractal_topology_guard.py` |
| `forbid_direct_code_edits_at` | `string[]` | `["L0", "L1"]` | Levels prohibited from editing source code directly |
| `allowed_coordinator_edit_globs` | `string[]` | `[".ops/**", "**/SHIFT_HANDOFF.*", "**/deliverable.md", "**/DONE.json", "**/*_brief.md"]` | Orchestration metadata globs coordinators may write |
| `max_parallel_l1` | `integer \| null` | `null` | `#unlimited` default (`null` / `0` = unlimited, zero arbitrary slot caps; physics-bounded by disjoint `--owned-glob` slices and host/budget backpressure); set a positive integer to enforce a custom cap |
| `max_parallel_l2_per_l1` | `integer \| null` | `null` | `#unlimited` default (`null` / `0` = unlimited); set a positive integer to cap concurrent L2 sub-branches per L1 arm |
| `max_workers_per_l2` | `integer \| null` | `null` | `#unlimited` default (`null` / `0` = unlimited); set a positive integer to cap concurrent worker slices per L2 branch |
| `max_parallel_l3_per_l2` | `integer \| null` | `null` | `#unlimited` default (`null` / `0` = unlimited); set a positive integer to cap concurrent Mode A `L3` conversations per `L2` |
| `max_subagents_per_l3` | `integer \| null` | `null` | `#unlimited` default (`null` / `0` = unlimited); set a positive integer to cap concurrent Mode B atomic subagents per `L3` |
| `l2_direct_edit_soft_limit` | `integer` | `0` | Direct-edit threshold before `L2 -> L3` strict enforcement triggers |
| `l2_enforce_mode` | `string` | `"strict"` | `L2 -> L3` enforcement mode (`"strict"` default since `v1.4.0`; `"nudge"` supported as override) |
| `sniper_max_files` *(under `adaptive_topology`)* | `integer` | `10` | Maximum disjoint file count eligible for the 1-hop sniper fast path (`fractalpus bus launch-sniper`) |

### `shift_budgets`

| Key | Default | Description |
| :--- | :--- | :--- |
| `yellow_steps` / `red_steps` | `75` / `100` | Trajectory step rubric thresholds (Rev-32) |
| `yellow_turns` / `red_turns` | `15` / `20` | Real model turn count thresholds (L1/L2/L3 default) |
| `yellow_context_pct` / `red_context_pct` | `0.25` / `0.4` | Context utilization fraction thresholds |
| `context_window_tokens` | `1000000` | Denominator for context utilization calculation |
| `yellow_age_hours` / `red_age_hours` | `1.0` / `2.0` | Shift wall-clock age thresholds |
| `yellow_transcript_mb` / `red_transcript_mb` | `1.0` / `2.5` | Transcript size thresholds |
| `pcp_rotation_compactions` | `1` | Compaction count triggering `[SHIFT_ROTATION_TRIGGER]` |
| `red_compactions` | `2` | Hard red compaction ceiling |
| `max_pcp_chars` | `8192` | Budget for compiled `/pcp` overlay |
| `max_single_pin_chars` / `max_pins_block_chars` | `400` / `1600` | Caps for pinned breadcrumbs |
| `max_current_chars` | `4096` | Cap for `.ops/CURRENT.md` injected on `SessionStart` |
| `by_level` | `{"L0": {"yellow_turns": 50, "red_turns": 60}, "L1": {"yellow_turns": 15, "red_turns": 20}, "L2": {"yellow_turns": 15, "red_turns": 20}, "L3": {"yellow_turns": 15, "red_turns": 20}}` | Optional per-tier overrides keyed case-insensitively by `L0`, `L1`, `L2`, `L3`, or `worker` |

### `github`

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `repo` | `string` | `""` | Target GitHub repository (`owner/name`) |
| `enforce_issue_binding` | `boolean` | `true` | Require L1/L2/L3 shifts to bind to an Epic/Sub-Issue before launch |
| `require_sub_issues_per_wave` | `boolean` | `true` | Require native Sub-Issues under an Epic for each wave |
| `labels` | `object` | `status`, `level`, `priority`, `type` | Jira-style status (`status:ready`, `status:in-progress`, `status:in-review`, `status:blocked`), level (`level:l0`..`level:l3`), priority (`priority:p0`..`priority:p2`), and type (`type:epic`, `type:feature`, `type:bug`, `type:hygiene`) labels |
| `peer_swarms` | `array` | `[]` | Optional peer swarm queues (`owner_label`, `min_ready_feature_tickets`, `relay_issue`) |

### `planning`, `routing`, `chief_of_staff`

| Section | Key Fields & Defaults |
| :--- | :--- |
| `planning` | `enabled` (`true`), `auto_research_before_plan` (`true`), `require_issue_plan` (`false`), `default_max_l2_per_l1` (`null`, `#unlimited` default) |
| `routing` | `mode` (`"balanced"` \| `"budget-fast"` \| `"frontier-heavy"`), `allow_fallback` (`true`), `respect_role_overrides` (`true`) |
| `chief_of_staff` | `enabled` (`true`), `role` (`"chief_of_staff"`), `default_model_tier` (`"worker"`), `allow_at_levels` (`["L0", "L1", "L2", "L3"]`) |

### Control Plane & Runtime Config Sections (Live in `v3.8.0`)

All six configuration sections below are schema-validated in `fractalpus.config.json` / `fractalpus.config.schema.json` and backed by live bundled modules in `scripts/` (`org_bus_supervisor.py`, `graveyard_graph.py`, `merge_train.py`, `routing_bandit.py`, `rsi_propose.py`, `org_vitals.py`, `ci_router.py`) and native CLI commands (`fractalpus top`, `fractalpus train`, `fractalpus crosscheck`, `fractalpus cul`, `fractalpus gear`, `fractalpus vitals`, `fractalpus watch`).

#### `supervisor`

| Key | Type | Default |
| :--- | :--- | :--- |
| `enabled` | `boolean` | `true` |
| `stall_seconds` | `integer` | `420` |
| `loop_threshold` | `integer` | `3` |
| `max_restarts` | `integer` | `1` |
| `restart_policy` | `string` | `"one_for_one"` |
| `auto_escalate_model` | `boolean` | `true` |

#### `graveyard`

| Key | Type | Default |
| :--- | :--- | :--- |
| `enabled` | `boolean` | `true` |
| `path` | `string` | `".ops/graveyard.jsonl"` |
| `inject_max_scars` | `integer` | `3` |
| `inject_max_chars` | `integer` | `800` |
| `require_receipt_verified` | `boolean` | `true` |

#### `contract_lock`

| Key | Type | Default |
| :--- | :--- | :--- |
| `enabled` | `boolean` | `true` |
| `lockfile` | `string` | `".ops/contract.sha256"` |

#### `merge_train`

| Key | Type | Default |
| :--- | :--- | :--- |
| `enabled` | `boolean` | `true` |
| `ast_interface_check` | `boolean` | `true` |
| `default_test_cmd` | `string` | `"python -B -m pytest -q"` |
| `high_risk_globs` | `string[]` | `[]` *(stack-seeded by `init --auto`; globs consumed by `merge_train.assess_risk` for risk-gate scoring)* |

#### `adaptive_routing`

| Key | Type | Default |
| :--- | :--- | :--- |
| `mode` | `string` | `"active"` |
| `ledger_path` | `string` | `".ops/routing_ledger.jsonl"` |
| `high_risk_threshold` | `number` | `0.7` |
| `min_samples_for_rec` | `integer` | `5` |

#### `gear_state` (Auto-Transmission Gearing)

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `auto_transmission` | `boolean` | `true` | Automatically shifts between `eco`, `cruise`, `high`, and `overdrive` (with Hosted `jev-1.16.0` System-1 routing when enabled) |
| `default` | `string` | `"cruise"` | Starting gear for new waves |
| `min_gear` | `string` | `"eco"` | Minimum allowed gear |
| `max_gear` | `string` | `"overdrive"` | Maximum allowed gear |
| `scopes` | `object` | `{}` | Optional per-epic/slot/path overrides (`fanout_cap: null` across all 4 gears) |

#### `cul` (Ghost Hands — Zero-Rust Binary Install)

Ghost Hands (`cul_cli.exe` / native binary) downloads automatically as a prebuilt zero-Rust binary during `fractalpus upgrade --from-github`; no local Rust toolchain is required. Real desktop/browser captures stay strictly local/private outside git (`.ops/`, `.ops/captures/`).

| Key | Type | Default |
| :--- | :--- | :--- |
| `enabled` | `boolean` | `true` |
| `kill_switch_path` | `string` | `".ops/cul_kill_switch"` |
| `max_lease_ttl_sec` | `integer` | `120` |
| `allowed_tiers` | `string[]` | `["L0", "L1", "L2", "L3"]` |
| `hwnd_allowlist` | `string[]` | `[]` |
| `process_allowlist` | `string[]` | `[]` |
| `outcomes_log_path` | `string` | `".ops/cul_outcomes.jsonl"` |

#### `jev` (Hosted System-1 Reflex API)

`jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`, strictly optional with deterministic offline parity).

| Key | Type | Default |
| :--- | :--- | :--- |
| `enabled` | `boolean` | `true` |
| `model` | `string` | `"jev-1.16.0"` |
| `live_hooks.route_model` | `boolean` | `true` |
| `live_hooks.done_audit` | `boolean` | `true` |

### `paths`, `interactive_defaults`, `safety_rails`

| Section | Key Fields & Defaults |
| :--- | :--- |
| `paths` | `worktree_root` (`""`), `ops_runtime_dir` (`""`), `current_state_path` (`".ops/CURRENT.md"`), `shifts_dir` (`""`) |
| `interactive_defaults` | `level` (`"l0"`), `role` (`"coordinator"`) |
| `safety_rails` | `forbidden_path_patterns` (`[]`), `max_staged_blob_mb` (`50`), `block_force_push` (`true`), `block_no_verify` (`true`), `block_direct_main_push` (`true`), `block_rm_rf_worktree` (`true`), `block_kill_by_name` (`true`) |

Top-level metadata keys: `$schema`, `schema_version` (`"1.0"`), `org_name` (`"Fractalpus"`), `antigravity_project_id` (`""`).

---

## 8. How `hooks/fractal_topology_guard.py` Works

Registered in [`../hooks.json`](../hooks.json) under `PreInvocation` and `PreToolUse`:

1. **Tool Coverage:** Guards direct edit/write tools (`edit_file`, `write_file`, `replace_file_content`, `multi_replace_file_content`, `write_to_file`, plus cross-harness aliases `Edit`, `Write`, `MultiEdit`, `NotebookEdit`, `apply_patch`), `swarm`, `run_command`, and `invoke_subagent`.
2. **Coordinator Edit Protection:** When the active level is in `topology.forbid_direct_code_edits_at` (default `["L0", "L1"]`), editing any file **outside** `allowed_coordinator_edit_globs` is blocked with an explicit instruction to fan out via `fractalpus bus`.
3. **Strict 4-Tier Fan-Out Lock:** Enforces `L0 -> org_bus:L1`, `L1 -> org_bus:L2`, `L2 -> org_bus:L3` (`l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`), `L3 -> swarm:subagent`, and hard-blocks `L4+`.
4. **Non-`add` Swarm Actions Allowed:** Coordinators can always call `swarm` `status`, `kill`, `model`, `title`, etc.
5. **Per-Repo Opt-Out / Customization:** Override `topology.l2_enforce_mode`, `topology.forbid_direct_code_edits_at`, or set `"enforce_topology_hook": false` in `.ops/fractalpus.json` for single-agent micro-repos.

Companion hooks bundled in `hooks/`: `guard_universal_safety.py` (universal safety rails including CUL fail-closed checks), `session_start.py` (`.ops/CURRENT.md` + mechanical Mega-Epic cold-start continuity), `pcp_recovery_hook.py` (incremental compaction recovery & Mega-Epic continuity), `shift_staleness_guard.py`, `post_tool_use.py`, and `tool_output_spooled_filter.py`.

---

## 9. Presets & One-Command Model Switching

```bash
# List bundled presets
fractalpus preset --list

# Apply a preset to the plugin default config OR a specific repo
fractalpus preset balanced --repo /path/to/your-repo
fractalpus preset frontier-heavy --repo /path/to/your-repo
fractalpus preset budget-fast --repo /path/to/your-repo

# Update specific tiers and/or bans atomically
fractalpus models set \
  --l0 gemini-4-neon-high \
  --l1 gemini-helium-high \
  --l2 gemini-helium-medium \
  --l3 gemini-helium-medium \
  --l3-subagent gemini-helium-low \
  --worker gemini-helium-low \
  --ban legacy-model

# Show final merged effective configuration
fractalpus models show --repo /path/to/your-repo --json
```

| Preset | File | Best For | Step Budgets (Yellow / Red) |
| :--- | :--- | :--- | :--- |
| `balanced` *(default)* | `examples/preset-balanced.json` | Everyday multi-level engineering | `160` / `280` |
| `frontier-heavy` | `examples/preset-frontier-heavy.json` | Architecture, proofs, security audits | `120` / `220` |
| `budget-fast` | `examples/preset-budget-fast.json` | Refactors, migrations, high-throughput tasks | `200` / `340` |

---

## 10. Compaction Recovery, Shift Relay & RSI Telemetry

1. **During a shift:** `hooks/pcp_recovery_hook.py` watches `transcript.jsonl` incrementally (`O(1)` stat when idle — zero token overhead on normal turns) and maintains an anchored compaction trail / ring buffer.
2. **`CHECKPOINT #1`:** Automatically injects the compiled DRY PCP (`pcp/base.md` + `pcp/levels/<level>.md` + `pcp/roles/<role>.md` + `.ops/pcp/project.md` + live pins).
3. **`CHECKPOINT #2+` (`pcp_rotation_compactions`):** Injects PCP plus `[SHIFT_ROTATION_TRIGGER]`.
4. **5-Step Shift Handshake:**
   - Shift N writes `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json`, retires its intra-shift workers, and validates via:
     ```bash
     fractalpus bus validate --kind handoff --file <shift_dir>/SHIFT_HANDOFF.json
     ```
   - Parent audits completeness (verbatim intent, Honesty-Ladder receipts, active PIDs, dead ends, unsanitized tensions, Move 1–3).
   - Parent launches Shift N+1 **automatically** via `fractalpus bus launch-one` (`--level L0` on the **yellow threshold** of `shift_budgets` for L0 shifts; never ask the human to copy-paste a boot prompt to rotate shifts).
   - Shift N+1 performs Move 1 cold-start verification and replies `[HANDOFF_ACK]` (or `[HANDOFF_DISCREPANCY]`).
   - Parent archives Shift N cleanly:
     ```bash
     fractalpus bus retire --conversation-id <SHIFT_N_CID> --archive
     ```
5. **Swarm RSI Telemetry (`fractalpus metrics`):**
   - Aggregates cross-wave ops artifacts (`registries`, `DONE.json`, `SHIFT_HANDOFF.json`, deduplicated `pcp_card.json`) with depth metrics (`max_tree_depth`, `l3_utilization_pct`, `verifier_separation_rate`, `cost_per_verified_slice`, and PILOT/MAST routing).
   - Run `fractalpus metrics --ops-dir /path/to/ops --markdown` (or `--json --out rsi_report.json`) to emit reports (HTML report available via `scripts/rsi_metrics.py --format html`).
   - See `python -B scripts/check_public_hygiene.py` for automated leak, version/schema parity, and CLI/level/role/skill/version doc-sync checks.

---

## 11. Deep-Dive Docs (Flagship & Wave 16/17/20)

- **Flagship Overview & Research:** [`../README.md`](../README.md) · [`ARCHITECTURE.md`](ARCHITECTURE.md) · [`FRONTIER-RESEARCH.md`](FRONTIER-RESEARCH.md) · [`ORIGIN_AND_PHILOSOPHY.md`](ORIGIN_AND_PHILOSOPHY.md)
- **Wave 20 (`v1.11.0` The Adaptive Organism):** [`EXPERIMENT-SCIENTIST.md`](EXPERIMENT-SCIENTIST.md) · [`ADAPTIVE-TOPOLOGY-ROUTER.md`](ADAPTIVE-TOPOLOGY-ROUTER.md) · [`INVENTION-SYNTHESIZER.md`](INVENTION-SYNTHESIZER.md) · [`BORAX-ZERO-SHELFWARE.md`](BORAX-ZERO-SHELFWARE.md)
- **Wave 17 (`v1.9.0` Control Plane):** [`budget_ledger_and_resilience.md`](budget_ledger_and_resilience.md) · [`repo_graph_and_symbol_guard.md`](repo_graph_and_symbol_guard.md) · [`world_contract_pivot_quorum.md`](world_contract_pivot_quorum.md) · [`cul_element_store_and_bridge.md`](cul_element_store_and_bridge.md) · [`overlays_rollups_and_blind_review.md`](overlays_rollups_and_blind_review.md) · [`active_executable_tablets_j3.md`](active_executable_tablets_j3.md) · [`self_host_dogfood_loop.md`](self_host_dogfood_loop.md) · [`fractalwire_agent_comms.md`](fractalwire_agent_comms.md)
- **Wave 16 (`v1.8.0` Evolution & Collective IQ):** [`shadow_evolution_f2.md`](shadow_evolution_f2.md) · [`federated_swarm_protocol_e2.md`](federated_swarm_protocol_e2.md) · [`cul_multi_agent_pool_b2.md`](cul_multi_agent_pool_b2.md) · [`blackboard_collective_iq.md`](blackboard_collective_iq.md) · [`boed_scientist_i1.md`](boed_scientist_i1.md) · [`topology_arena_l1.md`](topology_arena_l1.md) · [`mechanism_index_h1.md`](mechanism_index_h1.md) · [`cognitive_profiler_trace_jit.md`](cognitive_profiler_trace_jit.md) · [`alchemy_grid_lost_civilization.md`](alchemy_grid_lost_civilization.md) · [`second_order_recursion_k1.md`](second_order_recursion_k1.md)

---

## 12. Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| `fractalpus: command not found` | Editable install skipped or `Scripts/` not on `PATH` | Run `pip install -e .` or use `python -m fractalpus.cli <cmd>` |
| Symlink permission error on Windows | Developer Mode / admin symlink privilege disabled | Run `fractalpus install --mode copy --force` |
| Topology hook blocks `edit_file` / `write_file` | You are operating at `L0`/`L1` (or `L2` under `strict` mode) outside `allowed_coordinator_edit_globs` | Fan out downward via `fractalpus bus launch-one --level <L1\|L2\|L3> ...`, or override `topology.*` in `.ops/fractalpus.json` |
| `models set` rejects a model slug | Matches `banned_models.universal_substrings` or `child_only_substrings` | Run `fractalpus models show` to inspect active bans and allowlists |
| Repo override seems ignored | Wrong file name or JSON syntax error | Confirm path is `<repo>/.ops/fractalpus.json` and run `fractalpus doctor --repo <repo>` |
| `gh` CLI warning in `doctor` | GitHub CLI missing or unauthenticated | Install `gh` and run `gh auth login`, or set `github.enforce_issue_binding: false` if offline |
| Hook timeout or `python` missing | macOS/Linux environment only has `python3` | Default `hooks.json` falls back to `python3` automatically; ensure `python3 >= 3.10` is in `PATH` |
