<p align="center">
  <img src="assets/logo.svg" alt="Fractalpus Logo" width="96" height="96" />
</p>

<h1 align="center">Fractalpus</h1>

<p align="center">
  <strong>Portable, config-driven multi-level agent organization OS for any repository.</strong><br/>
  L0 &rarr; L1 &rarr; L2 fractal <code>/swarm</code> conversations &middot; DRY Post-Compaction Prompts &middot; GitHub Epics &amp; Sub-Issues &middot; Lossless Shift Handoffs &middot; Cross-Harness Peer Red-Teaming
</p>

<p align="center">
  <a href="#license"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue.svg" /></a>
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776AB.svg" />
  <img alt="Zero Dependencies" src="https://img.shields.io/badge/dependencies-zero-brightgreen.svg" />
</p>

---

## Why Fractalpus?

Single-chat AI coding sessions hit context rot, lose original intent after compaction, and blur strategic planning with low-level file edits. **Fractalpus** turns any repository into a self-organizing, shift-rotating engineering org — with **one single config file** controlling every model tier, ban list, shift budget, and safety rail.

- **One Config to Rule Every Tier:** Swap models, bans, shift budgets, or worktree roots in `fractalpus.config.json` (or override per user/repo) and every launcher, hook, and post-compaction prompt updates automatically.
- **Real Independent Conversations, Not Flat Tabs:** `scripts/org_bus.py` spawns full `L0 -> L1 -> L2` conversations with isolated context windows, `/swarm` boards, and zero-token OS watchers (`org_bus.py watch`).
- **Compaction-Proof Roles (`/pcp`):** Composable Base + Level + Role + Project overlays re-inject automatically after `CHECKPOINT` compactions and trigger clean shift rotations before context rot degrades quality.
- **Cross-Harness Peer Verification:** Pair your primary orchestrator with an independent read-only peer sniper (`scripts/invoke_astra_portable.py`) for 1-pass adversarial PR red-teams and eval audits.
- **Zero Dependencies:** Pure Python 3.10+ stdlib across scripts, hooks, and CLI. Works on Windows, macOS, and Linux.

---

## Architecture (`L0 -> L1 -> L2 -> Intra-L2 Workers`)

By default, every level fans out to **independent top-level conversations** via `scripts/org_bus.py` so context stays isolated and clean:

- **L0** spawns top-level **L1** `/swarm` conversations via `org_bus.py`.
- **L1** spawns top-level **L2** `/swarm` conversations via `org_bus.py` **by default** for parallel workstreams.
- **L2** spawns intra-L2 `/swarm` workers (`workspace:"inherit"`).
- Intra-L1 `/swarm` workers are **exception-only** for trivial `<2`-min helpers — never the default for parallel L1 workstreams.

```mermaid
flowchart TD
    F["Human Maintainer"] --> L0["L0 Executive Orchestrator<br/>(models.l0)"]
    L0 -- "org_bus.py" --> L1A["L1 Domain Lead A<br/>(models.l1, /swarm)"]
    L0 -- "org_bus.py" --> L1B["L1 Domain Lead B<br/>(models.l1, /swarm)"]
    L0 -. "1-pass read-only audit" .-> SNIPER["Cross-Harness Peer Sniper<br/>(models.peer_sniper)"]
    L1A -- "org_bus.py (default)" --> L2A["L2 Deep Execution / Recon<br/>(models.l2, /swarm)"]
    L1A -- "org_bus.py (default)" --> L2B["L2 Focused Builder<br/>(models.l2, /swarm)"]
    L1B -- "org_bus.py (default)" --> L2C["L2 Focused Execution<br/>(models.l2, /swarm)"]
    L2A --> WA1["Intra-L2 Worker: @builder<br/>(models.worker)"]
    L2A --> WA2["Intra-L2 Worker: @skeptic<br/>(models.worker)"]
    L2C --> WB1["Intra-L2 Worker: @researcher<br/>(models.worker)"]
    L2B --> SA["Leaf Subagent<br/>(models.subagent)"]
```

```text
                        [ Maintainer ]
                              |
                    ( L0: models.l0 )  <- - ->  [ Peer Sniper: models.peer_sniper ]
                       /           \              (org_bus.py)
            ( L1: models.l1 )   ( L1: models.l1 )
               /         \              |          (org_bus.py — default)
     ( L2: models.l2 ) ( L2 )   ( L2: models.l2 )
         /       \                   |             (intra-L2 /swarm workers)
    @builder  @skeptic          @researcher
```

---

## 30-Second Quick Start

### 1. Install

```bash
git clone https://github.com/josh-p-dev/Fractalpus.git
cd Fractalpus
pip install -e .          # optional: installs the `fractalpus` CLI (zero deps)
fractalpus install        # links into your local Antigravity plugins dir
```

