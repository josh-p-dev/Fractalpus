<p align="center">
  <img src="assets/fractalpus-hero.jpg" alt="FRACTALPUS — Octopus fractalis agenticus" width="440" />
</p>

<p align="center">
  <img src="assets/logo.svg" alt="Fractalpus Logo" width="84" height="84" />
</p>

<h1 align="center">FRACTALPUS</h1>

<p align="center">
  <em>Octopus fractalis agenticus</em><br/>
  <strong>Portable, config-driven multi-level agent organization OS for any repository.</strong><br/>
  <strong>L0 Central Mantle</strong> &rarr; <strong>L1 Primary Arms</strong> &rarr; <strong>L2 Fractal Sub-Branches</strong> &rarr; <strong>Leaf Workers</strong><br/>
  DRY Post-Compaction Prompts &middot; GitHub Epics &amp; Sub-Issues &middot; Lossless Shift Handoffs &middot; Cross-Harness Peer Red-Teaming
</p>

<p align="center">
  <a href="#license"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-8b5cf6.svg" /></a>
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-22d3ee.svg" />
  <img alt="Zero Dependencies" src="https://img.shields.io/badge/dependencies-zero-34d399.svg" />
  <a href="llms.txt"><img alt="Agent-Native: llms.txt" src="https://img.shields.io/badge/agent--native-llms.txt-c084fc.svg" /></a>
</p>

> **For AI Agents:** Start by reading [`llms.txt`](llms.txt) for a compact, machine-friendly install, configuration, and topology contract — or [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) for the complete schema and cross-OS reference.

---

## Why Fractalpus?

Single-chat AI coding sessions rot silently: context compacts, original intent drifts, strategic thinking collapses into micro-edits, and everything tangles inside one crowded window.

**Fractalpus** evolves your agent workflow like an *Octopus fractalis agenticus* — distributed intelligence flowing down recursive neural arms from one sovereign **L0 Central Mantle**, keeping every level crisp, isolated, and compaction-proof with **one single config file**:

- **One Config to Rule Every Tier:** Swap models, ban lists, topology limits, shift budgets, or worktree roots in `fractalpus.config.json` (or override per user/repo) and every launcher, hook, and post-compaction prompt updates automatically.
- **GitHub Issues as Shared Memory:** Epics, native Sub-Issues, status labels, and PR-to-Issue gates (`scripts/gh_board.py`) let **10–50 parallel agents** self-direct cleanly without stepping on each other.
- **Real Independent Conversations, Not Flat Tabs:** `scripts/org_bus.py` spawns isolated `L0 -> L1 -> L2` conversations with dedicated `/swarm` boards and zero-token OS watchers (`org_bus.py watch`).
- **Mechanical Topology Enforcement:** `hooks/fractal_topology_guard.py` guarantees coordinators orchestrate instead of micromanaging source files, and that every level knows *how* and *why* to fan out.
- **Compaction-Proof Roles (`/pcp`):** Composable Base + Level + Role + Project overlays re-inject automatically after `CHECKPOINT` compactions and trigger lossless shift rotations before context rot degrades quality.
- **Cross-Harness Peer Verification:** Pair your primary orchestrator with an independent read-only peer sniper (`scripts/invoke_astra_portable.py`) for 1-pass adversarial PR red-teams and eval audits.
- **Zero Dependencies:** Pure Python 3.10+ stdlib across scripts, hooks, and CLI. Works on Windows, macOS, and Linux.

---

## Fractal Architecture

<p align="center">
  <img src="assets/fractal-topology-animated.svg" alt="Fractalpus Animated Fractal Fan-Out Topology" width="100%" />
</p>

Every level fans out cleanly through its own neural channel:

