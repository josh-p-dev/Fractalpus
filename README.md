<table>
  <tr>
    <td width="320" align="center" valign="middle">
      <img src="assets/fractalpus-hero.jpg" alt="FRACTALPUS — Octopus fractalis agenticus" width="300" />
    </td>
    <td valign="middle">
      <h2>Portable Multi-Level Agent OS</h2>
      <p>
        Single-chat AI coding sessions rot silently as context compacts and intent drifts.
        <strong>Fractalpus</strong> routes work down recursive neural arms from one sovereign Mantle — keeping every tier isolated, mechanically enforced, and compaction-proof with <strong>one config file</strong>.
      </p>
      <p>
        <strong>L0</strong> Mantle &rarr; <strong>L1</strong> Primary Arms &rarr; <strong>L2</strong> Sub-Branches &rarr; <strong>L3</strong> Mode A Leads &rarr; <strong>Native <code>/swarm</code> Atomic Subagents</strong>
      </p>
      <p>
        <a href="#license"><img alt="License: MITNC-1.0" src="https://img.shields.io/badge/license-MITNC--1.0-8b5cf6.svg" /></a>
        <img alt="Version: 1.9.0" src="https://img.shields.io/badge/version-1.9.0-a855f7.svg" />
        <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-22d3ee.svg" />
        <img alt="Zero Dependencies" src="https://img.shields.io/badge/dependencies-zero-34d399.svg" />
        <a href="llms.txt"><img alt="Agent-Native: llms.txt" src="https://img.shields.io/badge/agent--native-llms.txt-c084fc.svg" /></a>
      </p>
      <p>
        <a href="#60-second-quickstart"><strong>Quickstart</strong></a> &middot;
        <a href="docs/ARCHITECTURE.md">Architecture</a> &middot;
        <a href="#control-plane--what-shipped-in-v190">Control Plane</a> &middot;
        <a href="#closed-loop-rsi-flywheel">RSI Flywheel</a> &middot;
        <a href="#18-command-cli-reference">CLI</a> &middot;
        <a href="#15-bundled-skills">Skills</a> &middot;
        <a href="docs/AGENT-SETUP.md">Agent Setup</a>
      </p>
      <pre><code>pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v1.9.0/fractalpus-1.9.0-py3-none-any.whl
# Or track main: pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy
fractalpus init --auto  # zero-config polyglot discovery in . (cwd)
fractalpus doctor</code></pre>
      <blockquote>
        <strong>For AI Agents:</strong> Read <a href="llms.txt"><code>llms.txt</code></a> for the ultra-dense machine contract, or <a href="docs/AGENT-SETUP.md"><code>docs/AGENT-SETUP.md</code></a> for schema &amp; cross-OS setup.
      </blockquote>
    </td>
  </tr>
</table>

## Why Fractalpus?

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>One Config, Every Tier</strong><br/>
      Edit models, role overrides, ban lists, topology limits, shift budgets, or Wave 7 control-plane flags in <code>fractalpus.config.json</code> (with 6-layer user/repo/local/env overrides) and every launcher, hook, and post-compaction prompt updates automatically.
    </td>
    <td width="50%" valign="top">
      <strong>GitHub Issues as Shared Memory</strong><br/>
      Epics, native Sub-Issues, status labels, and PR-to-Issue gates via <code>fractalpus board</code> let parallel agents coordinate across shifts without collisions or lost context.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>Strict 4-Tier Independent Conversations</strong><br/>
      <code>fractalpus bus</code> spawns isolated <code>L0 &rarr; L1 &rarr; L2 &rarr; L3</code> conversations with dedicated <code>/swarm</code> boards, ASCII depth-tree status (<code>status --tree</code>), blackboard ops, wave closing (<code>close-wave</code>), shift rotation (<code>rotate-shift</code>), and zero-token OS watchers (<code>watch</code>).
    </td>
    <td width="50%" valign="top">
      <strong>Compaction-Proof 5&times;8 PCP Engine</strong><br/>
      Composable Base + Level + Role + Project overlays re-inject on <code>CHECKPOINT</code> compactions and trigger lossless shift rotations before context rot degrades quality.
    </td>
  </tr>
</table>

---

## 60-Second Quickstart

