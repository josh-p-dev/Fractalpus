# Fractalpus (`v5.21.84`) — Agent-Native Setup & Configuration Reference

**Plain-English intro:** If you've ever watched a single AI coding session lose the plot halfway through a big feature, overwrite its own work, or burn tokens re-explaining the repo, Fractalpus fixes that. **Two things make it different:** Fractalpus **builds itself continuously** (autonomous feature waves, living docs, scar memory, and RSI loops), and it **builds any project you point it at** (Python, TypeScript, Rust, or Go) by turning any coding agent into a coordinated multi-agent team with strict file ownership, automatic context recovery, built-in safety guardrails, and GitHub Issues as shared memory — using pure Python 3.10+ stdlib with zero third-party dependencies.

This guide is for both human maintainers and autonomous AI agents (**Antigravity, Claude Code, Codex, Cursor, Windsurf, and Gemini CLI**) installing, configuring, and verifying **Fractalpus `v5.21.84`** (*Octopus fractalis agenticus*).

> **For Uninstalled Users:** Don't run `fractalpus start` yet — start with the **1-click copy prompt** in [`../README.md`](../README.md) or [`guide/FIRST-5-MINUTES.md`](guide/FIRST-5-MINUTES.md). Paste it into any coding agent you already use, and it adapts to your OS and harness automatically using the latest GitHub Release.

> **For Agents Reading This Repo:** If a user asks you to set up, onboard, configure, tune, or upgrade Fractalpus in their repository, **follow [`AGENT-ONBOARDING-INTERVIEW.md`](guide/AGENT-ONBOARDING-INTERVIEW.md) first**. It provides the Phase 0 auto-inspection checklist, Day-1 branching setup interview, and Day-2+ lifecycle routing table, linking back here only for deep schema/CLI details. Humans can also kick off a dedicated `[L0]` project lead from any normal Antigravity chat with `/fractalpus <goal>`.

> **Flagship docs:** [`../README.md`](../README.md) · [`ARCHITECTURE.md`](ARCHITECTURE.md) · [`FRONTIER-RESEARCH.md`](reference/FRONTIER-RESEARCH.md) · [`../llms.txt`](../llms.txt) (ultra-compact machine manifest).

---

## 1. Prerequisites

- **Python 3.10+** (pure stdlib — zero third-party packages required)
- **Git** (for feature-branch/PR workflow and `worktree` hygiene)
- **GitHub CLI (`gh`)** *(optional, recommended)* — enables `fractalpus board` Epics, Sub-Issues, `audit`, and `fractalpus doctor` board checks
- **Any supported coding-agent harness:** Antigravity, Claude Code, Codex, Cursor, Windsurf, or Gemini CLI

---

## 2. Cross-OS Installation (GitHub Release — Never `git clone` for Users)

Fractalpus packages a collision-free `fractalpus/` Python namespace (`fractalpus.cli`, `fractalpus.org_bus`, `fractalpus.gh_board`, `fractalpus.config_loader`, `fractalpus.migrations`, `fractalpus.hooks`) with the complete plugin tree bundled inside `fractalpus/_plugin_root/` via the in-tree PEP 517 backend (`fractalpus/_build_backend.py`) and wheel data files including `share/fractalpus/assets/logo.svg` (sourced from `assets/logo.svg`). Top-level `scripts/` and `hooks/` packages are never installed into downstream `site-packages/`.