| Tier | Anatomy | Mechanism (`topology.fanout_law`) | Role & Scope |
| :--- | :--- | :--- | :--- |
| **L0** | **Central Mantle** | `org_bus:L1` | Executive orchestrator & maintainer interface (`models.l0`). Strategy, wave planning, routing — **no direct code edits**. |
| **L1** | **Primary Arms** | `org_bus:L2` | Independent domain & shift leads (`models.l1`, `/swarm`). Decompose waves into independent L2 conversations (`max_parallel_l1: 8`). |
| **L2** | **Fractal Sub-Branches** | `swarm:worker` | Focused execution & deep recon leads (`models.l2`, `/swarm`). Own builds, tests, PRs, and `DONE.json` gates (`max_parallel_l2_per_l1: 6`). |
| **Leaves** | **Sucker Tips / Workers** | `workspace:"inherit"` | Parallel `@builder`, `@skeptic`, `@researcher`, and leaf subagents (`models.worker`, `max_workers_per_l2: 5`). |

### Mechanical Guard (`hooks/fractal_topology_guard.py`)

Configured in `fractalpus.config.json` under `topology`, `hooks/fractal_topology_guard.py` hooks both `PreInvocation` and `PreToolUse` (`edit_file`, `write_file`, `replace_file_content`, `multi_replace_file_content`, `write_to_file`, `swarm`, plus cross-harness aliases):

- Blocks direct source edits at levels listed in `forbid_direct_code_edits_at` (default `["L0", "L1"]`).
- Allows orchestration metadata matching `allowed_coordinator_edit_globs` (`.ops/**`, `**/SHIFT_HANDOFF.*`, `**/deliverable.md`, `**/DONE.json`, `**/*_brief.md`).
- Keeps `swarm` coordination actions (`status`, `kill`, `model`, `title`) open while guiding downward fan-out through `org_bus.py`.

---

## GitHub Issues: Shared Memory & Coordination Backbone

Chat histories are ephemeral; **GitHub Issues are Fractalpus's persistent shared memory.** By pairing Epics, native Sub-Issues, atomic status labels, and PR-to-Issue gates (`scripts/gh_board.py`), **10–50 parallel agents** can self-direct across shifts without colliding, duplicating work, or losing context:

```text
Epic (#E)  ──▶  Native Sub-Issue (#T)  ──▶  L1 Shift  ──▶  L2 Shift  ──▶  PR  ──▶  Merged-SHA Close
```

```bash
# 1. Stamp Jira-style labels once per repo
python -B scripts/gh_board.py bootstrap --repo owner/name

# 2. Orient on live Epics, queues, and active tickets
python -B scripts/gh_board.py board --repo owner/name

# 3. Create a wave Sub-Issue linked natively under Epic <N>
python -B scripts/gh_board.py create --repo owner/name --title "Build feature X" --epic <N>

# 4. Claim & open PR (enforced by org_bus.py / DONE.json gates)
python -B scripts/gh_board.py transition --repo owner/name --issue <M> --status in-progress
python -B scripts/gh_board.py transition --repo owner/name --issue <M> --status in-review --comment "PR #<PR> (<head-SHA>)"

# 5. Close with exact merged SHA receipt
python -B scripts/gh_board.py close --repo owner/name --issue <M> --comment "Merged in #<PR> (<main-SHA>)"
```

---

## Lossless Shift Relay & `/pcp` Compaction Recovery

<p align="center">
  <img src="assets/shift-relay-animated.svg" alt="Fractalpus Animated Lossless Shift Relay and PCP Compaction Recovery" width="100%" />
</p>

Long missions never die to context rot — they **pass the baton**:

1. **`CHECKPOINT #1`:** `hooks/pcp_recovery_hook.py` automatically restores the compiled DRY PCP (`Base + Level + Role + Project + Pins`).
2. **`CHECKPOINT #2+` (`pcp_rotation_compactions`):** Emits `[SHIFT_ROTATION_TRIGGER]` so Shift N rotates cleanly at a safe boundary.
3. **5-Step Handshake:** Shift N writes `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` (validated via `org_bus.py validate --kind handoff`) &rarr; Parent audits verbatim intent &amp; receipts &rarr; Parent spawns Shift N+1 (`org_bus.py launch-one`) &rarr; Shift N+1 runs cold-start verification &amp; sends `[HANDOFF_ACK]` &rarr; Parent archives Shift N (`org_bus.py retire --archive`).

---

## 30-Second Quick Start

### 1. Install