```bash
# 1. Install self-contained zero-dependency v1.9.0 wheel (Python 3.10+)
pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v1.9.0/fractalpus-1.9.0-py3-none-any.whl
# Or install directly from main:
# pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy

# 2. Initialize any repo (defaults to . cwd; auto-discovers Python/TS/Rust/Go toolchains,
#    writes .ops/fractalpus.lock.json, and auto-detects github.repo from origin remote)
fractalpus init --auto
# Or pass an explicit path: fractalpus init --auto /path/to/your-repo
# Or inside your agent session, run: /init-org

# 3. Verify config, git, gh CLI, hooks, scripts, toolchains, and .ops/ state
fractalpus doctor --repo /path/to/your-repo
fractalpus vitals

# 4. Sync GitHub Epics / Sub-Issues & launch work via native CLI
fractalpus board board
fractalpus bus status --tree
fractalpus bus launch-one --level L1 --role chief_of_staff --slot l1_cos --title "L1 Chief of Staff" --brief-file <brief.md> --output-dir <run_dir>

# 5. Inspect RSI Cockpit, live supervisor, & fleet health
#    (--ops-dir is required when paths.ops_runtime_dir is unset in config)
fractalpus metrics --ops-dir .ops --markdown --out cockpit.md
fractalpus metrics --ops-dir .ops --json
fractalpus top
fractalpus status --repo /path/to/your-repo

# 6. Pull upstream updates atomically & migrate fleet
fractalpus upgrade --from-github --ref main --auto-upgrade
fractalpus upgrade --all-repos
```