> **Installation Rule:** End users and onboarding agents install **exclusively from GitHub Releases** ([`releases/latest`](https://github.com/josh-p-dev/Fractalpus/releases/latest)) — **never** instruct users to run `git clone`, and **never** use `pip install fractalpus` (the package is distributed via GitHub Releases, not PyPI).

**Install the Latest Release Wheel (Recommended — Zero Clone, Zero Third-Party Deps):**

```bash
# Latest release page: https://github.com/josh-p-dev/Fractalpus/releases/latest
pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v5.21.84/fractalpus-5.21.84-py3-none-any.whl
fractalpus install --mode copy
fractalpus doctor --repo /path/to/your-repo
```

*(Contributors hacking on Fractalpus itself should follow [`../CONTRIBUTING.md`](../CONTRIBUTING.md) for local development setup.)*

### 6-Harness Setup Matrix

| Harness | Install & Plugin Wiring | Cross-Harness Rules / Hooks | Notes |
| :--- | :--- | :--- | :--- |
| **Antigravity** | `fractalpus install --mode copy` (auto-targets `~/.gemini/config/plugins/fractalpus` or custom `--target`) | Native `hooks.json` (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop`), `rules/AGENTS.md`, `skills/*/SKILL.md` | Full 4-tier topology, `/fractalpus` slash commands, pinned `[L0]`/`[L1]` conversations |
| **Claude Code** | Release wheel + `fractalpus install --mode copy` + `fractalpus discover --export-bridges --harnesses claude` | `AGENTS.md` + exported Claude bridge instructions & CLI workflows (`fractalpus`) | Optional peer reviewer via `claude` CLI (`fractalpus peer-review`) |
| **Codex** | Release wheel + `fractalpus init --auto --codex-hooks` + `fractalpus discover --export-bridges --harnesses codex` | Portable `.codex/hooks.json` + `.codex/run_hook.py` (zero hardcoded machine paths) | Optional peer sniper via `codex` CLI (`scripts/invoke_astra_portable.py`) |
| **Cursor** | Release wheel + `fractalpus discover --export-bridges --harnesses cursor` | `AGENTS.md` + exported Cursor bridge rules & `fractalpus` CLI | Uses the same `.ops/fractalpus.json` contract and safety rails |
| **Windsurf** | Release wheel + `fractalpus discover --export-bridges --harnesses generic` | `AGENTS.md` + generic cross-harness bridge rules & `fractalpus` CLI | Same zero-dependency CLI, board, and verification gates |
| **Gemini CLI** | Release wheel + `fractalpus discover --export-bridges --harnesses generic` | `AGENTS.md` + generic cross-harness bridge rules & `fractalpus` CLI | Same zero-dependency CLI, board, and verification gates |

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

- **Universal Stack-Aware Auto-Profiler (`<3s` via `init --auto` / `stack-profile`):** Zero-config discovery across root and nested monorepo package manifests (**Python / TS / Rust / Go**), auto-wiring `merge_train.default_test_cmd` with the detected test runner(s) (never falling back to `pytest` on non-Python repositories) and seeding `merge_train.high_risk_globs` routed through `scripts/ci_router.py` and consumed by `merge_train.assess_risk`. Run `fractalpus stack-profile --summary` for a compact `<2KB` single-line JSON repo profile or `fractalpus stack-profile --pre-pr-plan` for a deterministic stack-adaptive pre-PR verification plan. When `git remote get-url origin` resolves to a GitHub `owner/repo` (SSH or HTTPS), `github.repo` is populated with `github.enforce_issue_binding: true` and `require_sub_issues_per_wave: true`; when `github.repo` is empty/unconfigured, both flags default to `false` for local-first operation.
- **Offline-safe diagnostics (`fractalpus doctor`):** Reports detected repository binaries on `PATH` under `repo_toolchains` (`PASS`/`WARN`) and surfaces optional accelerators (`jev`, `astra`) under `accelerators` as `ready` or `degraded_offline_safe` (advisory only — never `FAIL`). Pass `--fix` to auto-fix `.ops/fractalpus.lock.json` version drift and orphaned staging directories.
- **Capability discovery & bridges (`fractalpus discover`):** Probes agent harnesses, toolchains, and primitive gaps, and exports/checks idempotent cross-harness bridges (`--export-bridges [--harnesses codex,claude,cursor,generic] [--dry-run] [--check]`). See [`CROSS_HARNESS_DISCOVERY.md`](guide/CROSS_HARNESS_DISCOVERY.md).
- **Flagship `models.l0` & `eco` gear defaults (`fractalpus.config.json`):** Active model slugs for every tier (`l0`, `l1`, `l2`, `l3`, `l3_subagent`, `worker`, `peer_sniper`) and gear (`eco`, `cruise`, `high`, `overdrive`) live exclusively in [`../fractalpus.config.json`](../fractalpus.config.json) (and are read at runtime via `scripts/config_loader.py`). Run `fractalpus models show` or `fractalpus gear show` to inspect your resolved effective models (`models.peer_sniper_enabled: false` by default).

### 4-System Yin-Yang Keys (`OpenRouter + Jev` — `[HIGHLY RECOMMENDED]`)

Configure **OpenRouter (`deepseek/deepseek-v4.1-flash-1214`) + Jev (`jev-1.16.0`)** together in one cross-OS, echo-free command:

```bash
fractalpus keys set --both --prompt --whitelist-recommended --verify-live
```

- **Cross-OS Echo-Free Safety:** Uses Python's `getpass.getpass()`, so macOS `zsh`, Linux `bash`, and Windows `PowerShell` users never hit shell `read -s` syntax differences or leak secrets to stdout/history.
- **Automatic Orchestration:** Once configured, **Fractalpus automatically decides where, when, and how to invoke them** across hooks, SmartScripts, Auto-Composer, 1,000-mind Squads (`HyperSquadRunner`), log compaction, routing, and sleep distillation.
- **Offline Fail-Open & Secret Hygiene:** If skipped or offline, Fractalpus degrades cleanly with **zero-crash offline fail-open fallback** to deterministic local heuristics. Keep `.ops/`, `.ops/*key*`, and `.ops/.*key*` in `.gitignore`, and check non-sensitive status via `fractalpus keys status`.
- **Hosted-Jev Honesty:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`, strictly optional); only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local. See [`JEV-SETUP.md`](guide/JEV-SETUP.md).

<!-- FRACTALPUS:AUTOGEN:START -->
> **Live Release Summary (`v5.21.84` — Auto-Synced):**
> - **Parallelism & Adaptive Topology:** `#unlimited` (`null`) across all tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`, `default_max_l2_per_l1`) plus coupling-based 1-hop sniper fast path — zero arbitrary slot or file-count caps; bounded only by disjoint file ownership and physical backpressure.
> - **Model Tier Defaults (`fractalpus.config.json`):** L0 `gemini-4-neon-high` · L1 `gemini-helium-medium` · L2 `gemini-helium-low` · L3 `gemini-helium-low` · Worker `gemini-helium-low` (`models.peer_sniper_enabled: false`).
> - **Hosted vs. Local Tier Split:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`, strictly optional with deterministic offline parity); only local deterministic tiers (**UIA / DXGI / DOM / SmartScripts**) run at `$0` local.
> - **Verified Surface Parity:** `243` top-level `fractalpus` CLI commands · `5` PCP levels × `16` core PCP roles · `48` bundled skills · `84` scripts · `13` registered organ probes (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`).
> - **Latest Highlights (`v5.21.84` from `CHANGELOG.md`):**
>   - **Onboarding Truth Epic (`#9946` — `ONB-TRUTH-2/4/5`):** Fixed 5 cold-wheel onboarding CLI ergonomics failures (`#9973`), cured sub-second `lock.pip_debris` and downstream `live_probes` deadlocks (`#9985`)…
>   - **SmartScripts Real-ROI Epic (`#9959` — `SS-REAL-2/3`):** Hardened 5 daily-driver 3-gear fleet SmartScripts (`#9989`) and wired daily-driver SmartScripts into default PCP roles and sniper launch defaults…
>   - **Meta-Meta Anti-Slop Epic (`#9966` — `MM-1..4`):** Added executable docs & cold-wheel isolated end-user gate (`#9992`), zero-silent-zero AST gate curing 6 modules (`#9986`), SmartScript & CLI shelfware…
>   - **`<1ms` Cached Config & Strangler-Fig Decomposition (`SING-37`, `SING-38`):** Extracted `config_loader` into `config_cells` with `<1ms` mtime/size/env cache (`#9987`); decomposed `daemon_supervisor` into…
> - **Single-Source Sync Gate:** `python -B scripts/sync_living_docs.py --write` (deterministic, offline-safe CI parity check).
<!-- FRACTALPUS:AUTOGEN:END -->

> **Release History:** See [`../CHANGELOG.md`](../CHANGELOG.md) for the full release history (`v1.7.0`–`v3.9.0`).

---

## 4. Native CLI Reference (All 243 Top-Level Commands — v5.21.84)

Fractalpus `v5.21.84` exposes **243 top-level `fractalpus` commands**. Always invoke native `fractalpus` commands rather than internal module paths.

### Unified Living CLI — 15 Domain Verbs (`fractalpus --help`)

`fractalpus --help` organizes the everyday surface into **15 domain verbs** across three groups. Run `fractalpus --help --all` to list all **241** top-level and backward-compatible legacy commands documented in the complete table below.

| Group | Domain Verb | Purpose |
| :--- | :--- | :--- |
| **Core Workflow** | `init` | Stack-aware onboarding, install & fleet setup |
| | `status` | Live organism status, agent tree, metrics & spend profile |
| | `doctor` | Health diagnostics, vitals, capabilities, live probes & security shield |
| | `bus` | Multi-level conversation bus, Push-First Comms v2, auction scheduler & VoI scout planner |
| | `board` | GitHub Epics/Sub-Issues & multi-human co-swarm |
| | `ship` | Ship PRs, merge train, local CI, triage, crosscheck, peer-review & worktrees |
| **Actuation, Memory & Autonomy** | `hands` | Universal Ghost Hands desktop + parallel browser actuation & visual grounding |
| | `memory` | Bi-temporal provenance memory, graveyard, scars, blackboard, stigmergy, tablets, capsules & Merkle ledger |
| | `evolve` | Governed self-evolution, RSI, autophagy, SmartScripts, cartridges, elegance & portals |
| | `autopilot` | Background merge-train, heartbeat supervisor, watch & MCP server |
| **Configuration, Evaluation & Surgery** | `config` | Model tiers, transmission gears, presets, routing, topology & Jev calibration |
| | `eval` | Frontier Arena, benchmarks, experiment scientist, leaderboard, BoN-MAV & autocurriculum |
| | `architect` | Polyglot contention radar, AST conflict cones & strangler refactoring |
| | `exorcise` | AI-native brownfield repo exorcism engine |
| | `upgrade` | Upgrade installed wheel/plugin & migrate `.ops/` + `AGENTS.md` |

Key nested v3 surfaces:
- **Dad-mode diagnostics:** `fractalpus v3-status`, `fractalpus v3-doctor`, `fractalpus live-probes`, `fractalpus capabilities --verify-live`
- **Jeverage & train:** `fractalpus jev receipts`, `fractalpus jev calibrate`, `fractalpus train autopilot`, `fractalpus train release`
- **Ghost Hands:** `fractalpus hands web-rag`, `scout`, `multitab`, `probe`, `defect`, `visual-gate`, `cdp`, `modality`, `validate-trace`
- **Autonomous RSI:** `fractalpus graveyard`, `fractalpus scar [triage|draft-repro]`, `fractalpus smartscripts`, `fractalpus pheromones`, `fractalpus rsi`
- **Collective IQ & Eval/CI:** `fractalpus specialization [select|propose|eval|scorecard]`, `fractalpus route [recommend|ledger|budget]`, `fractalpus race`, `fractalpus capsule`, `fractalpus eval`, `fractalpus ci [affected|local|graph]`

| Command | Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus benchmark` | `[--json] [options]` | Run closed-loop organizational benchmark and fault-injection suite |
| `fractalpus blackboard` | `[--state-dir <dir>] [--json]` | Inspect `StigmergicBlackboard` and `CausalGraveyard` state |
| `fractalpus board` | `bootstrap`, `create`, `link`, `transition`, `comment`, `close`, `board`, `audit`, `apply-plan` | Jira-grade GitHub Epics, native Sub-Issues, status transitions, self-healing drift audit, and wave plan application |
| `fractalpus consent-onboarding` | `[options]` | Universal consent-first onboarding discovery CLI |
| `fractalpus do` | `"<intent>" [--path P ...] [--dry-run] [--no-auto-compose] [--escape-reason R] [--json]` \| `stage --status\|--promote\|--demote` | Thin cellular S0/S1/S2 intent router with HMAC-signed `do.receipt.v1` receipts, circuit-breaker pin rollback, and `<100ms` stage demotion |
| `fractalpus depot` | `status\|catalog\|probe\|run [--json]` | Backward-compatible alias for `fractalpus smartscripts depot` (Smartscript-Depot v0.2.x dynamic capability bridge) |
| `fractalpus frontier-belief-swarm` | `status\|verify\|transfer [--json]` | Bayesian Belief DAG, Swarm Thermodynamics, and privacy-airlocked cross-project transfer CLI |
| `fractalpus projects` | `discover\|bootstrap\|launch\|transfer [--json]` | First-class multi-project Antigravity L0 orchestrator CLI |
| `fractalpus rsi-cockpit` | `render\|status [--no-network] [--json]` | Live wave-over-wave RSI behavioral delta cockpit renderer (`HTML`/`Markdown`/`JSONL`) |
| `fractalpus frontier-visual-ux` | `status\|verify\|crucible [--json]` | Pillar F4 spatial UI memory, modality-true UX judge & Bloodshot UX crucible CLI |
| `fractalpus speculative` | `status\|race [--json]` | Cellular speculative execution race & telemetry CLI organ |
| `fractalpus gh-portal` | `plan`, `screen`, `file-issue`, `mint-epic` | Composable 3-gear GitHub Issues & Mega-Epics organ (Blood S0 scrubber/validator + Jev S1 dedup/atomicity + DeepSeek S2 planner) |
| `fractalpus hunt-smartscripts` | `scan\|synthesize\|tune-jev\|reflex-check` | Backward-compatible alias for `fractalpus smartscripts hunt` (repo-specific SmartScript hunter and Jev 1.16.0 tuner) |
| `fractalpus intervention-credit` | `[options]` | SS-31 intervention-aware credit attribution CLI |
| `fractalpus intel` | `status\|ask\|json\|auth\|probe` | Embedded OpenRouter DeepSeek V4.1-1214 System-2 organ with redaction, cache, and budget tracking |
| `fractalpus jev-craft` | `lint\|permute\|design\|patterns\|cost` | Jev 1.16.0 LTSafe craft advisor: lint packs, permute Choice options, recommend patterns, design starter packs, and estimate costs |
| `fractalpus bus` | `launch`, `launch-one`, `launch-sniper`, `send`, `directory`, `inbox`, `done`, `status`, `retire`, `rebind`, `validate`, `board-post`, `board-read`, `board-clear`, `audit-worktrees`, `close-wave`, `rotate-shift` | Multi-level conversation bus (forwards verbatim to `org_bus`), Push-First Comms v2 (`send`, `directory`, `inbox`, `done`), ASCII 4-tier tree (`status --tree`), blackboard, worktree audit, and shift lifecycle |
| `fractalpus capabilities` | `[--repo <dir>]`, `[--json]`, `[--out <path>]` | Machine-readable CLI & runtime capability manifest (`--out` writes UTF-8 without BOM) |
| `fractalpus catalog` | `[options]` | Browse and inspect bundled skills, SmartScripts, and capabilities |
| `fractalpus demo` | `[options]` | Interactive guided demo and showcase of Fractalpus capabilities |
| `fractalpus btw` | `[options]` | Quick side-question / background context query without derailing the active mission |
| `fractalpus script-hunt` | `[options]` | Backward-compatible alias for `fractalpus smartscripts hunt` (hunt and propose reusable SmartScript candidates) |
| `fractalpus start` | `[options]` | Guided quick-start entry point to launch Fractalpus in a repository |
| `fractalpus commute` | `[options]` | Two-way commute voice copilot and hands-free mission briefings |
| `fractalpus connect` | `[options]` | Connect and configure external harnesses, IDEs, or remote swarm endpoints |
| `fractalpus cost` | `[options]` | Inspect token, API, and compute cost breakdowns across waves and models |
| `fractalpus hands-record` | `[options]` | Record Ghost Hands desktop/browser trajectories for `$0` SmartScript distillation |
| `fractalpus hands-swarm` | `[options]` | Orchestrate parallel `#unlimited` Ghost Hands browser and desktop swarms |
| `fractalpus lease` | `[options]` | Acquire, renew, inspect, or release distributed resource and worktree leases |
| `fractalpus new` | `[options]` | Scaffold new Fractalpus cells, SmartScripts, skills, or project workspaces |
| `fractalpus replay-card` | `[options]` | Generate and inspect shareable execution replay cards from completed runs |
| `fractalpus ui` | `[options]` | Launch the local Fractalpus mission control and live telemetry web UI |
| `fractalpus skill-config` | `get\|parse-nl\|set <skill> ...` | Inspect or update per-skill configuration (e.g., `ghost-hands`) |
| `fractalpus ci-local` | `[--repo <dir>] [--json] [options]` | Run local CI verification gates (lint, unit tests, hygiene) |
| `fractalpus config` | `models`, `gear`, `preset`, `route`, `topology`, `jev` | Unified configuration hub for model tiers, auto-transmission gears, presets, routing economy, topology, and Jev calibration |
| `fractalpus contribute` | `[subcmd] [options]` | Contributor economy ledger, bounty/attestation, and reward accounting |
| `fractalpus crosscheck` | `--base <sha> --a <sha> --b <sha> [options]` | 4-variant behavioral crosscheck CLI backed by `behavioral_crosscheck` ([`docs/wave11_cli.md`](archive/research/wave11_cli.md)) |
| `fractalpus hands` (alias `fractalpus ghost-hands`) | `status`, `topology`, `operator --owned-window-demo`, `capture --hwnd owned-demo`, `probe --text <query>`, `find --image <path> --query <text>`, `replay`, `auth`, `kill-switch {engage\|status\|clear}` | Fail-closed Computer Use Layer wrapper (with safety hook & optional Rust `ghost-hands-cli` binary) for owned-window perception, transactional input, atomic kill-switch, and `.ops/ghost_hands_outcomes.jsonl` telemetry ([`skills/ghost-hands/SKILL.md`](../skills/ghost-hands/SKILL.md)) |
| `fractalpus ghost-hands` | `status`, `desktop`, `act`, `windows`, `capture`, `browse`, `attach`, `policy` | Ghost Hands universal OS Desktop Apps/GUIs across Isolated HDESKs, Virtual Desktops 2..N, and Co-Pilot (FIRST/EQUAL) + Parallel Real Browsers; Tier-A auto / Tier-B human-gated |
| `fractalpus doctor` | `[--repo <dir>] [--fix] [--json]` | Verify config, schema, hooks, `git`/`gh` CLIs, core runtime scripts, `.ops/` health, offline-safe `repo_toolchains` (detected binaries on `PATH` as `PASS`/`WARN`), and advisory `accelerators` (`jev` and `astra` as `ready` vs `degraded_offline_safe` — never `FAIL`); `--fix` auto-fixes lockfile version drift and orphaned staging dirs |
| `fractalpus dogfood` | `run [--ops-dir <dir>] [--repo-root <dir>] [--unit-only] [--json] [--json-out <path>]` | Run the self-host 6-engine dogfood cycle |
| `fractalpus fleet` | `add`, `list`, `remove` | Manage the multi-repo fleet registry for batch upgrades |
| `fractalpus gear` | `show\|set <eco\|cruise\|high\|overdrive> [--scope <org\|epic:N\|slot:name\|path:glob>] [--min-gear ...] [--max-gear ...] [--override]` | Inspect or set automatic transmission gears and envelopes ([`docs/GEAR_SHIFTING.md`](guide/GEAR_SHIFTING.md)) |
| `fractalpus init` | `[repo_dir] [--auto] [--interactive] [--preset <name>] ...` | Bootstrap a repository (defaults to `.`) with `AGENTS.md`, `.ops/` (including Day-1 `.ops/fractalpus.lock.json`), and optional `.codex/` bridge |
| `fractalpus install` | `[--mode symlink\|copy] [--target <dir>] [--force]` | Install the bundled plugin tree into your harness plugins directory |
| `fractalpus jit` | `[--trials <n>] [--json]` | Run Trace JIT stack-descent ablation and guard checks |
| `fractalpus metrics` | `[--ops-dir <dir>] [--json \| --markdown] [--out <path>]` | Aggregate empirical cross-wave RSI & depth telemetry (Swarm RSI reporting) |
| `fractalpus models` | `set`, `show` | View merged effective model config/overrides or atomically update tier slugs and bans |
| `fractalpus nozzle` | `run\|list\|verify` | Backward-compatible alias for `fractalpus smartscripts nozzle` (cellular SmartScript nozzle runner) |
| `fractalpus octopus-census` | `[args...]` | Live 110-organ activation census & capability ledger report |
| `fractalpus onboard` | `[--repo <dir>] [options]` | Guided `<30s` cold onboarding and repository readiness workflow |
| `fractalpus oss-shield` | `[--repo <dir>] [--json] [options]` | Run OSS hygiene and zero-leakage shield checks |
| `fractalpus peer-review` | `enable\|disable\|status\|run [--harness claude-code\|codex] [--pr <num>] [--json]` | Run unified cross-harness PR peer reviews (`scripts/peer_reviewer.py`) |
| `fractalpus preset` | `[--list] <balanced\|frontier-heavy\|budget-fast> [--repo <dir>]` | List or apply curated model and shift-budget presets |
| `fractalpus profile` | `[--ledger <path>] [--json]` | Inspect cognitive trace profiler ledger and spend summaries |
| `fractalpus script` | `record`, `compile`, `run`, `list`, `inspect`, `heal`, `rollback`, `stats` | Backward-compatible alias for `fractalpus smartscripts` (deprecated; prefer `fractalpus smartscripts`) |
| `fractalpus skills-mesh` | `list`, `route`, `graph`, `verify`, `doctor` | Unified autonomic Skills Reflex Mesh: discover skills, route queries/hooks, render capability dependency graphs (`json\|mermaid\|text`), verify metadata/cycles (`--strict`), and diagnose index/module status (`--repo-root`, `--index-path`, `--json`) |
| `fractalpus status` | `[--repo <dir>]` | Inspect plugin version, install mode/target, repo schema, overrides, and legacy conflicts |
| `fractalpus team` | `join`, `lease`, `renew`, `release`, `status`, `branch` | Multi-human co-swarm coordination with GitHub-native TTL leases, fencing tokens, and `swarm/<handle>/<slug>` branches ([`docs/W23E_MULTI_HUMAN_COSWARM.md`](archive/research/W23E_MULTI_HUMAN_COSWARM.md)) |
| `fractalpus tablets` | `[--registry-dir <dir>] [--json]` | Inspect `FederatedRegistry` tablets and bundle hygiene |
| `fractalpus top` | `[--ops-dir <dir>] [--json]` | Live supervisor & stall-recovery dashboard backed by `org_bus_supervisor.py` |
| `fractalpus train` | `run --branches feature-a feature-b --crosscheck [--crosscheck-policy {advisory,gate,gate_p0}] [--crosscheck-cmd <cmd>]` | Merge-train execution with streamed `ci_router` checks, `gate_p0` default behavioral crosscheck for 2+ branches (`advisory` otherwise), and Live Jev perception ([`docs/wave11_cli.md`](archive/research/wave11_cli.md)) |
| `fractalpus upgrade` | `[--from-github] [--ref <ref>] [--repo <dir> \| --all-repos] [--dry-run] [--json]` | Pull updates from GitHub (pinning `.ops/fractalpus.lock.json`), run idempotent migrations, and verify with `doctor` |
| `fractalpus vitals` | `[--assert-live] [--strict-advisory] [--json] [--repo-root <path>] [--config <path>]` | Organizational vitals, anti-dormancy, and `borax_stub_audit` checker with `--assert-live` enforcement (`CRITICAL` alarm on `p0_count > 0`), backed by `scripts/org_vitals.py` ([`docs/META_RSI_VITALS.md`](reference/META_RSI_VITALS.md), [`docs/borax_anti_stub_enforcer.md`](reference/borax_anti_stub_enforcer.md)) |
| `fractalpus watch` | `<subcmd> [options]` | Standing evidence watch and idempotent wake CLI backed by `jev_watch` ([`docs/wave11_cli.md`](archive/research/wave11_cli.md)) |
| `fractalpus worktree` (alias: `fractalpus worktrees`) | `gc \| [subcmd] [options]` | Manage and garbage-collect (`gc`) isolated agent git worktrees |
| `fractalpus wire` | `protocol`, `bridge` | Run wire protocol (`wire_protocol`) or shadow fleet bridge (`wire_fleet_bridge`) commands |
| `fractalpus quorum` | `[--json]` | Run quorum consensus and voting checks |
| `fractalpus shadow-rsi` | `[--json]` | Run shadow RSI cycle and telemetry checks |
| `fractalpus ship` | `[options]` | End-to-end feature-branch ship workflow (tests, hygiene, PR, and merge-train readiness) |
| `fractalpus ship-sharded` | `status\|scale\|claim\|renew\|release\|reap\|route\|verify` | Sharded Chief-of-Staff (CoS) pool operations, atomic PR leases, `#pr-ready` routing, and shard pre-checks |
| `fractalpus experiment-scientist` | `--baseline <path> --candidate <path> --output <path>` | Run pre-registered, paired randomized blind evaluation with anytime-valid `SymmetricEProcess` |
| `fractalpus topology` | `[--task-json <json>] [--use-jev] [--state-path <path>] [--self-test]` | Route tasks via Adaptive Topology Gearing Router (`AdaptOrch` + `AgentConductor` + `LinUCBBandit`) |
| `fractalpus autocurriculum` | `[args...]` | Adaptive task curriculum runner (`fractalpus.learning`) |
| `fractalpus capsule` | `[args...]` | Proof-carrying knowledge capsules |
| `fractalpus causal-replay` | `[args...]` | Forwards commands to `fractalpus.causal_replay` |
| `fractalpus ci` | `[affected\|local\|graph]` | Unified CI routing, affected-test selection, and graph inspection |
| `fractalpus eval` | `[args...]` | Continuous frontier eval arena |
| `fractalpus graveyard` | `[args...]` | Bi-temporal causal graveyard & scar recall |
| `fractalpus jev` | `[receipts\|calibrate]` | Jev System-1 receipts and calibration |
| `fractalpus keys` | `status\|set\|verify\|clear\|whitelist\|route` | Echo-free downstream API key setup (OpenRouter & Jev), model whitelisting, and 59-provider OpenRouter auto-routing preview |
| `fractalpus live-probes` | `[--json]` | Run live diagnostic probes |
| `fractalpus pheromones` | `[args...]` | Stigmergic pheromone ledger and decay |
| `fractalpus proof-verify` | `[args...]` | Forwards commands to `fractalpus.proof_verifier` |
| `fractalpus race` | `[args...]` | Multi-candidate race & routing calibration |
| `fractalpus route` | `[recommend\|ledger\|budget]` | Cross-harness routing economy |
| `fractalpus rsi` | `[args...]` | Autonomous RSI cycle and diagnostics |
| `fractalpus scar` | `[triage\|draft-repro]` | Scar triage and repro drafting |
| `fractalpus smartscripts` | `[args...]` | **Canonical entrypoint** for SmartScript catalog, hunting, compilation, benchmarking, healing, nozzle/depot bridges, and lifecycle (legacy aliases: `script`, `hunt-smartscripts`, `script-hunt`, `nozzle`, `depot`, `smartscript-compile`, `smartscript-bench`, `smartscript-compound`, `smartscript-heal`, `smartscript-native`) |
| `fractalpus specialization` | `[select\|propose\|eval\|scorecard]` | Agent specialization selection & scorecards |
| `fractalpus stack-profile` | `[--repo <dir>] [--max-depth <n>] [--json] [--summary] [--pre-pr-plan]` | `<3s` Universal Stack-Aware Repository Auto-Profiler (alias for `fractalpus init stack-profile`) |
| `fractalpus stigmergy` | `[args...]` | Stigmergic coordination compiler |
| `fractalpus architect` | `[args...]` | Generate architecture & Amdahl contention analysis for repositories and waves |
| `fractalpus epistemic` | `tablets\|null-work\|radar\|reopen\|p3\|crucible\|tournament\|extinction` | Run Rev-51 executable epistemic organs (C5 Arrival Tablets, Null-Work Probe, Capability Radar, Reopen Triggers, P3 Harness, 5-Arm Crucible, Policy Tournament & Belief Extinction Tracker) |
| `fractalpus autopilot-watchdog` | `[status\|evict\|verify] [--json]` | Track O autopilot immortality watchdog, Win32 Job-Escape cascade & expired-lease eviction |
| `fractalpus frontier-conformal-voi` | `[verify\|plan\|status] [--json]` | Frontier F1 Online Conformal CRC (ACI + GRAPA E-Process) & Active-Inference VOI Designer |
| `fractalpus frontier-evolution` | `[verify\|step\|archive] [--json]` | Frontier F2 CVT-MAP-Elites (CMA-ME/MAE), DGM Stepping-Stone Lineage & Cross-Family Pareto Arena |
| `fractalpus frontier-pcc` | `[compile\|verify] [--json]` | Frontier F3 Proof-Carrying SmartScript Compiler & Zero-TOCTOU Verifier |
| `fractalpus frontier-causal-credit` | `[verify\|attribute] [--json]` | Frontier F7 Pearl do-calculus Causal Intervention Engine & Counterfactual Shapley Credit |
| `fractalpus frontier-bai` | `[verify\|route] [--json]` | Frontier F8 Anytime-Valid E-Value Best-Arm Identification (BAI) Router |
| `fractalpus frontier-quorum` | `[verify\|fuse\|plan] [--json]` | Frontier F10 Correlated Conformal Quorum Fusion & Budgeted Multi-Horizon VOI Planner |
| `fractalpus frontier-blind-witness` | `[verify\|quarantine\|diff] [--json]` | Frontier R3 Cryptographic Blind-Witness Quarantine, AST Expectation Diff & Anti-Mock-Tautology Gate |
| `fractalpus frontier-persona-chemistry` | `[verify\|route\|status] [--json]` | Frontier R4 32-Persona Psychometric Space & Live Persona BAI Chemistry Router |
| `fractalpus frontier-replay` | `[verify\|replay\|retract] [--json]` | Frontier F11 Hippocampal Sleep-Replay Stigmergic Index & Transitive Auto-Retraction Engine |
| `fractalpus frontier-egraph` | `[verify\|optimize\|saturate] [--json]` | Frontier F6 Effect-Aware E-Graph Equality Saturation & DAG Superoptimizer |
| `fractalpus sovereign` | `[status\|failover\|arbitrage\|verify] [--json]` | Sovereign Harness-Agnostic Executive Runtime & Subscription Arbitrage CLI |
| `fractalpus frontier-ghost-hands-hardening` | `[verify\|matrix\|playbook\|ssrf] [--json]` | Frontier R2 Ghost Hands Cross-OS Hardening, Cerebellum Playbooks & S0 SSRF Guard |
| `fractalpus frontier-reopen-wisdom` | `[verify\|scan\|status] [--json]` | Frontier R1 840x Reopen-Ideas Fast Scanner & Graveyard Wisdom Pipeline |
| `fractalpus frontier-acd` | `[verify\|forge\|eval] [--json]` | Frontier F9 Automated Capability Discovery & Leakage-Free Alice/Bob Skill Forge |
| `fractalpus frontier-cognition` | `[verify\|mesh\|status] [--json]` | Frontier Wave-4A Rev66 SS-01/SS-02/SS-08 Cognition Mesh |
| `fractalpus frontier-faculty` | `[verify\|form\|swap] [--json]` | Frontier Wave-4A Autonomous Faculty Formation & #365 Swap-Out Survival |
| `fractalpus frontier-consequential` | `[verify\|credit\|ci] [--json]` | Frontier Wave-4A SS-31 Intervention-Aware Learning & Perturbation CI |
| `fractalpus frontier-jevception` | `[verify\|optimize\|pack] [--json]` | Frontier Wave-4A SS-04 Autonomic Jev 1.16 Pack Optimizer & Jevception |
| `fractalpus frontier-specialize` | `[verify\|unhollow\|forge] [--json]` | Frontier Wave-4A Autonomic Unhollow, Specialize Forge, Synergy Wave Injector & Astra Scar Ingestor |
| `fractalpus frontier-belief-revision` | `[verify\|revise\|retract] [--json]` | Frontier Wave-4B Semantic Belief Revision, TTL Auto-Retraction, Atomic Rollback & Zombie-Belief PR Gate |
| `fractalpus frontier-bitemporal` | `[verify\|query\|pack] [--json]` | Frontier Wave-4B Bi-Temporal Causal Memory 8192-Char PPR, Joint-Sufficiency Packer & Local Private Council Seats |
| `fractalpus frontier-compute-abi` | `[verify\|bench\|status] [--json]` | Frontier Wave-4B SovereignKernelABI Benchmark-Gated Dual-Native Compute Substrate |
| `fractalpus frontier-hypersquad` | `[verify\|aimd\|crystallize] [--json]` | Frontier Wave-4B Post-Agent 1,000-Mind HyperSquad AIMD, 4-Rung Crystallizer, SpecialistLiaisons & RepoSandboxJail |
| `fractalpus frontier-work-market` | `[verify\|post\|replay] [--json]` | Frontier Wave-4B Anti-Fractalpus #1396 Flat Work-Market & Typed-Effect Replay Parity |
| `fractalpus studio` | `[serve\|status\|verify] [--json]` | Smartscript-Depot v0.3.0+ Studio Server & E-Graph Optimizer Bridge |
| `fractalpus replay` | `[run\|verify\|merkle] [--json]` | Smartscript-Depot v0.3.0+ Merkle Replay & CaMeL IFC Audit Bridge |
| `fractalpus native-cutover` | `status\|install\|evaluate\|activate\|rollback` | Blood-native 3-OS cutover, circuit breaker, and oracle gate manager |
| `fractalpus exorcise` | `[args...]` | AI-native 5-phase brownfield repository exorcism council |
| `fractalpus v3-doctor` | `[--json]` | Living organism health and readiness diagnostics |
| `fractalpus v3-status` | `[--json]` | Concise living organism status summary |
| `fractalpus auction` | `[args...]` | Conflict-Cone Auction Scheduler for disjoint wave/PR allocation |
| `fractalpus autophagy-bot` | `[args...]` | Sleep Autophagy PR Bot for automated cruft and monolith pruning |
| `fractalpus autopilot` | `[args...]` | Autonomous wave and workflow autopilot runner |
| `fractalpus bon-mav` | `[args...]` | Best-of-N Multi-Agent Verification (BoN-MAV) tournament runner |
| `fractalpus cartridge` | `[args...]` | Portable Domain Cartridges and squad speciation manager |
| `fractalpus ci-triage` | `[args...]` | Auto-CI-Triage v2 failure classifier and cure synthesizer |
| `fractalpus compose` | `catalog\|plan\|portal\|verify` | Recursive Auto-Composer composing SmartScripts, CLI cells, and Blood verbs into `smartscript.v2` portals |
| `fractalpus evo-daemon` | `[args...]` | Live GEPA+DGM and 4D MAP-Elites self-evolving archive daemon |
| `fractalpus gh-browser-farm` | `[args...]` | Ghost Hands v2 32+ tab real Chrome/Edge browser farm |
| `fractalpus gh-cerebellum` | `[args...]` | Ghost Hands v2 live procedural cerebellum compiler & replay |
| `fractalpus gh-gauntlet` | `[args...]` | Ghost Hands v2 zero-AXTree dogfood gauntlet |
| `fractalpus gh-screenspot` | `[args...]` | ScreenSpot-Pro / OSWorld visual grounding benchmark harness |
| `fractalpus gh-som-zoom` | `[args...]` | Set-of-Mark (SoM) + crop-zoom visual grounding CLI |
| `fractalpus humanizer` | `score\|translate\|metaphor\|dialogue` | Blood-first engineering jargon translator and two-host dialogue generator |
| `fractalpus leaderboard` | `[args...]` | Cryptographically signed release-over-release Pareto leaderboard |
| `fractalpus mcp` | `[args...]` | Zero-dependency Living-Organism MCP server and bridge |
| `fractalpus memory` | `[args...]` | HippoRAG-2 bi-temporal provenance hypergraph and PPR recall |
| `fractalpus merkle` | `[args...]` | SLSA-for-Agents Merkle provenance ledger and receipt verifier |
| `fractalpus neuro-pbt` | `[args...]` | Neuro-PBT population-based training and evolution runner |
| `fractalpus podcast` | `probe-tts\|plan\|compile-cues\|render\|verify` | Composable Kokoro-82M GPU podcast cue compiler, renderer, and fail-closed verifier |
| `fractalpus bloodshot` | `audit\|sync\|verify\|render` | Author, audit, sync, verify, and render portable Bloodshot 3D/2D films (WGSL/MetalRT) |
| `fractalpus doctrine` | `list\|check\|export` | Inspect and verify the executable doctrine registry |
| `fractalpus lab` | `run\|status` | Run and inspect Fractalpus lab experiments |
| `fractalpus proprioception` | `snapshot\|watch` | Inspect live fleet proprioception and telemetry |
| `fractalpus stigmergic-board` | `[args...]` | Stigmergic Blackboard coordination and pheromone board |
| `fractalpus supervisor-daemon` | `[args...]` | `120s/240s` Heartbeat Supervisor daemon for non-freezing swarms |
| `fractalpus verify-falsify` | `[--diff-base <ref>] [--compile-graveyard] [--json]` | Shift-left counterfactual verification & executable Astra-to-graveyard antibody compiler |
| `fractalpus voi-plan` | `[args...]` | Value-of-Information (VoI) Scout Allocator and wave planner |
| `fractalpus perturbation` | `audit [options]` | Audit Jev/S1 packs and repository gates against SS-09/SS-10/SS-11 and render `LegibleNetScoreboardV2` |
| `fractalpus rubric-antibodies` | `rubric-optimize\|antibodies-compile\|antibodies-check` | Diagnose/optimize Jev rubrics and compile/check negative-ledger antibodies |
| `fractalpus crucible-gen4` | `status\|solve\|seal-check\|ablate` | Gen-4 slim-tablet BoN diversity solver and sealed `#368-v2` crucible harness |
| `fractalpus hands-backends` | `probe\|capabilities\|self-test` | Probe and self-test cross-platform Ghost Hands native backends (Windows/Linux/macOS) |
| `fractalpus epistemic-cal` | `score-verifiers\|recalibrate\|audit-scope` | Calibrate verifier predictions and audit diffs for scope-narrowing |
| `fractalpus feature-bench` | `run\|score-roi\|leaderboard` | FeatureBench multi-commit synthesis harness & SWE-Lancer economic-value frontier scorer |
| `fractalpus headless-audit` | `scan\|self-test` | Audit and self-test zero-console-popup Windows headless subprocess spawning |
| `fractalpus hemorrhage-audit` | `profile\|relocate-check\|benchmark` | Audit, relocate, and benchmark JSONL hot-loop I/O and ephemeral DB placement |
| `fractalpus meld-sync` | `classify\|repair-plan\|sync-worktrees` | MELD 5-outcome consent-gated sync and CoAgent MTPO conflict-repair engine |
| `fractalpus playbook` | `sync\|status\|dismiss-keys-nudge\|reset-keys-nudge` | Manage the generated capability playbook and keys onboarding nudge |
| `fractalpus sale-dala` | `auction\|filter-board\|simulate` | SALE `<=150`-token strategy-bid pre-dispatch and DALA VCG strategic silence |
| `fractalpus arch-svg` | `render\|pareto\|verify` | Generate privacy-safe living architecture SVG and Pareto charts |
| `fractalpus ci-watcher` | `status\|scan\|watch` | Event-driven CI/release watcher and RED-zone staleness scanner |
| `fractalpus handoff-compress` | `compress\|verify\|bench` | `<500ms` lossless handoff capsule compressor |
| `fractalpus screenspot-bench` | `run\|gate\|report` | GTA1 grounding and ScreenSpot-Pro/OSWorld e-value benchmark gate |
| `fractalpus wal-motif` | `mine\|compile\|parity` | Typed-effect WAL motif miner and 5-stack SmartScripts parity |
| `fractalpus work-market` | `post\|claim\|settle\|train` | Flat event-sourced `#1396` work-market and HEAD-SHA merge-train portal |
| `fractalpus autopilot-verify` | `rpc-health\|workspace-parity\|verify` | Sovereign autopilot RPC/CLI health bridge and workspace parity verifier |
| `fractalpus daemon-watchdog` | `launch\|watchdog\|reap` | Native breakaway daemon launcher, 60s hook watchdog, and disk-pressure reaper |
| `fractalpus smartscript-compile` | `compile\|verify\|stats` | Backward-compatible alias for `fractalpus smartscripts compile` (trace-to-hybrid-smartscript compiler) |
| `fractalpus wire-mesh` | `route\|budget\|status` | Native Blood `#1396` market router and modality budget portal |
| `fractalpus crucible-gen4-live` | `run\|verify\|report` | Live-LLM 2-stage `#368-v2` `Gen_4` FOOM runner and active `<=4KB` slim-membrane bus pipeline |
| `fractalpus crystallize` | `run\|verify\|status` | 4-rung Taste-the-Sauce autonomic crystallizer and Jev `1.16` semantic boundary portal compiler |
| `fractalpus prompt-audit` | `scan\|report\|retire` | Pillar-4-safe autophagy and prompt-retirement auditor |
| `fractalpus smartscript-bench` | `run\|mutant\|parity` | Backward-compatible alias for `fractalpus smartscripts bench` (`SCAR_CONTRACT` mutant checker and native-vs-Python parity benchmark) |
| `fractalpus genius-capsule` | `pack\|verify\|inspect` | Pack, verify, and inspect signed executable `GeniusCapsuleV1` artifacts |
| `fractalpus hardware-probe` | `[--json] [--device-preference <dev>] [--fast]` | Probe cross-OS hardware and multi-Python GPU/accelerator capabilities |
| `fractalpus lifecycle-audit` | `scan\|cli-only\|run-post-wave` | Audit organ lifecycle consumption and run post-wave consolidation autowiring |
| `fractalpus podcast-bench` | `[--probe-only] [--precision <mode>] [--json]` | Probe RTX/CUDA capabilities and run live Baseline vs CUDA Turbo TTS benchmarks |
| `fractalpus deliverable-qa` | `verify\|verify-receipt` | Fail-closed `DeliverableQAGate` verification and canonical SHA-256 receipt signing |
| `fractalpus gravity-well` | `scan\|intervene\|status` | Forced metacognition gravity-well impulse sensor and intervention bridge |
| `fractalpus recover-intent` | `detect\|harvest\|audit\|plan\|run` | Brownfield prompt archaeology, Bucket-A airgap, `a_1 -> a_2` (`E+ A- C+ N- O+`) truth audit & AST-disjoint wave compiler |
| `fractalpus reopen-radar` | `scan\|register\|status` | Decision reopen-trigger radar and telemetry registry |
| `fractalpus witness-audit` | `grade\|quarantine\|status` | Blind witness grader and grader quarantine audit CLI |
| `fractalpus consent-onboarding` | `status\|prompt\|record` | Universal consent-first disabled-organ discovery and decision store |
| `fractalpus intervention-credit` | `metrics\|record\|trust` | SS-31 intervention telemetry, metrics, and scar/routing trust updates |
| `fractalpus plan-council` | `seal\|verify\|status` | AmbitionMaxxing Planner Council and canonical `PlanContractV1` seal/verifier |
| `fractalpus prior-art-gate` | `<paths...> [--verify-paths] [--require-citations] [--json]` | Verify research/plan prior-art citations include primary-source receipts |
| `fractalpus persona-race` | `[--live] [--repo-root] [--min-effective-n] [--json]` | 4-arm divergent synthesis, mandatory placebo control, and 20-case anti-sycophancy oracle |
| `fractalpus auto-upgrade` | `status|enable|disable|check [--repo <path>] [--json]` | Opt-in downstream auto-upgrade policy, hook, and status management |
| `fractalpus distill-mind` | `run\|verify\|status` | Distill mind/session trajectories into compact reusable artifacts |
| `fractalpus handoff-capsule` | `pack\|verify\|inspect` | Cross-repo `GeniusCapsuleV1` handoff packager and verifier |
| `fractalpus release-train` | `plan\|run\|status` | Autonomous release-train orchestration and parity verification |
| `fractalpus reopen-ideas` | `scan\|list\|reopen` | Scan and reopen deferred ideas when preconditions become satisfied |
| `fractalpus truth-check` | `run\|verify` | Fail-closed repository truth-check and claim receipt verifier |
| `fractalpus belief-dag` | `supersede\|resolve\|lineage\|status` | Append-only Reason+Expiry belief supersession DAG & lineage store |
| `fractalpus contradiction-scan` | `run\|status` | Detect semantic contradictions between candidate invariants and active beliefs/policies |
| `fractalpus fault-taxonomy` | `classify\|verify-receipt\|taxonomy` | 4-way contested-failure fault taxonomy classifier with blind-witness isolation |
| `fractalpus shatter` | `partition\|dispatch\|status\|handoff\|mcp` | Optional override CLI for AST-disjoint wave shattering |

<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:START -->
### Complete Auto-Generated CLI Command Index (`243` Commands)

`fractalpus activation-sweeper` · `fractalpus anti-mock-gate` · `fractalpus arch-map` · `fractalpus arch-svg` · `fractalpus architect` · `fractalpus arena` · `fractalpus auction`
`fractalpus audit-repo` · `fractalpus auto-upgrade` · `fractalpus autocurriculum` · `fractalpus autophagy-bot` · `fractalpus autopilot` · `fractalpus autopilot-health` · `fractalpus autopilot-ipc`
`fractalpus autopilot-verify` · `fractalpus autopilot-watchdog` · `fractalpus autopilot-wire` · `fractalpus bench-holdout-24` · `fractalpus bench-hook-latency` · `fractalpus bench-kernel-abi`
`fractalpus benchmark` · `fractalpus blackboard` · `fractalpus board` · `fractalpus bon-mav` · `fractalpus btw` · `fractalpus bus` · `fractalpus bus-dispatch-bench` · `fractalpus bus-resume`
`fractalpus bus-resurrect` · `fractalpus capabilities` · `fractalpus capsule` · `fractalpus cartridge` · `fractalpus cascade` · `fractalpus catalog` · `fractalpus causal-replay` · `fractalpus cbom`
`fractalpus census-fix` · `fractalpus ci` · `fractalpus ci-local` · `fractalpus ci-triage` · `fractalpus ci-watcher` · `fractalpus claude-pool` · `fractalpus cleanroom-release` · `fractalpus commute`
`fractalpus compose` · `fractalpus compounding-dashboard` · `fractalpus compounding-scorecard` · `fractalpus config` · `fractalpus connect` · `fractalpus consent-onboarding`
`fractalpus contradiction-scan` · `fractalpus contribute` · `fractalpus cost` · `fractalpus crosscheck` · `fractalpus crucible-gen4` · `fractalpus crucible-gen4-live` · `fractalpus daemon-watchdog`
`fractalpus deliverable-qa` · `fractalpus demo` · `fractalpus depot` · `fractalpus depot-crucible` · `fractalpus depot-parity` · `fractalpus discover` · `fractalpus distill-mind` · `fractalpus do`
`fractalpus docs-cold-wheel` · `fractalpus doctor` · `fractalpus doctor-fastpath` · `fractalpus doctor-repair-nul` · `fractalpus doctor-verify` · `fractalpus doctrine` · `fractalpus dogfood`
`fractalpus end-user-proof` · `fractalpus epistemic` · `fractalpus epistemic-cal` · `fractalpus eval` · `fractalpus exorcise` · `fractalpus experiment-scientist` · `fractalpus fault-taxonomy`
`fractalpus feature-bench` · `fractalpus federate` · `fractalpus federation-hub` · `fractalpus federation-stress` · `fractalpus feedback` · `fractalpus fleet` · `fractalpus fleet-heal`
`fractalpus fleet-upgrade-verify` · `fractalpus flywheel-crucible` · `fractalpus gear` · `fractalpus genius-capsule` · `fractalpus gh-portal` · `fractalpus ghost-hands` · `fractalpus graveyard`
`fractalpus gravity-well` · `fractalpus handoff-capsule` · `fractalpus handoff-compress` · `fractalpus handoff-verify` · `fractalpus hands` · `fractalpus hardware-probe` · `fractalpus harness`
`fractalpus headless-audit` · `fractalpus help` · `fractalpus hemorrhage-audit` · `fractalpus hook-bench` · `fractalpus host-governor` · `fractalpus hub-scale` · `fractalpus hud`
`fractalpus hud-receipts` · `fractalpus humanizer` · `fractalpus hunt-smartscripts` · `fractalpus init` · `fractalpus install` · `fractalpus installer-slo-chaos` · `fractalpus intel`
`fractalpus intervention-credit` · `fractalpus jev` · `fractalpus jev-craft` · `fractalpus jev-tune` · `fractalpus jit` · `fractalpus keys` · `fractalpus lab` · `fractalpus lease`
`fractalpus lifecycle-audit` · `fractalpus live-probes` · `fractalpus mcp` · `fractalpus meld-sync` · `fractalpus memory` · `fractalpus merkle` · `fractalpus metabolic` · `fractalpus metrics`
`fractalpus models` · `fractalpus multistack-crucible` · `fractalpus native-cutover` · `fractalpus new` · `fractalpus octopus-census` · `fractalpus offline-bundle` · `fractalpus onboard`
`fractalpus onboarding-crucible` · `fractalpus ops-gc` · `fractalpus org-learning` · `fractalpus organism-hud` · `fractalpus orphan-sweep` · `fractalpus oss-shield` · `fractalpus override`
`fractalpus packaging-parity` · `fractalpus parity-check` · `fractalpus peer-review` · `fractalpus perturbation` · `fractalpus plan-council` · `fractalpus playbook` · `fractalpus podcast`
`fractalpus pqc` · `fractalpus pqc-release-verify` · `fractalpus pre-pr-antibodies` · `fractalpus preset` · `fractalpus prior-art-gate` · `fractalpus profile` · `fractalpus profile-guard`
`fractalpus projects` · `fractalpus prompt` · `fractalpus prompt-audit` · `fractalpus proof-verify` · `fractalpus proprioception` · `fractalpus quickstart` · `fractalpus quorum` · `fractalpus race`
`fractalpus reachability` · `fractalpus recover-intent` · `fractalpus release-parity` · `fractalpus release-precut-gate` · `fractalpus release-sim` · `fractalpus release-train`
`fractalpus reopen-ideas` · `fractalpus reopen-radar` · `fractalpus replay` · `fractalpus replay-card` · `fractalpus reply-discussion` · `fractalpus role-tournament` · `fractalpus roles`
`fractalpus route` · `fractalpus routing` · `fractalpus routing-calibration` · `fractalpus rsi` · `fractalpus rsi-gate-synth` · `fractalpus rsi-loop` · `fractalpus rubric-antibodies`
`fractalpus s2-floor` · `fractalpus s2-floor-activate` · `fractalpus sale-dala` · `fractalpus scar` · `fractalpus scorecard` · `fractalpus script` · `fractalpus script-hunt` · `fractalpus shadow-rsi`
`fractalpus shatter` · `fractalpus shelfware-gate` · `fractalpus shift` · `fractalpus ship` · `fractalpus ship-sharded` · `fractalpus showcase-airlock` · `fractalpus skill-config`
`fractalpus smartscript-compound` · `fractalpus smartscript-heal` · `fractalpus smartscript-native` · `fractalpus smartscripts` · `fractalpus smartscripts-preflight` · `fractalpus smoke-check`
`fractalpus specialization` · `fractalpus speculative` · `fractalpus stack-detect` · `fractalpus stack-profile` · `fractalpus start` · `fractalpus status` · `fractalpus studio`
`fractalpus supervisor-daemon` · `fractalpus swarm-summary` · `fractalpus tablets` · `fractalpus team` · `fractalpus telemetry` · `fractalpus top` · `fractalpus topology` · `fractalpus train`
`fractalpus transfer-crucible` · `fractalpus triad-demo` · `fractalpus truth-check` · `fractalpus ui` · `fractalpus upgrade` · `fractalpus upgrade-chaos` · `fractalpus v3-doctor`
`fractalpus v3-status` · `fractalpus verify-falsify` · `fractalpus vitals` · `fractalpus voi-plan` · `fractalpus watch` · `fractalpus watchdog` · `fractalpus wheel-purity` · `fractalpus wire`
`fractalpus wire-mesh` · `fractalpus witness-audit` · `fractalpus work-market` · `fractalpus worktree` · `fractalpus worktree-gc` · `fractalpus worktree-pool`
<!-- FRACTALPUS:AUTOGEN:CLI_COMMANDS:END -->

> **Merge-train crosscheck:** `fractalpus train run --branches feature-a feature-b --crosscheck [--crosscheck-policy {advisory,gate,gate_p0}] [--crosscheck-cmd <cmd>]` runs the 4-variant behavioral crosscheck during train execution (`--branches` is required; defaults to enabled with `gate_p0` for 2+ branches, `advisory` otherwise) and attaches `crosscheck_result` to the receipt (see [`docs/wave11_cli.md`](archive/research/wave11_cli.md)).

### Fleet Lifecycle & Upgrade (`v5.21.84`)

See [`UPGRADING.md`](reference/UPGRADING.md) or invoke `/upgrade` ([`skills/upgrade/SKILL.md`](../skills/upgrade/SKILL.md)) for full upgrade & `SessionStart` auto-sync details.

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

### Multi-Level Bus (`fractalpus bus`) — Push-First Comms v2

Forwards subcommands and flags verbatim to `org_bus` (including `--help`). Under **Rev 43 Push-First Comms v2**, parents end their turn cleanly with **zero polling loops** and wake reactively on `send_message`; ONE singleton `autopilot` / `supervisor-daemon` heartbeat daemon rescues stalled or canceled children (`120s` nudge -> `240s` parent alert).

```bash
# Inspect the live 4-tier ASCII tree and watchdog zones
fractalpus bus status --tree

# Launch an independent top-level conversation (L1, L2, or Mode A L3)
fractalpus bus launch-one --level L1 --role chief_of_staff --slot l1_cos --title "L1 Chief of Staff" --brief-file <brief.md> --output-dir <run_dir>
fractalpus bus launch-one --level L3 --parent-cid <L2_CID> --role builder --auto-role-layer --slot l3_impl --title "L3 Builder" --brief-file <brief.md> --output-dir <run_dir>

# Push-First Comms v2: send structured push messages, manage logical directory & durable inbox, and close out DONE.json
fractalpus bus send --to @parent --subject "PR ready" --body "Merged checks green"   # targets: @l0, @cos, @parent, @lane:<slot>, @owner:<glob>, or topics #pr-ready, #contract-change, #blocker, #wave-complete
fractalpus bus directory list                                                       # manage .ops/bus_directory.json logical role/topic bindings that survive shift rotations
fractalpus bus inbox list                                                           # list, drain, or acknowledge durable .ops/bus_inbox/ messages
fractalpus bus done --file <shift_dir>/DONE.json                                    # atomically write, validate, and close out DONE.json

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

## 5. Strict 4-Tier Topology, 5×16 PCP Matrix & 48 Bundled Skills

Fractalpus `v5.21.84` enforces the **strict 4-tier architecture** (`l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`):

```text
L0 (org_bus:L1) -> L1 (org_bus:L2) -> L2 (org_bus:L3) -> Top-Level Mode A L3 -> Native /swarm Atomic Subagents
```

- **`L0`, `L1`, and `L2`** do NOT spawn native `/swarm` workers for product code edits; under strict mode, **L2 only** delegates downward to Top-Level Mode A **L3** (`level:L3`) through `fractalpus bus launch-one`.
- **Only `L3`** spawns native `/swarm` atomic subagents (`l3-impl`, `l3-test`, `l3-docs`, and read-only `l3-verifier`/`l3-skeptic`) and records `l3_subagents_count >= 1` in `DONE.json`. **`L4+` is hard-blocked.**

### DRY 5×16 (80-Pair) Native PCP Engine

`scripts/pcp_engine.py` compiles **5 PCP levels** (`pcp/levels/*.md`) × **16 PCP roles** (`pcp/roles/*.md`) *(expanded from the historical 5×8 / 40-pair `v1.4.0` baseline)*:

- **5 PCP Levels:** `l0`, `l1`, `l2`, `l3`, `worker`
- **16 PCP Roles:** `architect`, `blood_worker`, `bounty_hunter`, `builder`, `chief_of_staff`, `coordinator`, `formal_prover`, `ghost_hands_operator`, `integrator`, `mutation_verifier`, `oss_diplomat`, `researcher`, `showrunner`, `skeptic`, `taste_critic`, `verifier`

### 48 Bundled Skills (`skills/*/SKILL.md`)

- **Core Orchestration & Tiers:** `init-org`, `setup-keys`, `upgrade`, `l0`, `l1`, `l2`, `l3`, `chief-of-staff`, `ops-delegate`
- **Planning, Board & Recovery:** `research-plan`, `gh-board`, `gh-portal`, `jev`, `pcp`, `shatter`, `shift-handoff`, `rsi-loop`
- **Computer Use, Native & Adversarial QA:** `ghost_hands`, `blood`, `bloodshot`, `astra-sniper`, `borax-party`, `exorcise`, `peer-reviewer`, `recover-intent`
- **Composable Media & Humanization:** `auto-composer`, `compose-now`, `humanizer`, `hunt-smartscripts`, `podcast`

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
| `l0` | `string` | `see fractalpus.config.json` | Executive coordinator model (**Central Mantle** — run `fractalpus models show`) |
| `l1` | `string` | `see fractalpus.config.json` | Domain lead / shift lead model (**Primary Arms**) |
| `l2` | `string` | `see fractalpus.config.json` | Coordination & execution lead model (**Sub-Branches**) |
| `l3` | `string` | `see fractalpus.config.json` | Mode A scoped `L3` execution & verification lead model |
| `l3_subagent` | `string` | `see fractalpus.config.json` | Default atomic subagent model spawned by `L3` (`L4` leaf) |
| `worker` | `string` | `see fractalpus.config.json` | Default leaf `/swarm` worker model (`L4` leaf) |
| `subagent` | `string` | `see fractalpus.config.json` | Default leaf subagent model (`L4` leaf) |
| `peer_sniper` | `string` | `see fractalpus.config.json` | Cross-harness read-only red-team / audit peer model (`peer_sniper_enabled: false`) |
| `peer_sniper_effort` | `enum` | `"high"` | One of `low`, `medium`, `high`, `xhigh`, `max` |
| `allowed_l0_models` | `string[]` | `see fractalpus.config.json` | Explicit allowlist for `L0` (loaded via `scripts/config_loader.py`) |
| `allowed_child_models` | `string[]` | `see fractalpus.config.json` | Explicit allowlist for `L1`/`L2`/`L3`/`l3_subagent`/`worker`/`subagent` |
| `allowed_peer_sniper_models` | `string[]` | `see fractalpus.config.json` | Explicit allowlist for peer sniper (loaded via `scripts/config_loader.py`) |
| `aliases` | `object` | `{}` | Optional shorthand alias -> canonical model slug map |
| `role_overrides` | `object` | `{}` | Level-agnostic role -> model slug or tier alias map (respecting `banned_models` and `routing.respect_role_overrides`) |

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

### `shift_budgets`

| Key | Default | Description |
| :--- | :--- | :--- |
| `yellow_steps` / `red_steps` | `3500` / `4500` | Trajectory step rubric thresholds |
| `yellow_turns` / `red_turns` | `600` / `800` | Real model turn count thresholds (L1/L2/L3 default) |
| `yellow_context_pct` / `red_context_pct` | `0.75` / `0.85` | Context utilization fraction thresholds |
| `context_window_tokens` | `1000000` | Denominator for context utilization calculation |
| `context_first_when_tokens_present` | `true` | Prioritize token-based context percentage over step/turn heuristics when available |
| `yellow_age_hours` / `red_age_hours` | `8.0` / `12.0` | Shift wall-clock age thresholds |
| `yellow_transcript_mb` / `red_transcript_mb` | `16.0` / `24.0` | Transcript size thresholds |
| `pcp_rotation_compactions` | `2` | Compaction count triggering `[SHIFT_ROTATION_TRIGGER]` |
| `red_compactions` | `3` | Hard red compaction ceiling |
| `max_pcp_chars` | `32768` | Budget for compiled `/pcp` overlay |
| `max_single_pin_chars` / `max_pins_block_chars` | `1600` / `6400` | Caps for pinned breadcrumbs |
| `max_current_chars` | `16384` | Cap for `.ops/CURRENT.md` injected on `SessionStart` |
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
| `chief_of_staff` | `enabled` (`true`), `role` (`"chief_of_staff"`), `default_model_tier` (`"l1"`), `allow_at_levels` (`["L0", "L1", "L2", "L3"]`) |

### Control Plane & Runtime Config Sections (Live in `v5.21.84`)

All six configuration sections below are schema-validated in `fractalpus.config.json` / `fractalpus.config.schema.json` and backed by live bundled modules in `scripts/` (`org_bus_supervisor.py`, `graveyard_graph.py`, `merge_train.py`, `routing_bandit.py`, `rsi_propose.py`, `org_vitals.py`, `ci_router.py`) and native CLI commands (`fractalpus top`, `fractalpus train`, `fractalpus crosscheck`, `fractalpus hands`, `fractalpus gear`, `fractalpus vitals`, `fractalpus watch`).

#### `supervisor`

| Key | Type | Default |
| :--- | :--- | :--- |
| `enabled` | `boolean` | `true` |
| `stall_seconds` | `integer` | `420` |
| `loop_threshold` | `integer` | `3` |
| `max_restarts` | `integer` | `10` |
| `restart_policy` | `string` | `"one_for_one"` |
| `auto_escalate_model` | `boolean` | `true` |

#### `graveyard`

| Key | Type | Default |
| :--- | :--- | :--- |
| `enabled` | `boolean` | `true` |
| `path` | `string` | `".ops/graveyard.jsonl"` |
| `inject_max_scars` | `integer` | `32` |
| `inject_max_chars` | `integer` | `16384` |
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

#### `ghost_hands` (Ghost Hands — Default-ON, Zero-Rust Binary Install)

Ghost Hands is **default-ON** (`ghost_hands.enabled: true`): **Tier-A** runs autonomous hyper-parallel real-browser and native desktop automation in isolated virtual desktops/tab groups, while **Tier-B** auto-pauses per-tab/action for explicit human confirmation on payments, external posts/messages, destructive mutations, or login/MFA/CAPTCHA walls. The native binary (`ghost-hands-cli.exe` / prebuilt binary) downloads automatically during `fractalpus upgrade --from-github` (no local Rust toolchain required). Under the **Hard Privacy Rail**, real desktop/browser captures stay strictly local/private outside git (`.ops/`, `.ops/captures/`, `*.ghost-hands-capture.png`, `*.ghost-hands-capture.mp4` excluded via `.gitignore`).

| Key | Type | Default |
| :--- | :--- | :--- |
| `enabled` | `boolean` | `true` |
| `kill_switch_path` | `string` | `".ops/ghost_hands_kill_switch"` |
| `max_lease_ttl_sec` | `integer` | `3600` |
| `allowed_tiers` | `string[]` | `["L0", "L1", "L2", "L3"]` |
| `hwnd_allowlist` | `string[]` | `[]` |
| `process_allowlist` | `string[]` | `[]` |
| `outcomes_log_path` | `string` | `".ops/ghost_hands_outcomes.jsonl"` |

#### `jev` (Hosted System-1 Reflex API)

`jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`, strictly optional with deterministic offline parity). Configure together with OpenRouter via `fractalpus keys set --both --prompt --whitelist-recommended --verify-live` (see Section 3 and [`JEV-SETUP.md`](guide/JEV-SETUP.md)).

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

Companion hooks bundled in `hooks/` use **1-process-per-phase hook consolidation** to minimize per-turn spawn overhead: `guard_universal_safety.py` (universal safety rails including Ghost Hands fail-closed checks), `session_start.py` (`.ops/CURRENT.md` + mechanical Mega-Epic cold-start continuity), `pcp_recovery_hook.py` (incremental compaction recovery & Mega-Epic continuity), `shift_staleness_guard.py`, `post_tool_use.py`, `tool_output_spooled_filter.py`, and `stop_push_hook.py` (Comms v2 auto-push on `DONE.json` / PR open / unexpected stop).

---

## 9. Presets & One-Command Model Switching

```bash
# List bundled presets
fractalpus preset --list

# Apply a preset to the plugin default config OR a specific repo
fractalpus preset balanced --repo /path/to/your-repo
fractalpus preset frontier-heavy --repo /path/to/your-repo
fractalpus preset budget-fast --repo /path/to/your-repo

# Update specific tiers and/or bans atomically (run `fractalpus models show` or read `fractalpus.config.json` for active slugs)
fractalpus models set \
  --l0 <l0-model-slug> \
  --l1 <l1-model-slug> \
  --l2 <l2-model-slug> \
  --l3 <l3-model-slug> \
  --l3-subagent <subagent-model-slug> \
  --worker <worker-model-slug> \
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

- **Flagship Overview & Research:** [`../README.md`](../README.md) · [`ARCHITECTURE.md`](ARCHITECTURE.md) · [`FRONTIER-RESEARCH.md`](reference/FRONTIER-RESEARCH.md) · [`ORIGIN_AND_PHILOSOPHY.md`](reference/ORIGIN_AND_PHILOSOPHY.md)
- **Wave 20 (`v1.11.0` The Adaptive Organism):** [`EXPERIMENT-SCIENTIST.md`](reference/EXPERIMENT-SCIENTIST.md) · [`ADAPTIVE-TOPOLOGY-ROUTER.md`](guide/ADAPTIVE-TOPOLOGY-ROUTER.md) · [`INVENTION-SYNTHESIZER.md`](reference/INVENTION-SYNTHESIZER.md) · [`BORAX-ZERO-SHELFWARE.md`](guide/BORAX-ZERO-SHELFWARE.md)
- **Wave 17 (`v1.9.0` Control Plane):** [`budget_ledger_and_resilience.md`](reference/budget_ledger_and_resilience.md) · [`repo_graph_and_symbol_guard.md`](reference/repo_graph_and_symbol_guard.md) · [`world_contract_pivot_quorum.md`](reference/world_contract_pivot_quorum.md) · [`cul_element_store_and_bridge.md`](reference/cul_element_store_and_bridge.md) · [`overlays_rollups_and_blind_review.md`](reference/overlays_rollups_and_blind_review.md) · [`active_executable_tablets_j3.md`](archive/research/active_executable_tablets_j3.md) · [`self_host_dogfood_loop.md`](archive/research/self_host_dogfood_loop.md) · [`fractalwire_agent_comms.md`](reference/fractalwire_agent_comms.md)
- **Wave 16 (`v1.8.0` Evolution & Collective IQ):** [`shadow_evolution_f2.md`](archive/research/shadow_evolution_f2.md) · [`federated_swarm_protocol_e2.md`](archive/research/federated_swarm_protocol_e2.md) · [`cul_multi_agent_pool_b2.md`](archive/research/cul_multi_agent_pool_b2.md) · [`blackboard_collective_iq.md`](reference/blackboard_collective_iq.md) · [`boed_scientist_i1.md`](archive/research/boed_scientist_i1.md) · [`topology_arena_l1.md`](archive/research/topology_arena_l1.md) · [`mechanism_index_h1.md`](archive/research/mechanism_index_h1.md) · [`cognitive_profiler_trace_jit.md`](reference/cognitive_profiler_trace_jit.md) · [`alchemy_grid_lost_civilization.md`](archive/research/alchemy_grid_lost_civilization.md) · [`second_order_recursion_k1.md`](archive/research/second_order_recursion_k1.md)

---

## 12. How Downstream Agents Use Fractalpus's Full Power

1. **4-System Yin-Yang Stack:** `Blood S0` (`<5ms` `fractalpus-native`) + `Jev S1` (`jev-1.16.0` 3-outcome `act/escalate/hold` Legible Net & `fractalpus jev-craft`) + `Embedded DeepSeek S2` (`deepseek/deepseek-v4.1-flash-1214` via `fractalpus intel`, SmartScripts `embedded_s2`, `fractalpus compose` Auto-Composer, and `HyperSquadRunner` 100–1,000 parallel micro-minds) + `Frontier L0–L4 Swarm` (`fractalpus bus launch --manifest` & 1-hop `fractalpus bus launch-sniper`).
2. **Ghost Hands (`Ghost Hands v4`):** `fractalpus hands` (`multitab`, `web-rag`, isolated desktop/browser actuation; Tier-A autonomous, Tier-B human confirm, captures gitignored).
3. **Living 23-Tool MCP Server & Day-0 `C5` Arrival Tablets:** `octopus_brain`, `wave_compile`, `octopus_quality`, `epistemic_tablets`, and `astra_sniper`.
4. **Shift-Left Quality, Speculative Coding Races & Media:** `fractalpus verify-falsify`, `fractalpus bon-mav race`, `fractalpus humanizer` (investigative zero-slop narrative), and `fractalpus podcast` (dual-voice zero-slop EBU R128 Kokoro audio).

---

## 13. Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| `fractalpus: command not found` | Editable install skipped or `Scripts/` not on `PATH` | Run `pip install -e .` or use `python -m fractalpus.cli <cmd>` |
| Symlink permission error on Windows | Developer Mode / admin symlink privilege disabled | Run `fractalpus install --mode copy --force` |
| Topology hook blocks `edit_file` / `write_file` | You are operating at `L0`/`L1` (or `L2` under `strict` mode) outside `allowed_coordinator_edit_globs` | Fan out downward via `fractalpus bus launch-one --level <L1\|L2\|L3> ...`, or override `topology.*` in `.ops/fractalpus.json` |
| `models set` rejects a model slug | Matches `banned_models.universal_substrings` or `child_only_substrings` | Run `fractalpus models show` to inspect active bans and allowlists |
| Repo override seems ignored | Wrong file name or JSON syntax error | Confirm path is `<repo>/.ops/fractalpus.json` and run `fractalpus doctor --repo <repo>` |
| `gh` CLI warning in `doctor` | GitHub CLI missing or unauthenticated | Install `gh` and run `gh auth login`, or set `github.enforce_issue_binding: false` if offline |
| Hook timeout or `python` missing | macOS/Linux environment only has `python3` | Default `hooks.json` falls back to `python3` automatically; ensure `python3 >= 3.10` is in `PATH` |

<!-- FRACTALPUS:AUTOGEN:SKILL_MANIFEST:START -->
Auto-discovered **48** bundled skills from `skills/*/SKILL.md`:

| Skill | Spec | Description |
| :--- | :--- | :--- |
| `ambitionmaxx` | [`skills/ambitionmaxx/SKILL.md`](../skills/ambitionmaxx/SKILL.md) | Crush sandbagging, push frontier ambition, and verify results live. (Fractalpus) |
| `anti-monkey-paw` | [`skills/anti-monkey-paw/SKILL.md`](../skills/anti-monkey-paw/SKILL.md) | Red-team code for fake tests, silent fallbacks, and side effects. (Fractalpus) |
| `astra-sniper` | [`skills/astra-sniper/SKILL.md`](../skills/astra-sniper/SKILL.md) | Dispatch scoped cross-harness peer sniper missions (models.peer_sniper) via. Codex CLI (scripts/invoke_astra_portable.py) for PR red-teamin… |
| `blood` | [`skills/blood/SKILL.md`](../skills/blood/SKILL.md) | Write, test and ship Blood code, or work on the Blood compiler. Use when a task touches `.blood` files, a `package.blood` or `workspace.blo… |
| `borax-party` | [`skills/borax-party/SKILL.md`](../skills/borax-party/SKILL.md) | Run Fractalpus anti-slop Borax Hunts, Prior-Art Pyramid ascension. Fast honest falsification rituals, and Swarm Cup culture in any project.… |
| `brainstorm` | [`skills/brainstorm/SKILL.md`](../skills/brainstorm/SKILL.md) | Divergent Box A+Z brainstorming swarm grounded in an emergent repo interview. 5 parallel scout lenses, adversarial falsification, and 1-tap… |
| `chief-of-staff` | [`skills/chief-of-staff/SKILL.md`](../skills/chief-of-staff/SKILL.md) | DRY chief_of_staff charter (L0–L3). Ops setup, gh dumps, board sync, worktrees, briefs, PR prep, exit-code receipts. (Fractalpus) |
| `claude-sniper` | [`skills/claude-sniper/SKILL.md`](../skills/claude-sniper/SKILL.md) | Opt-in headless `claude -p` cross-family PR reviewer and optional parallel worktree challenger powered by your local Claude Code CLI. (Frac… |
| `depot-contribute` | [`skills/depot-contribute/SKILL.md`](../skills/depot-contribute/SKILL.md) | Prepare consent-gated SmartScript contributions with full diff review. (Fractalpus) |
| `exorcise` | [`skills/exorcise/SKILL.md`](../skills/exorcise/SKILL.md) | Purge outdated cruft while protecting real safety invariants. (Fractalpus) |
| `feedback` | [`skills/feedback/SKILL.md`](../skills/feedback/SKILL.md) | Draft redacted feedback locally and publish only with consent. (Fractalpus) |
| `fractalpus` | [`skills/fractalpus/SKILL.md`](../skills/fractalpus/SKILL.md) | Start a pinned project lead to plan, run parallel teams, and build. (Fractalpus) |
| `fractalpus-feedback` | [`skills/fractalpus-feedback/SKILL.md`](../skills/fractalpus-feedback/SKILL.md) | Run an adaptive project-context feedback interview. Gather read-only evidence via the downstream-feedback SmartScript, redact sensitive dat… |
| `gh-board` | [`skills/gh-board/SKILL.md`](../skills/gh-board/SKILL.md) | GitHub Epics, native Sub-Issues, labels (level:L0..L3). And ticket transitions via fractalpus board. (Fractalpus) |
| `gh-portal` | [`skills/gh-portal/SKILL.md`](../skills/gh-portal/SKILL.md) | Composable 3-gear GitHub Issues & Mega-Epics organ (Blood S0 scrubber/validator. + Jev 1.16 S1 dedup/atomicity + DeepSeek V4.1-1214 S2 plan… |
| `ghost-hands` | [`skills/ghost-hands/SKILL.md`](../skills/ghost-hands/SKILL.md) | Automate desktop apps and private browsers with safety pauses. (Fractalpus) |
| `guide` | [`skills/guide/SKILL.md`](../skills/guide/SKILL.md) | Inspect your repo and recommend the best next workflow. (Fractalpus) |
| `humanizer` | [`skills/humanizer/SKILL.md`](../skills/humanizer/SKILL.md) | Translate dense engineering jargon into plain human language. Extensible metaphors (kitchen, pit_crew, organism), and two-host dialogue via… |
| `init-org` | [`skills/init-org/SKILL.md`](../skills/init-org/SKILL.md) | Set up Fractalpus in any repository with a quick repo-grounded 3-question. Interview and non-interactive initialization for autonomy profil… |
| `jev` | [`skills/jev/SKILL.md`](../skills/jev/SKILL.md) | Build, lint, and optimize Jev 1.16.0 LTSafe System-One packs (noul, choice. Score, box) with calibrated probabilities, multimodal images, a… |
| `l0` | [`skills/l0/SKILL.md`](../skills/l0/SKILL.md) | Executive Orchestrator (L0) for the strict 4-tier L0 -> L1 -> L2 -> Top-Level. Mode A L3 -> Native [swarm](slashCommand;swarm) Atomic Worke… |
| `l1` | [`skills/l1/SKILL.md`](../skills/l1/SKILL.md) | Domain Coordinator (L1) in the strict 4-tier L0 -> L1 -> L2 -> Top-Level Mode A. L3 -> Native [swarm](slashCommand;swarm) Atomic Workers &… |
| `l2` | [`skills/l2/SKILL.md`](../skills/l2/SKILL.md) | Focused Execution Lead (L2) in the strict 4-tier L0 -> L1 -> L2 -> Top-Level. Mode A L3 -> Native [swarm](slashCommand;swarm) Atomic Worker… |
| `l3` | [`skills/l3/SKILL.md`](../skills/l3/SKILL.md) | Scoped Execution Lead (L3. Deepest tier) in the strict 4-tier L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native [swarm](slashCommand;swarm) A… |
| `mega-plan` | [`skills/mega-plan/SKILL.md`](../skills/mega-plan/SKILL.md) | Ultra-planning swarm with an emergent repo interview. Parallel read-only scouts, cross-family skeptic falsification, and a frozen strictly… |
| `megaswarm` | [`skills/megaswarm/SKILL.md`](../skills/megaswarm/SKILL.md) | Unleash unbounded parallel worktrees and stream-merge green PRs. (Fractalpus) |
| `model-gearing` | [`skills/model-gearing/SKILL.md`](../skills/model-gearing/SKILL.md) | Interactively configure Fractalpus model tiers, automatic gear shifting. Gear envelopes, and banned-model safety rules with easy 1-tap pres… |
| `ops-delegate` | [`skills/ops-delegate/SKILL.md`](../skills/ops-delegate/SKILL.md) | Razor-thin coordinator delegation offloading bulk/mechanical ops, board sync. Dumps, briefs, and PR prep to chief_of_staff. (Fractalpus) |
| `pcp` | [`skills/pcp/SKILL.md`](../skills/pcp/SKILL.md) | Human-facing /pcp Post-Compaction Prompt armer & drawer (inline text. @prompt:<Name> anchors, bare /pcp manage drawer with compactions_surv… |
| `peer-reviewer` | [`skills/peer-reviewer/SKILL.md`](../skills/peer-reviewer/SKILL.md) | Run unified cross-harness peer reviews (fractalpus peer-review /. Scripts/peer_reviewer.py) using claude-code or codex with 1-pass-per-PR c… |
| `plan` | [`skills/plan/SKILL.md`](../skills/plan/SKILL.md) | Brainstorm ideas, recover intent, or build a GitHub roadmap. (Fractalpus) |
| `podcast` | [`skills/podcast/SKILL.md`](../skills/podcast/SKILL.md) | Turn any repo, git history, or topic into a multi-host podcast. (Fractalpus) |
| `pp` | [`skills/pp/SKILL.md`](../skills/pp/SKILL.md) | Prepare & save reusable prompts to the Prompt Vault (@prompt:<Name>) with. Antigravity-native auto-invoke links, optional natural-language… |
| `prompts` | [`skills/prompts/SKILL.md`](../skills/prompts/SKILL.md) | Save reusable @prompt templates and sticky shift reminders. (Fractalpus) |
| `recover-intent` | [`skills/recover-intent/SKILL.md`](../skills/recover-intent/SKILL.md) | Harvest repo-scoped prompt history and compare it against live code to recover. Original project goals, gaps, and repeated friction points… |
| `research-plan` | [`skills/research-plan/SKILL.md`](../skills/research-plan/SKILL.md) | 2-Phase Cheap-Scout to Falsifiable-Plan protocol. Parallel read-only scouts, Prior-Art + graveyard recall, frozen plan.md contracts, ColMAD… |
| `rsi-loop` | [`skills/rsi-loop/SKILL.md`](../skills/rsi-loop/SKILL.md) | Closed-loop operational RSI across waves/shifts. Observe MAST-tagged friction, Diagnose (Programs vs Intelligence), Patch with Reason+Expir… |
| `setup` | [`skills/setup/SKILL.md`](../skills/setup/SKILL.md) | Configure this repo, API keys, model presets, and gear limits. (Fractalpus) |
| `setup-keys` | [`skills/setup-keys/SKILL.md`](../skills/setup-keys/SKILL.md) | Configure OpenRouter and Jev API keys securely without echoing secrets to your. Terminal, shell history, or git. (Fractalpus) |
| `shatter` | [`skills/shatter/SKILL.md`](../skills/shatter/SKILL.md) | Autonomic-first AST-disjoint wave shattering over fractalpus.bus.shatter and. Wave_compiler. PreInvocation and bus launch shatter automatic… |
| `shift-handoff` | [`skills/shift-handoff/SKILL.md`](../skills/shift-handoff/SKILL.md) | Detect shift staleness (shift_budgets) and run lossless Shift N -> Parent ->. Shift N+1 rotations with SHIFT_HANDOFF.md/json. (Fractalpus) |
| `ship` | [`skills/ship/SKILL.md`](../skills/ship/SKILL.md) | Emergent end-to-end delivery accelerator that adapts verification depth to the. Diff semantic risk profile via emergent_interview and ask_q… |
| `smartscripts` | [`skills/smartscripts/SKILL.md`](../skills/smartscripts/SKILL.md) | Record, compile, shadow-verify, inspect. And run fast reusable workflows backed by SmartScripts v2 (smartscript.v2). (Fractalpus) |
| `status` | [`skills/status/SKILL.md`](../skills/status/SKILL.md) | Check overall health, active work, open PRs, blockers, background daemons. And disk or worktree hygiene in one plain-English summary. (Frac… |
| `submit-feedback` | [`skills/submit-feedback/SKILL.md`](../skills/submit-feedback/SKILL.md) | Verify a reviewed .ops/feedback/ draft is cleanly redacted and. Only after explicit verbatim typed consent, submit it publicly to josh-p-de… |
| `swarm-status` | [`skills/swarm-status/SKILL.md`](../skills/swarm-status/SKILL.md) | Check live swarm health, open PRs, blockers, and disk status. (Fractalpus) |
| `update` | [`skills/update/SKILL.md`](../skills/update/SKILL.md) | Update to the latest release, repair installs, and run doctor. (Fractalpus) |
| `upgrade` | [`skills/upgrade/SKILL.md`](../skills/upgrade/SKILL.md) | Check your installed Fractalpus version, upgrade cleanly to the latest release. Fix broken multi-Python or stale MCP installs, and verify d… |
<!-- FRACTALPUS:AUTOGEN:SKILL_MANIFEST:END -->