```bash
git clone https://github.com/josh-p-dev/Fractalpus.git
cd Fractalpus
pip install -e .          # optional: installs the `fractalpus` CLI (zero deps)
fractalpus install        # links into your Antigravity plugins dir
```

*(Prefer copy mode on Windows without symlink rights? Run `fractalpus install --mode copy --force`. Manual install or cross-OS details live in [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md).)*

### 2. Initialize Any Repository

```bash
fractalpus init /path/to/your-repo
```

Pass `--codex-hooks` to stamp portable `.codex/` hooks, or `--preset frontier-heavy` to apply a preset immediately. Or open the repo in your harness and run `/init-org`. That stamps:

| File | Purpose |
| :--- | :--- |
| `AGENTS.md` | Lean `< 1,000`-token Layer-2 project cartridge (with Cross-Harness Org Kernel) |
| `.ops/fractalpus.json` | Per-repo config overrides (inherits everything else from plugin defaults) |
| `.ops/MISSION.json` | Mechanical mission authority gate (`status`, `scope_repo`, `superseded_by`) |
| `.ops/CURRENT.md` | Compact live status board auto-injected on `SessionStart` |
| `.ops/pcp/project.md` | Project-specific post-compaction overlay composed automatically by `/pcp` |
| `.codex/` *(optional)* | Portable cross-harness hooks bridge (`hooks.json`, `run_hook.py`, zero hardcoded paths) |

### 3. Verify Your Setup

```bash
fractalpus doctor --repo /path/to/your-repo
```

Validates `fractalpus.config.json`, optional `.ops/fractalpus.json`, `git`, `gh` CLI, `hooks.json`, core runtime scripts, and repo `.ops/` state.

---

## Single-File Configuration

Every script, hook, launcher, and prompt template reads from `scripts/config_loader.py` using a 4-layer merge (lowest &rarr; highest priority):

1. **Plugin defaults:** `fractalpus.config.json`
2. **User overrides:** User config file *(optional)*
3. **Repo overrides:** `<repo>/.ops/fractalpus.json` *(legacy `.ops/ORG_CONFIG.json` also supported)*
4. **Environment overrides:** `FRACTALPUS_*` env vars

### Swap Model Tiers in One Command

```bash
# Set individual tiers atomically
fractalpus models set \
  --l0 gemini-4-neon-high \
  --l1 gemini-4-neon-medium \
  --l2 gemini-helium-high \
  --worker gemini-helium-medium

# Inspect effective tiers and active bans
fractalpus models show --repo /path/to/your-repo

# Or apply a curated preset to a repo
fractalpus preset balanced --repo /path/to/your-repo
```

### Example `fractalpus.config.json`

```json
{
  "$schema": "./fractalpus.config.schema.json",
  "schema_version": "1.0",
  "org_name": "Fractalpus",
  "models": {
    "l0": "gemini-4-neon-high",
    "l1": "gemini-4-neon-medium",
    "l2": "gemini-helium-high",
    "worker": "gemini-helium-medium",
    "subagent": "gemini-helium-medium",
    "peer_sniper": "gpt-6.3-astra",
    "peer_sniper_effort": "high",
    "allowed_l0_models": ["gemini-4-neon-high"],
    "allowed_child_models": [
      "gemini-4-neon-medium",
      "gemini-4-neon-low",
      "gemini-helium-high",
      "gemini-helium-medium",
      "gemini-helium-low"
    ],
    "allowed_peer_sniper_models": ["gpt-6.3-astra"],
    "aliases": {}
  },
  "banned_models": {
    "universal_substrings": ["carbon", "neon-xhigh", "flash_lite", "flash-lite", "claude", "anthropic", "opus", "sonnet", "haiku"],
    "child_only_substrings": ["neon-high"]
  },
  "shift_budgets": {
    "yellow_steps": 160,
    "red_steps": 280,
    "yellow_age_hours": 4.0,
    "red_age_hours": 8.0,
    "yellow_transcript_mb": 4.0,
    "red_transcript_mb": 10.0,
    "pcp_rotation_compactions": 2,
    "red_compactions": 4,
    "max_pcp_chars": 8192,
    "max_single_pin_chars": 400,
    "max_pins_block_chars": 1600,
    "max_current_chars": 4096
  },
  "paths": {
    "worktree_root": "",
    "ops_runtime_dir": "",
    "current_state_path": ".ops/CURRENT.md",
    "shifts_dir": ""
  },
  "interactive_defaults": {
    "level": "l0",
    "role": "coordinator"
  },
  "github": {
    "repo": "",
    "enforce_issue_binding": true,
    "require_sub_issues_per_wave": true,
    "labels": {},
    "peer_swarms": []
  },
  "safety_rails": {
    "forbidden_path_patterns": [],
    "max_staged_blob_mb": 50,
    "block_force_push": true,
    "block_no_verify": true,
    "block_direct_main_push": true,
    "block_rm_rf_worktree": true,
    "block_kill_by_name": true
  },
  "topology": {
    "fanout_law": {
      "L0": "org_bus:L1",
      "L1": "org_bus:L2",
      "L2": "swarm:worker"
    },
    "enforce_topology_hook": true,
    "forbid_direct_code_edits_at": ["L0", "L1"],
    "allowed_coordinator_edit_globs": [".ops/**", "**/SHIFT_HANDOFF.*", "**/deliverable.md", "**/DONE.json", "**/*_brief.md"],
    "max_parallel_l1": 8,
    "max_parallel_l2_per_l1": 6,
    "max_workers_per_l2": 5
  },
  "antigravity_project_id": ""
}
```