Configure **custom model bans** and **mutable gearing ratios** (`eco`, `cruise`, `high`, `overdrive`) globally in `~/.config/fractalpus/config.json` (or per-repo in `.ops/fractalpus.json` / `.ops/fractalpus.local.json`), and shift anytime via `fractalpus gear set <eco|cruise|high|overdrive>` or `fractalpus models set ...`. See [`docs/GEAR_SHIFTING.md`](docs/GEAR_SHIFTING.md) and [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

*(For local editable dev: `git clone https://github.com/josh-p-dev/Fractalpus.git && cd Fractalpus && pip install -e . && fractalpus install`. `init` stamps `AGENTS.md`, `.ops/fractalpus.json`, `.ops/fractalpus.lock.json` (so `doctor` passes `config_lock_sync` on Day 1), `.ops/MISSION.json`, `.ops/CURRENT.md`, `.ops/pcp/project.md`, and optional `.codex/` hooks. Presets live in `examples/`: `balanced`, `frontier-heavy`, `budget-fast`.)*

---

## Origin & Philosophy

Fractalpus is rooted in two `@joshpdev` insights — **¿Por Qué No Los Dos?** (May 22: pairing strategic direction with a swarm of specialist coders instead of one monolithic loop) and **Octopus fractalis agenticus** (Aug 28: *"2/3 of the compute in a bio-octopus is located in their arms"* — distributed local autonomy across `L1`/`L2`/`L3` arms with a razor-thin `L0` Mantle). Read the full story in [`docs/ORIGIN_AND_PHILOSOPHY.md`](docs/ORIGIN_AND_PHILOSOPHY.md).

<p align="center">
  <img src="assets/lore/por-que-no-los-dos-may22.jpg" alt="May 22 — ¿Por Qué No Los Dos?" width="46%" />
  &nbsp;
  <img src="assets/lore/fractalpus-octopus-fractalis-agenticus-aug28.jpg" alt="Aug 28 — FRACTALPUS (Octopus fractalis agenticus)" width="46%" />
</p>

---

## Strict 4-Tier Architecture

<p align="center">
  <img src="assets/fractal-topology-animated.svg" alt="Fractalpus Animated Fractal Fan-Out Topology" width="100%" /><br/>
  <sub><em>Neural cascade: <code>L0</code> (<code>org_bus:L1</code>) &rarr; <code>L1</code> (<code>org_bus:L2</code>) &rarr; <code>L2</code> (<code>org_bus:L3</code>) &rarr; <code>L3</code> (<code>swarm:subagent</code>). <code>L4+</code> is hard-blocked.</em></sub>
</p>

`fractalpus.config.json` enforces a **strict 4-tier topology lock** (`l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`):

| Tier | Anatomy | `topology.fanout_law` | Scope & Limits |
| :--- | :--- | :--- | :--- |
| **L0** | **Central Mantle** | `org_bus:L1` | Executive orchestrator (`models.l0`). Strategy, wave planning, routing. **No direct code edits; zero native `/swarm` workers.** |
| **L1** | **Primary Arms** | `org_bus:L2` | Independent domain & shift leads (`models.l1`). Parallel width is physics-bounded by disjoint `--owned-glob` slices and host/budget backpressure (configurable in `fractalpus.config.json`). Decompose Epics into L2 leads. **No direct code edits; zero native `/swarm` workers.** |
| **L2** | **Fractal Sub-Branches** | `org_bus:L3` | Scoped coordination leads (`models.l2`, `max_parallel_l2_per_l1: 6`). Under strict mode (`l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`), **L2 only** delegates execution to Top-Level Mode A **L3** leads. |
| **L3** | **Top-Level Mode A Leads** | `swarm:subagent` | Execution leads (`/l3`, `models.l3`, `max_parallel_l3_per_l2: 4`, label `level:L3`). Fan out native `/swarm` atomic subagents (`models.l3_subagent`, `max_subagents_per_l3: 4`) with mandatory read-only verifier separation (`verifier` / `skeptic`). |
| **L4+** | **Blocked Ceiling** | *(rejected)* | Rejected by `scripts/org_bus.py` and hard-blocked by `hooks/fractal_topology_guard.py`. |

### Mechanical Enforcement (`hooks/fractal_topology_guard.py`)
- Hooks `SessionStart`, `PreInvocation`, and `PreToolUse` across edit/write, `swarm`, `run_command`, and `invoke_subagent`.
- Forbids direct code edits at `L0` and `L1`, allowing only orchestration metadata (`.ops/**`, `**/SHIFT_HANDOFF.*`, `**/deliverable.md`, `**/DONE.json`, `**/*_brief.md`).
- Hard-blocks `swarm{action:"add"}` at `L0`/`L1`, enforces strict `L2 -> org_bus:L3` routing (`l2_direct_edit_soft_limit: 0`, `l2_enforce_mode: "strict"`), and blocks `L4+`.

### DRY 5&times;8 (40-Pair) PCP Matrix (`scripts/pcp_engine.py`)
Every conversation compiles `Base + Level + Role + Project + Pins` from:
- **5 PCP Levels** (`pcp/levels/*.md`): `l0`, `l1`, `l2`, `l3`, `worker`
- **9 PCP Roles** (`pcp/roles/*.md`): `architect`, `builder`, `chief_of_staff`, `coordinator`, `integrator`, `mutation_verifier`, `researcher`, `skeptic`, `verifier`

### Multi-Model Gearing Engine

<p align="center">
  <img src="assets/model-gearing-engine-animated.svg" alt="Fractalpus Animated Multi-Model Gearing Engine" width="100%" /><br/>
  <sub><em>Mutable gearing ratios (<code>eco</code>, <code>cruise</code>, <code>high</code>, <code>overdrive</code>) dynamically route tiers and role overrides without touching code. See <a href="docs/GEAR_SHIFTING.md"><code>docs/GEAR_SHIFTING.md</code></a>.</em></sub>
</p>

Route cheap roles cleanly via `models.role_overrides` (default maps `chief_of_staff`, `researcher`, `skeptic`, and `verifier` to `worker`). Swap tiers anytime with `fractalpus models set ...`, inspect with `fractalpus models show`, or apply a preset with `fractalpus preset <name>`.

---

## Control Plane & What Shipped in `v1.9.0`

**`v1.9.0` ("The Agent-Native Control Plane")** builds on `v1.8.0` with **11 PRs (`#450`–`#461`)** covering durable SQLite-WAL budget ledgers & 3-class circuit breakers, bare-metal incremental AST call graphs & BM25F clarity search, immutable world-physics governance contracts, zero-stealth CUL `ElementStore`/`NativeBridge`, pure `RoleOverlay` & `O(1)`-delta bounded memory rollups, a zero-bloat localhost live SSE Swarm Cockpit (`7,678 B` gzipped), live self-hosting dogfood wiring of all 6 `v1.8.0` engines, 4-generation `FractalWire`, and brutal Honesty Ladder reporting:

| PR / Issue | Epic | Summary |
| :--- | :--- | :--- |
| **PR `#458` (`#413`)** | M-3 | Durable SQLite-WAL `Reserve -> Commit / Rollback` `BudgetLedger` & Lock-Safe 3-Class Circuit Breakers (`TRANSIENT` / `RATE_LIMIT` / `PERMANENT`). |
| **PR `#459` (`#414`)** | C-2 | Bare-Metal Incremental AST Call Graph (`repo_graph.py`), BM25F + `sqrt(gap_top2)` Clarity Search Index, `<15ms` Pre-Edit `symbol_guard.py` (`6.593ms` warm median), and Grounded `fact_card.py`. |
| **PR `#452` (`#415`)** | F-3 | Immutable `OrgPhysicsContract` vs mutable `OrgRuntimeBounds`, Overwrite-Proof `PivotController` FSM, Diverse `QuorumBallot`, Non-Bypassable `PolicyGate`, and `CalibrationStore`. |
| **PR `#456` (`#416`)** | B-3 | Authorized, zero-stealth CUL SQLite-WAL FTS5/BM25F `ElementStore`, Framed Stdio `NativeBridge`, Tier-Isolated `PoolScheduler`, and `CulModalityRouter` (`0 SQLITE_BUSY`, p99 `0.919ms`). |
| **PR `#454` (`#417`)** | G-3 | Pure `RoleOverlay`, `O(1)`-delta bounded `MemoryRollup`, Leave-One-Out `BaselineScorer`, and Evidence-Safe `BlindExcerpt`. |
| **PR `#461` (`#418`)** | A-2 | Zero-Bloat Localhost Live SSE Swarm Cockpit (`7,678 B` gzipped UI, loopback-only HTTP/SSE, snapshot-backed rollback, `1.016ms` p95 at 100k events) & Warm-Up Adaptive RSI Anomaly Detector. |
| **PR `#450` (`#419`)** | J-3 | Active Executable Tablets (`C5` + BOED EIG) Harness + honest `NEGATIVE` live trial (`1/24=4.17%`, Double Premature Closure + `6/12` budget cannibalization discovery). |
| **PR `#455` (`#420`)** | D-2 | Consumer UX, `fractalpus board audit` (`0 P0`, `0 mega_epic_orphan`), Cognitive Profiler/JIT polish, and dynamic `__version__`. |
| **PR `#457` (`#440`)** | A-3 | Live Self-Hosting Dogfood Loop wiring all 6 `v1.8.0` engines + `1.093ms` fail-open telemetry/graveyard hook (`6/6` stages `ok`, `live_verified: true`). |
| **PR `#460` (`#447`)** | C-3 | 4-Generation `FractalWire` (`!FWP1`/`!FWP1T`/`!FWP3`, `SidecarDecoderSentinel` + `SpookyAlert`, `ConceptRegistry`, `EventSubscriptionBus`), `wire_lexicon_guard.py`, and honest 5-arm deterministic benchmark (`C3` Gen 3/4 `+90.4%` primed vs `B1` Compact JSON `+31.3%` vs Gen-2 `C1`/`C2` losing under codebook/retry tax, `live_llm_mode=false`). |
| **PR `#453` (`#451`)** | — | `org_vitals.py` retired-card filtering & newest-first `PortableAstraReceipt` discovery (clearing `SUBSYSTEM_DORMANT` and `HOLLOW_TELEPHONE_CHAIN`). |

### Grand Experiment Honesty Ladder (`v1.8.0` Wave 16 + `v1.9.0` Wave 17)

We never conflate `unit_verified`, deterministic benchmarks, and `live_verified` production trials:

| Track | Scope | Receipt-Backed Status | Key Honest Finding |
| :--- | :--- | :--- | :--- |
| **Wave 16 Core (`F-2`, `E-2`, `G-2`, `B-2`, `G-1`, `L-1`, `I-1`, `H-1`)** | PRs `#382`, `#390`, `#391`, `#407`, `#408`, `#410`, `#411`, `#412` | `unit_verified` | Shipped in `v1.8.0`; live self-hosting wired in `A-3` (`#457`). |
| **Wave 17 `A-3` (`#457`)** | Live self-hosting dogfood loop (6 `v1.8.0` engines) | **`live_verified: true`** | `6/6` stages `ok` with `1.093ms` fail-open telemetry/graveyard hook. |
| **Wave 17 `J-3` (`#450`)** | Active Executable Tablets (`C5` + BOED EIG) live trial | **`NEGATIVE` (live trial)** | `1/24=4.17%`; exposed Double Premature Closure + `6/12` budget cannibalization. |
| **Wave 17 `C-3` (`#460`)** | 4-gen `FractalWire` 5-arm deterministic benchmark | `unit_verified` (`live_llm_mode=false`) | `C3` Gen 3/4 `+90.4%` primed vs `B1` Compact JSON `+31.3%`; Gen-2 `C1`/`C2` lost under codebook/retry tax. |

<p align="center">
  <img src="assets/cross-harness-triad-animated.svg" alt="Fractalpus Optional Cross-Harness Triad" width="100%" /><br/>
  <sub><em>Optional Cross-Harness Triad: Gemini 4 Swarm + optional Codex <code>gpt-6.3-astra</code> <code>xhigh</code> peer sniper + optional Jev-1.16.0 System-1 hot-loop (<a href="docs/JEV_HOT_LOOP.md"><code>docs/JEV_HOT_LOOP.md</code></a>).</em></sub>
</p>

<p align="center">
  <img src="assets/fractalpus-cul-animated.svg" alt="Fractalpus CUL Rust Telemetry Lab" width="100%" /><br/>
  <sub><em><code>fractalpus-cul</code>: Rust-backed causal trace replay &amp; verification lab (<a href="docs/cul/README.md"><code>docs/cul/README.md</code></a>).</em></sub>
</p>

| Capability | Config Section (`fractalpus.config.json`) | Status in `v1.9.0` |
| :--- | :--- | :--- |
| **Polyglot Monorepo Auto-Discovery** | `merge_train`, `paths` | **Shipped** — zero-config `Python / TS / Rust / Go` detection via `fractalpus init --auto` &amp; `scripts/ci_router.py` (routed checks &amp; high-risk globs) |
| **First-Class `fractalpus cul` &amp; Safety Hook** | `cul` (`enabled`, `kill_switch_path`, `outcomes_log_path`) | **Shipped** — 8-subcommand CLI + `hooks/guard_universal_safety.py` + optional Rust `cul_cli` binary ([`skills/cul/SKILL.md`](skills/cul/SKILL.md)) |
| **Non-Advisory `gate_p0` Merge Train &amp; Live Jev** | `merge_train` (`ast_interface_check`, `default_test_cmd`, `high_risk_globs`) | **Shipped** — `fractalpus train run` defaults to `--crosscheck-policy gate_p0` for 2+ branches with live Jev perception ([`docs/JEV_LIVE_INTEGRATION.md`](docs/JEV_LIVE_INTEGRATION.md)) |
| **Organizational Vitals &amp; Mega-Epic Continuity** | `shift_budgets`, `github` | **Shipped** — `fractalpus vitals --assert-live` (`scripts/org_vitals.py`) + mechanical Mega-Epic cold-start &amp; compaction hooks ([`docs/STRATEGIC_CONTINUITY.md`](docs/STRATEGIC_CONTINUITY.md)) |
| **Native CLI &amp; `/l3` Skill Parity** | `topology`, `github` | **Shipped** — 18 CLI commands, 15 skills, strict 4-tier lock ([`docs/wave11_cli.md`](docs/wave11_cli.md)) |
| **Swarm RSI Cockpit &amp; Depth Tree** | `shift_budgets` | **Shipped** — `fractalpus metrics --ops-dir .ops --markdown\|--json` (HTML via `rsi_metrics.py --format html`), `fractalpus bus status --tree`, self-healing `fractalpus board audit` |
| **Self-Contained Wheel Packaging** | `schema_version: "1.0"` | **Shipped** — `fractalpus-1.9.0-py3-none-any.whl` zero-dependency wheel with bundled `_plugin_root/` &amp; `share/fractalpus/` (including `share/fractalpus/assets/logo.svg`) data files |
| **Supervisor &amp; Stall Recovery** | `supervisor` (`stall_seconds`, `loop_threshold`, `max_restarts`, `restart_policy`, `auto_escalate_model`) | **Shipped** — `scripts/org_bus_supervisor.py` &amp; `fractalpus top` |
| **Bi-Temporal Graveyard Graph** | `graveyard` (`path`, `inject_max_scars`, `inject_max_chars`, `require_receipt_verified`) | **Shipped** — `scripts/graveyard_graph.py` scar recall &amp; injection |
| **Adaptive Shadow Routing** | `adaptive_routing` (`mode: "shadow"`, `ledger_path`, `high_risk_threshold`, `min_samples_for_rec`) | **Shipped** — `scripts/routing_bandit.py` &amp; `scripts/rsi_propose.py` |
| **Optional Cross-Harness Triad** | `models.peer_sniper`, `jev_watch` | **Optional** — Gemini 4 Swarm + optional Codex `gpt-6.3-astra` `xhigh` peer sniper + optional Jev-1.16.0 System-1 hot-loop ([`docs/JEV_HOT_LOOP.md`](docs/JEV_HOT_LOOP.md)) |

---

## Closed-Loop RSI Flywheel

<p align="center">
  <img src="assets/rsi-flywheel-animated.svg" alt="Fractalpus Closed-Loop RSI Flywheel" width="100%" /><br/>
  <sub><em>6-stage causal ladder: <code>DETECTED &rarr; DECIDED &rarr; ENFORCED &rarr; TRANSFERRED &rarr; REPLICATED &rarr; ACCELERATED</code> — with preregistered <code>revert</code> enforcement.</em></sub>
</p>

Every shift feeds telemetry into `scripts/rsi_metrics.py`, `scripts/graveyard_graph.py`, and `scripts/rsi_propose.py`, tracked strictly at its highest receipt-backed stage on the 6-stage causal ladder (**`DETECTED -> DECIDED -> ENFORCED -> TRANSFERRED -> REPLICATED -> ACCELERATED`**; see [`docs/META_RSI_VITALS.md`](docs/META_RSI_VITALS.md)). Synthetic harness results are distinguished from live production runs (`unit_verified != live_verified`), and preregistered **`revert`** enforcement rolls back any policy change when held-out benchmarks return negative or ceiling outcomes (`wrong_effects > 0`, `ContaminationError`, `safety_envelope_unchanged != True`, or regression vs. `cold_start`; see [`docs/RSI_WAVE11_TRANSFER.md`](docs/RSI_WAVE11_TRANSFER.md)).

---

## Lossless Shift Relay & `/pcp` Recovery

<p align="center">
  <img src="assets/shift-relay-animated.svg" alt="Fractalpus Animated Lossless Shift Relay and PCP Compaction Recovery" width="100%" /><br/>
  <sub><em><code>CHECKPOINT #1</code> restores <code>/pcp</code>; <code>CHECKPOINT #2+</code> rotates cleanly from Shift N &rarr; Parent &rarr; Shift N+1.</em></sub>
</p>

1. **`CHECKPOINT #1`:** `hooks/pcp_recovery_hook.py` restores the compiled 5&times;8 DRY PCP (`Base + Level + Role + Project + Pins`).
2. **`CHECKPOINT #2+` (`shift_budgets.pcp_rotation_compactions`):** Emits `[SHIFT_ROTATION_TRIGGER]` for a safe-boundary rotation.
3. **5-Step Handshake:** Shift N writes `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` and checks `fractalpus bus validate --kind handoff` &rarr; Parent audits &rarr; Parent runs `fractalpus bus launch-one` for Shift N+1 &rarr; Shift N+1 verifies cold-start and sends `[HANDOFF_ACK]` &rarr; Parent runs `fractalpus bus retire --archive`.

---

## 18-Command CLI Reference

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus board` | `bootstrap`, `create`, `link`, `transition`, `comment`, `close`, `board`, `audit`, `apply-plan` | GitHub Epics, native Sub-Issues, status labels, and self-healing audit |
| `fractalpus bus` | `launch`, `launch-one`, `launch-sniper`, `status`, `watch`, `retire`, `rebind`, `validate`, `board-post`, `board-read`, `board-clear`, `audit-worktrees`, `close-wave`, `rotate-shift` | Conversation lifecycle, `status --tree`, blackboard, zero-token OS watcher (forwards verbatim to `org_bus`) |
| `fractalpus crosscheck` | `--base <sha> --a <sha> --b <sha>` | 4-variant behavioral crosscheck backed by `behavioral_crosscheck` (exits `0` `no_interaction_in_probes`, `1` `interaction_found`/`branch_already_broken`, `2` invalid args, `3` `inconclusive_merge_conflict`/`inconclusive_env_error`) |
| `fractalpus cul` | `status`, `topology`, `operator --owned-window-demo`, `capture --hwnd owned-demo`, `probe --text <query>`, `replay`, `auth`, `kill-switch {engage\|status\|clear}` | Fail-closed Computer Use Layer CLI (`auth`, `kill-switch`, `replay` work in pure Python; window commands use the optional Rust `cul_cli` binary; [`skills/cul/SKILL.md`](skills/cul/SKILL.md)) |
| `fractalpus doctor` | `--repo <dir>`, `--json` | Validate configs, `git`, `gh`, `hooks.json`, core scripts, and `.ops/` state |
| `fractalpus dogfood` | `run` (`--ops-dir`, `--repo-root`, `--unit-only`, `--json`, `--json-out`) | Run the self-host 6-engine dogfood cycle |
| `fractalpus fleet` | `add`, `list`, `remove` | Manage registered repositories for multi-repo status and upgrades |
| `fractalpus gear` | `show\|set <eco\|cruise\|high\|overdrive>`, `--scope <org\|epic:N\|slot:name\|path:glob>`, `--min-gear`, `--max-gear`, `--override` | Inspect or set automatic transmission gears and envelopes ([`docs/GEAR_SHIFTING.md`](docs/GEAR_SHIFTING.md)) |
| `fractalpus init` | `[repo_dir]` (default `.`), `--auto`, `--interactive`, `--github-repo`, `--worktree-root`, `--ops-runtime-dir`, `--preset`, `--codex-hooks`, `--force` | Stamp `AGENTS.md`, `.ops/` (including Day-1 `.ops/fractalpus.lock.json`), and optional `.codex/` bridge into any repo |
| `fractalpus install` | `--target <dir>`, `--mode symlink\|copy`, `--force` | Install Fractalpus into your Antigravity plugins directory |
| `fractalpus metrics` | `--ops-dir <dir>`, `--json`, `--markdown`, `--out <path>` | Swarm RSI metrics & depth/verifier telemetry aggregator (`--format html` via `rsi_metrics.py`) |
| `fractalpus models` | `set` (`--l0`..`--l3-subagent`, `--worker`, `--ban`), `show` | Atomically update or inspect effective model tiers, overrides, and bans |
| `fractalpus preset` | `[name]`, `--list`, `--repo <dir>`, `--config <path>` | List or apply `balanced`, `frontier-heavy`, or `budget-fast` presets |
| `fractalpus status` | `--repo <dir>`, `--json` | Report plugin version (`1.9.0`), install mode, repo schema, and conflicts |
| `fractalpus top` | `--ops-dir <dir>`, `--json` | Live supervisor & stall-recovery dashboard backed by `org_bus_supervisor.py` |
| `fractalpus train` | `run [--crosscheck\|--no-crosscheck] [--crosscheck-policy {advisory,gate,gate_p0}] [--crosscheck-cmd <cmd>] [--astra-audit] [--astra-policy {gate,warn,off}]` | Merge-train execution with non-advisory `gate_p0` default for 2+ branches and optional Live Jev / Astra gates ([`docs/wave11_cli.md`](docs/wave11_cli.md)) |
| `fractalpus upgrade` | `--repo <dir>`, `--from-github`, `--ref main`, `--auto-upgrade`, `--all-repos`, `--dry-run`, `--json` | Pull upstream updates, update `.ops/fractalpus.lock.json`, migrate fleet |
| `fractalpus vitals` | `[--assert-live]`, `[--strict-advisory]`, `[--json]`, `[--repo-root <path>]`, `[--config <path>]` | Organizational vitals and anti-dormancy checker backed by `scripts/org_vitals.py` ([`docs/META_RSI_VITALS.md`](docs/META_RSI_VITALS.md)) |
| `fractalpus watch` | `<subcmd>` | Standing evidence watch and idempotent wake CLI backed by `jev_watch` (exits `0` clean, `1` error/`jev_watch` unavailable/`budget_exhausted`, `2` invalid args) |

### GitHub Issues Workflow

```bash
fractalpus board board
fractalpus board create --title "Ship feature X" --epic <N>
fractalpus board apply-plan --plan wave_plan.json
fractalpus board transition --issue <M> --status in-progress
fractalpus board transition --issue <M> --status in-review --comment "PR #<PR> (<head-SHA>)"
fractalpus board close --issue <M> --comment "Merged in #<PR> (<main-SHA>)"
fractalpus board audit
```

---

## 15 Bundled Skills

| Skill | Purpose |
| :--- | :--- |
| `/astra-sniper` | Scoped 1-pass cross-harness read-only peer red-team & multimodal judge (`models.peer_sniper`) |
| `/borax-party` | Anti-slop Borax hunts, Prior-Art Pyramid ascension, and Swarm Cup culture |
| `/chief-of-staff` | Standing DRY ops charter reusable across `L0`–`L3` (board sync, verbatim dumps, PR prep) |
| `/cul` | Safe Computer Use Layer (`fractalpus cul`) owned-window workflow, kill-switch, and telemetry ([`skills/cul/SKILL.md`](skills/cul/SKILL.md)) |
| `/gh-board` | Jira-style GitHub Epics, native Sub-Issues, `apply-plan`, and status label workflows |
| `/init-org` | Stamp the Layer-2 project cartridge (`AGENTS.md`, `.ops/`, optional `.codex/`) into any repo |
| `/l0` | Executive orchestrator & maintainer interface (`models.l0`, Central Mantle) |
| `/l1` | Domain coordinator / shift lead (`models.l1`, fans out via `org_bus:L2`) |
| `/l2` | Focused coordination branch (`models.l2`, strict delegation via `org_bus:L3`) |
| `/l3` | Scoped Mode A execution lead (`models.l3`, native `/swarm` atomic subagents, verifier split) |
| `/ops-delegate` | Delegate bounded ops bookkeeping to `chief_of_staff` via `fractalpus bus launch-one` |
| `/pcp` | DRY 5&times;8 Post-Compaction Prompt engine (`init` / `pin` / `render` / `inspect`) |
| `/research-plan` | 2-Phase cheap-scout to falsifiable disjoint `plan.md` protocol |
| `/rsi-loop` | Closed-loop operational RSI (`Observe -> Diagnose -> Patch -> Verify`) across waves |
| `/shift-handoff` | Green/Yellow/Red staleness rubric + lossless `SHIFT_HANDOFF.md`/`.json` handshake |

---

## Single-File Configuration (6-Layer Merge)

`scripts/config_loader.py` resolves config from lowest &rarr; highest priority:

1. Plugin defaults: `<PLUGIN_ROOT>/fractalpus.config.json`
2. User overrides: `~/.config/fractalpus/config.json` (or `$FRACTALPUS_USER_CONFIG`)
3. Committed repo overrides: `<repo>/.ops/ORG_CONFIG.json` (legacy), then `<repo>/.ops/fractalpus.json`
4. Machine-local gitignored override: `<repo>/.ops/fractalpus.local.json`
5. Explicit config file: `$FRACTALPUS_CONFIG`
6. Environment variables: `FRACTALPUS_*` (and `ANTIGRAVITY_PROJECT_ID`)

```json
{
  "schema_version": "1.0",
  "org_name": "MyProject",
  "models": { "l1": "gemini-4-neon-medium" },
  "topology": { "max_parallel_l2_per_l1": 4, "l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0 },
  "github": { "repo": "your-org/your-repo", "enforce_issue_binding": true, "require_sub_issues_per_wave": true }
}
```

---

## Repository Scripts & Verification

31 scripts ship in `scripts/`:
`behavioral_crosscheck.py`, `check_public_hygiene.py`, `ci_router.py`, `config_loader.py`, `fractalpus_cli.py`, `gear_shifting.py`, `gh_board.py`, `graveyard_graph.py`, `invoke_astra_portable.py`, `jev_adapter.py`, `jev_gates.py`, `jev_tile_search.py`, `jev_watch.py`, `live_activation_verify.py`, `merge_train.py`, `migrations.py`, `mutation_check.py`, `north_star_cul_demo.py`, `org_bus.py`, `org_bus_supervisor.py`, `org_vitals.py`, `pcp_engine.py`, `repo_profiler.py`, `rolling_ledger.py`, `routing_bandit.py`, `rsi_lesson_registry.py`, `rsi_live_transfer_benchmark.py`, `rsi_metrics.py`, `rsi_propose.py`, `rsi_recursion_experiment.py`, `rsi_transfer_eval.py`.

```bash
# Public hygiene, secret scanning, schema/version & doc-sync parity gate
python -B scripts/check_public_hygiene.py

# Test suite & local CLI doctor check
python -B -m pytest -q
fractalpus doctor --repo .
```

### Core Engineering Laws & RSI Ethos
> **Friction is a gift.** **Hone autonomic reflex.** **Improve through the work.** **Channel the water.** **Up hill is the only way.** **Physics, not wishes.** **Signal-to-noisemaxx.** **Snoop does not roll his own joints.** **There's a guy for that.** **Go deep, go wide. Do.** **Reduce, Reuse, Recycle.** **Take the wheel and drive.**

- **Honesty Ladder:** Separate receipts, deductions, and hypotheses (`unit_verified` &ne; `live_verified`).
- **Anti-Monkey-Paw:** Optimize for real human outcomes, never hollow `EXIT=0` checks.
- **Zero LLM Polling:** Park reactively via `fractalpus bus watch` or `swarm_wait`.
- **Clean Git Hygiene:** Feature branch &rarr; PR &rarr; merge &rarr; `git pull --ff-only origin main`. Numeric PID kills only.

---

## License

MIT + NO CLAUDE License (MITNC-1.0) — see [`LICENSE`](LICENSE). The [upstream license](https://github.com/the-shop/mitnc) provides MIT-style permissions while excluding Anthropic, PBC and specified affiliates and operations from those rights.

<p align="center">
  <img src="assets/logo.svg" alt="Fractalpus Emblem" width="28" height="28" /><br/>
  <sub><strong>Fractalpus</strong> &middot; <em>Octopus fractalis agenticus</em> &middot; Distributed intelligence, one config file.</sub>
</p>