*(Prefer manual install? Copy this repo into `~/.gemini/config/plugins/fractalpus/` for global activation or `<repo>/.agents/plugins/fractalpus/` for per-repo team sharing. Use `fractalpus install --mode copy` if symlinks are unavailable.)*

### 2. Initialize Any Repository

```bash
fractalpus init /path/to/your-repo
```

Pass `--codex-hooks` to also stamp portable `.codex/` hooks, or `--preset frontier-heavy` to apply a preset immediately. Or open the repository in your agent harness and run `/init-org`. That stamps:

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
fractalpus doctor
```

Validates `fractalpus.config.json`, optional `.ops/fractalpus.json`, `git`, `gh` CLI, `hooks.json`, core runtime scripts, and repo `.ops/` state.

---

## Single-File Configuration

Every script, hook, launcher, and prompt template reads from `scripts/config_loader.py` using a 4-layer merge (lowest &rarr; highest priority):

1. **Plugin defaults:** `fractalpus.config.json`
2. **User overrides:** `~/.config/fractalpus/config.json` *(optional)*
3. **Repo overrides:** `<repo>/.ops/fractalpus.json` *(or legacy `.ops/ORG_CONFIG.json`)*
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
fractalpus models show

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
  "github_board": {
    "repo": "",
    "area_labels": [],
    "require_issue_binding": true
  },
  "peer_swarms": [],
  "safety_rails": {
    "forbidden_path_patterns": [],
    "max_staged_blob_mb": 50,
    "block_force_push": true,
    "block_no_verify": true,
    "block_direct_main_push": true,
    "block_rm_rf_worktree": true,
    "block_kill_by_name": true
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
  "github_board": {
    "repo": "your-org/your-repo",
    "require_issue_binding": true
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
| `/l0` | Executive Orchestrator & maintainer interface (`models.l0`) |
| `/l1` | Domain Coordinator / Shift Lead (`models.l1`, fans out to L2s via `org_bus.py` by default; intra-L1 workers exception-only) |
| `/l2` | Focused Execution / Deep Recon Lead (`models.l2`, intra-L2 `/swarm` workers, `deliverable.md` -> `DONE.json`) |
| `/pcp` | DRY Role + LevelN Post-Compaction Prompt engine (`init` / `pin` / `render` / `inspect`) |
| `/gh-board` | Jira-style GitHub Epics, native Sub-Issues, status labels & multi-swarm tracking |
| `/shift-handoff` | Green/Yellow/Red staleness rubric + lossless `SHIFT_HANDOFF.md`/`.json` + 5-step handshake |
| `/astra-sniper` | Scoped 1-pass cross-harness peer red-team, eval audit & multimodal judge (`models.peer_sniper`) |
| `/borax-party` | Anti-slop Borax hunts, Prior-Art Pyramid ascension, and celebratory Swarm Cup culture |

---

## Repository Structure

```text
Fractalpus/
├── fractalpus.config.json          # Single-source default config
├── fractalpus.config.schema.json   # JSON Schema for editor & agent validation
├── plugin.json                     # Plugin manifest
├── hooks.json                      # Lifecycle hooks (SessionStart, PreInvocation, safety)
├── pyproject.toml                  # Zero-dep Python >= 3.10 package (`fractalpus` CLI)
├── assets/logo.svg                 # Fractal L0->L1->L2 emblem
├── examples/                       # Drop-in config presets (balanced, frontier-heavy, budget-fast)
├── rules/AGENTS.md                 # Universal Layer-1 org constitution
├── pcp/                            # Composable DRY Post-Compaction Prompt layers
│   ├── base.md
│   ├── levels/{l0,l1,l2,worker}.md
│   └── roles/{builder,coordinator,researcher,skeptic}.md
├── skills/                         # Invocable slash-command skills
├── hooks/                          # Session start, PCP recovery, shift staleness & safety guards
├── scripts/                        # config_loader, org_bus, gh_board, pcp_engine, cli, sniper
├── templates/                      # Portable repo cartridge & cross-harness hook templates
└── tests/                          # Config propagation, CLI & hygiene scanner tests
```

---

## Core Engineering Laws

- **Honesty Ladder:** Never conflate *Intended*, *Implemented*, *Unit-Verified*, *Integrated*, *Live-Run*, *Experientially Evaluated*, and *Maintainer-Accepted*.
- **Anti-Monkey-Paw:** Optimize for real human outcomes, never hollow `EXIT=0` checks or toy fixtures.
- **Zero LLM Polling Loops:** Park turns reactively with `org_bus.py watch` or `swarm_wait`.
- **Safe Shift Rotation:** Automatic compaction recovery + staleness guards rotate cleanly to Shift N+1 with verbatim intent and unsanitized tensions.
- **Clean Git Hygiene:** Feature branches -> real PRs -> merge -> fast-forward `main`. No force-pushes, no `--no-verify`, exact numeric PID kills only.

---

## License

MIT — see [`LICENSE`](LICENSE).