### Minimal Per-Repo Override (`.ops/fractalpus.json`)

Only specify the keys you want to override — everything else inherits from your plugin defaults:

```json
{
  "org_name": "MyProject",
  "models": {
    "l1": "gemini-helium-high"
  },
  "topology": {
    "max_parallel_l2_per_l1": 4
  },
  "github": {
    "repo": "your-org/your-repo",
    "enforce_issue_binding": true,
    "require_sub_issues_per_wave": true
  }
}
```

---

## CLI Reference

Run via `fractalpus <command>` (after `pip install -e .`) or `python -B scripts/fractalpus_cli.py <command>`.

| Command | Key Flags | Description |
| :--- | :--- | :--- |
| `fractalpus install` | `--target <dir>`, `--mode symlink\|copy`, `--force` | Link or copy Fractalpus into your Antigravity plugins directory |
| `fractalpus init <repo_dir>` | `--project <name>`, `--mission <text>`, `--preset <name>`, `--codex-hooks`, `--force` | Stamp `.ops/`, `AGENTS.md`, and optional `.codex/` hooks into any repo |
| `fractalpus models show` | `--repo <dir>`, `--config <path>`, `--json` | Display effective model tiers and active bans |
| `fractalpus models set` | `--l0`, `--l1`, `--l2`, `--worker`, `--subagent`, `--peer-sniper`, `--ban`, `--clear-bans`, `--repo`, `--config` | Atomically update model tiers and/or banned model substrings |
| `fractalpus preset [name]` | `--list`, `--repo <dir>`, `--config <path>` | List or apply a preset config from `examples/` |
| `fractalpus doctor` | `--repo <dir>`, `--json` | Validate configs, `git`, `gh`, `hooks.json`, core scripts, and `.ops/` state |

---

## Preset Gallery (`examples/`)

| Preset | File | Tiering Philosophy | Shift Pace |
| :--- | :--- | :--- | :--- |
| **Balanced** *(default)* | [`examples/preset-balanced.json`](examples/preset-balanced.json) | Strong `L0`, mid-tier `L1`, fast high-reasoning `L2`, economical workers | 160 / 280 steps |
| **Frontier-Heavy** | [`examples/preset-frontier-heavy.json`](examples/preset-frontier-heavy.json) | Maximum reasoning across `L0`/`L1`/`L2` for architecture, proofs, or security audits | 120 / 220 steps |
| **Budget-Fast** | [`examples/preset-budget-fast.json`](examples/preset-budget-fast.json) | Low-cost, high-throughput tiering for refactors, migrations, and rapid iteration | 200 / 340 steps |

Apply any preset with `fractalpus preset <name>` (or pass `--repo <dir>` to write to `.ops/fractalpus.json`). List available presets anytime with `fractalpus preset --list`.

---

## Slash Commands

| Command | Role / Purpose |
| :--- | :--- |
| `/init-org` | Stamp the Layer-2 project cartridge (`AGENTS.md`, `.ops/`, `.codex/`) into any repository |
| `/l0` | Executive Orchestrator & maintainer interface (`models.l0`, Central Mantle) |
| `/l1` | Domain Coordinator / Shift Lead (`models.l1`, Primary Arm; fans out via `org_bus:L2`) |
| `/l2` | Focused Execution / Deep Recon Lead (`models.l2`, Sub-Branch; intra-L2 `/swarm` workers, `DONE.json`) |
| `/pcp` | DRY Role + LevelN Post-Compaction Prompt engine (`init` / `pin` / `render` / `inspect`) |
| `/gh-board` | Jira-style GitHub Epics, native Sub-Issues, status labels & multi-swarm tracking |
| `/shift-handoff` | Green/Yellow/Red staleness rubric + lossless `SHIFT_HANDOFF.md`/`.json` + 5-step handshake |
| `/astra-sniper` | Scoped 1-pass cross-harness peer red-team, eval audit & multimodal judge (`models.peer_sniper`) |
| `/borax-party` | Anti-slop Borax hunts, Prior-Art Pyramid ascension, and celebratory Swarm Cup culture |

---

## Repository Structure

```text
Fractalpus/
├── fractalpus.config.json          # Single-source default config (incl. topology block)
├── fractalpus.config.schema.json   # JSON Schema (Draft 2020-12) for validation
├── llms.txt                        # Compact agent-native manifest (read this first!)
├── plugin.json                     # Plugin manifest
├── hooks.json                      # Lifecycle hooks (SessionStart, PreInvocation, PreToolUse)
├── pyproject.toml                  # Zero-dep Python >= 3.10 package (`fractalpus` CLI)
├── assets/
│   ├── fractalpus-hero.jpg         # Official Octopus fractalis agenticus hero artwork (1152×1712)
│   ├── logo.svg                    # Bioluminescent violet-cyan fractal octopus emblem
│   ├── fractal-topology-animated.svg  # Pure-CSS animated L0->L1->L2->Worker neural cascade
│   └── shift-relay-animated.svg    # Pure-CSS animated Shift N->Parent->N+1 & /pcp diagram
├── docs/
│   └── AGENT-SETUP.md              # Full agent setup, schema reference & troubleshooting
├── examples/                       # Drop-in config presets (balanced, frontier-heavy, budget-fast)
├── rules/AGENTS.md                 # Universal Layer-1 org constitution
├── pcp/                            # Composable DRY Post-Compaction Prompt layers
│   ├── base.md
│   ├── levels/{l0,l1,l2,worker}.md
│   └── roles/{builder,coordinator,researcher,skeptic}.md
├── skills/                         # Invocable slash-command skills
├── hooks/                          # Session start, PCP recovery, staleness, safety & topology guard
├── scripts/                        # config_loader, org_bus, gh_board, pcp_engine, cli, sniper
├── templates/                      # Portable repo cartridge & cross-harness hook templates
└── tests/                          # Config propagation, topology guard, CLI & hygiene tests
```

---

## Core Engineering Laws

- **Honesty Ladder:** Never conflate *Intended*, *Implemented*, *Unit-Verified*, *Integrated*, *Live-Run*, *Experientially Evaluated*, and *Maintainer-Accepted*.
- **Anti-Monkey-Paw:** Optimize for real human outcomes, never hollow `EXIT=0` checks or toy fixtures.
- **Zero LLM Polling Loops:** Park turns reactively with `org_bus.py watch` or `swarm_wait`.
- **Safe Shift Rotation:** Automatic compaction recovery + staleness guards rotate cleanly to Shift N+1 with verbatim intent and unsanitized tensions.
- **Clean Git Hygiene:** Feature branches &rarr; real PRs &rarr; merge &rarr; fast-forward `main`. No force-pushes, no `--no-verify`, exact numeric PID kills only.

---

## License

MIT — see [`LICENSE`](LICENSE).
