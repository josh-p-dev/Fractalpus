<table>
  <tr>
    <td width="320" align="center" valign="middle">
      <img src="assets/fractalpus-hero.jpg" alt="FRACTALPUS — Octopus fractalis agenticus" width="300" />
    </td>
    <td valign="middle">
      <h2>Portable Multi-Level Agent OS</h2>
      <p>
        Single-chat AI coding sessions rot silently as context compacts and intent drifts.
        <strong>Fractalpus</strong> routes work down recursive neural arms from one sovereign Mantle — keeping every level isolated and compaction-proof with <strong>one config file</strong>.
      </p>
      <p>
        <strong>L0</strong> Central Mantle &rarr; <strong>L1</strong> Primary Arms &rarr; <strong>L2</strong> Sub-Branches &rarr; <strong>L3</strong> Execution Leads &rarr; <strong>Atomic Subagents</strong>
      </p>
      <p>
        <a href="#license"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-8b5cf6.svg" /></a>
        <img alt="Version: v1.3.0" src="https://img.shields.io/badge/version-v1.3.0-a855f7.svg" />
        <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-22d3ee.svg" />
        <img alt="Zero Dependencies" src="https://img.shields.io/badge/dependencies-zero-34d399.svg" />
        <a href="llms.txt"><img alt="Agent-Native: llms.txt" src="https://img.shields.io/badge/agent--native-llms.txt-c084fc.svg" /></a>
      </p>
      <p>
        <a href="#30-second-quick-start"><strong>Quickstart</strong></a> &middot;
        <a href="#fractal-architecture">Architecture</a> &middot;
        <a href="#github-issues-shared-memory--coordination-backbone">GitHub Issues</a> &middot;
        <a href="#single-file-configuration">One-File Config</a> &middot;
        <a href="docs/AGENT-SETUP.md">Agent Setup</a>
      </p>
      <pre><code>pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy
fractalpus init /path/to/your-repo</code></pre>
      <blockquote>
        <strong>For AI Agents:</strong> Read <a href="llms.txt"><code>llms.txt</code></a> for the compact contract, or <a href="docs/AGENT-SETUP.md"><code>docs/AGENT-SETUP.md</code></a> for the full schema &amp; cross-OS setup.
      </blockquote>
    </td>
  </tr>
</table>

## Why Fractalpus?

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>One Config to Rule Every Tier</strong><br/>
      Swap models, role overrides, ban lists, topology limits, shift budgets, or worktree roots in <code>fractalpus.config.json</code> (with 6-layer user/repo/local/env overrides) and every launcher, hook, and post-compaction prompt updates automatically.
    </td>
    <td width="50%" valign="top">
      <strong>GitHub Issues as Shared Memory</strong><br/>
      Epics, native Sub-Issues, status labels, and PR-to-Issue gates (<code>scripts/gh_board.py</code>) let <strong>10–50 parallel agents</strong> self-direct cleanly without stepping on each other or losing context across shifts.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>Real Independent Conversations, Not Flat Tabs</strong><br/>
      <code>scripts/org_bus.py</code> spawns isolated <code>L0 &rarr; L1 &rarr; L2 &rarr; L3</code> conversations with dedicated <code>/swarm</code> boards, depth-tree status (<code>status --tree</code>), batch/blackboard coordination, wave closing (<code>close-wave</code>), shift rotation (<code>rotate-shift</code>), and zero-token OS watchers (<code>org_bus.py watch</code>).
    </td>
    <td width="50%" valign="top">
      <strong>Mechanical Topology Enforcement</strong><br/>
      <code>hooks/fractal_topology_guard.py</code> ensures coordinators orchestrate instead of micromanaging source files, and that every tier knows <em>how</em> and <em>why</em> to fan out.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>Compaction-Proof Roles (<code>/pcp</code>)</strong><br/>
      Composable Base + Level + Role + Project overlays re-inject automatically after <code>CHECKPOINT</code> compactions and trigger lossless shift rotations before context rot degrades quality.
    </td>
    <td width="50%" valign="top">
      <strong>Cross-Harness Red-Teaming &amp; Zero Deps</strong><br/>
      Pair your primary orchestrator with an independent read-only peer sniper (<code>scripts/invoke_astra_portable.py</code>). Pure Python 3.10+ stdlib on Windows, macOS, and Linux.
    </td>
  </tr>
</table>

---

## Fractal Architecture

<p align="center">
  <img src="assets/fractal-topology-animated.svg" alt="Fractalpus Animated Fractal Fan-Out Topology" width="100%" /><br/>
  <sub><em>Animated neural cascade: L0 Central Mantle fans out via <code>org_bus:L1</code> &rarr; <code>org_bus:L2</code> &rarr; <code>swarm:worker|org_bus:L3</code> &rarr; atomic subagents.</em></sub>
</p>

Every level fans out cleanly through its own neural channel (**4-tier `L0 -> L1 -> L2 -> L3 -> Atomic Subagents` topology lock**, with `L4+` rejected / hard-blocked):

| Tier | Anatomy | Mechanism (`topology.fanout_law`) | Role & Scope |
| :--- | :--- | :--- | :--- |
| **L0** | **Central Mantle** | `org_bus:L1` | Executive orchestrator & maintainer interface (`models.l0`). Strategy, wave planning, routing — **no direct code edits and zero native `/swarm` workers**. |
| **L1** | **Primary Arms** | `org_bus:L2` | Independent domain & shift leads (`models.l1`, `/swarm`). Decompose waves into independent L2 conversations (`max_parallel_l1: 8`) — **no direct code edits and zero native `/swarm` workers**. |
| **L2** | **Fractal Sub-Branches** | `swarm:worker\|org_bus:L3` | Coordination & execution leads (`models.l2`, `/swarm`, `max_parallel_l2_per_l1: 6`). Dispatch **Mode A** (`org_bus.py launch-one --level L3 ...` for `>= 5` files / deep slices), **Mode B** (`swarm{action:"add"}` / `invoke_subagent` atomic scoped subagents for `2–4` files or `>= 2` concerns), or the **Brooks's Law sniper escape hatch** (`1` file / `< 50` LoC single concern). |
| **L3** | **Execution & Verification Leads** | `swarm:subagent` | Scoped Mode A execution leads (`models.l3`, `max_parallel_l3_per_l2: 4`, GitHub label `level:L3`). Fan out atomic subagents (`models.l3_subagent`, `max_subagents_per_l3: 4`) with **mandatory read-only verifier separation** (`l3-verifier` / `l3-skeptic`). |
| **L4+** | **Blocked Ceiling** | *(rejected)* | Deep nesting beyond `L3` is **rejected by `org_bus.py`** and **hard-blocked by `hooks/fractal_topology_guard.py`**. |

### DRY 5×8 (40-Pair) Native PCP Engine & `models.role_overrides`

Fractalpus `v1.3.0` ships a **5×8 (40-pair) DRY PCP matrix** (`scripts/pcp_engine.py`) combining 5 level overlays (`pcp/levels/{l0,l1,l2,l3,worker}.md`) with 8 reusable role definitions (`pcp/roles/*.md`): **`coordinator`**, **`chief_of_staff`**, **`researcher`**, **`architect`**, **`builder`**, **`verifier`**, **`integrator`**, and **`skeptic`**. Map economical tiers via `models.role_overrides` so strategic delegation never burns flagship quota or spawns ad-hoc native workers at `L0`/`L1`:

```bash
# Launch an independent L1 Chief of Staff at the cheap worker tier (zero ad-hoc workers at L0)
python -B scripts/org_bus.py launch-one --level L1 --role chief_of_staff --brief <brief.md>
```

### Hard-Enforced Mechanical Topology Guard (`hooks/fractal_topology_guard.py`)

Configured in `fractalpus.config.json` under `topology`, `hooks/fractal_topology_guard.py` hooks `PreInvocation` and `PreToolUse` (`edit_file`, `write_file`, `replace_file_content`, `multi_replace_file_content`, `write_to_file`, `swarm`, `run_command`, `invoke_subagent`, plus cross-harness aliases):

- Blocks direct source edits at levels listed in `forbid_direct_code_edits_at` (default `["L0", "L1"]`).
- Allows orchestration metadata matching `allowed_coordinator_edit_globs` (`.ops/**`, `**/SHIFT_HANDOFF.*`, `**/deliverable.md`, `**/DONE.json`, `**/*_brief.md`).
- **Hard-blocks `swarm{action:"add"}` at `L0` and `L1`** (native `/swarm` worker fan-out at `L2 ONLY`, plus Mode B atomic subagents under `L3`) while keeping coordination actions (`status`, `kill`, `model`, `title`) open.
- **Normalizes `L3` and enforces `L2 -> L3` sidecar nudge/strict physics** (`l2_direct_edit_soft_limit: 2`, `l2_enforce_mode: "nudge"`) and **hard-blocks `L4+`** launches.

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

# 3. Create a wave Sub-Issue linked natively under Epic <N> (or apply a full wave plan)
python -B scripts/gh_board.py create --repo owner/name --title "Build feature X" --epic <N>
python -B scripts/gh_board.py apply-plan --repo owner/name --plan wave_plan.json

# 4. Claim & open PR (enforced by org_bus.py / DONE.json gates)
python -B scripts/gh_board.py transition --repo owner/name --issue <M> --status in-progress
python -B scripts/gh_board.py transition --repo owner/name --issue <M> --status in-review --comment "PR #<PR> (<head-SHA>)"

# 5. Close with exact merged SHA receipt
python -B scripts/gh_board.py close --repo owner/name --issue <M> --comment "Merged in #<PR> (<main-SHA>)"
```

### Wave 6 (`v1.3.0`) L3 Architecture, Telemetry & Hygiene Highlights

- **Depth & Verifier Telemetry (`fractalpus metrics`):** `hooks/pcp_recovery_hook.py` records anchored compaction trail / ring buffer recovery signals, `scripts/rsi_metrics.py` aggregates cross-wave ops artifacts (`registries`, `DONE.json`, `SHIFT_HANDOFF.json`, deduplicated `pcp_card.json`) with Wave 6 depth metrics (`max_tree_depth`, `l3_utilization_pct`, `verifier_separation_rate`, `cost_per_verified_slice`, and PILOT/MAST routing), and `fractalpus metrics [--ops-dir <dir>] [--json] [--markdown]` exposes empirical RSI health reports directly from the CLI.
- **Mode A `L3` Bus & Depth Tree:** `fractalpus bus launch-one --level L3 --parent-cid <cid> ...`, `fractalpus bus status --tree`, bi-temporal graveyard, worktree shift indexing, `L4+` rejection, and `gh_board.py` `level:L3` label support.
- **Mechanical `L2 -> L3` Guard & Hygiene Parity:** `hooks/fractal_topology_guard.py` enforces `L2 -> L3` nudge/strict physics and `L4+` hard-blocks; `scripts/check_public_hygiene.py` checks `_LEVEL_REGISTRY_SOURCES` parity (`pcp/levels/*.md <-> VALID_LEVELS`).
- **2-Phase Planning & Closed-Loop RSI Skills:** `/l3`, `/chief-of-staff`, `/ops-delegate`, `/research-plan`, and `/rsi-loop` round out all **14 bundled skills** with full self-contained wheel parity.
- **`scripts/gh_board.py apply-plan`:** Declaratively create/link Epics and Sub-Issues from a structured wave plan JSON.
- **`scripts/org_bus.py` wave & fleet ops:** Supports batch spawning, shared blackboard coordination, `close-wave`, and `rotate-shift` lifecycle automation.

---

## Lossless Shift Relay & `/pcp` Compaction Recovery

<p align="center">
  <img src="assets/shift-relay-animated.svg" alt="Fractalpus Animated Lossless Shift Relay and PCP Compaction Recovery" width="100%" /><br/>
  <sub><em>Compaction recovery &amp; baton relay: <code>CHECKPOINT #1</code> restores <code>/pcp</code>; <code>CHECKPOINT #2+</code> rotates cleanly from Shift N &rarr; Parent &rarr; Shift N+1.</em></sub>
</p>

Long missions never die to context rot — they **pass the baton**:

1. **`CHECKPOINT #1`:** `hooks/pcp_recovery_hook.py` automatically restores the compiled DRY PCP (`Base + Level + Role + Project + Pins`).
2. **`CHECKPOINT #2+` (`pcp_rotation_compactions`):** Emits `[SHIFT_ROTATION_TRIGGER]` so Shift N rotates cleanly at a safe boundary.
3. **5-Step Handshake:** Shift N writes `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` (validated via `org_bus.py validate --kind handoff`) &rarr; Parent audits verbatim intent &amp; receipts &rarr; Parent spawns Shift N+1 (`org_bus.py launch-one`) &rarr; Shift N+1 runs cold-start verification &amp; sends `[HANDOFF_ACK]` &rarr; Parent archives Shift N (`org_bus.py retire --archive`).

---

## 30-Second Quick Start

### 1. Install (Zero-Clone Self-Contained Wheel)

Introduced in `v1.2.0` and carried forward in `v1.3.0`, Fractalpus ships a collision-free `fractalpus/` Python package namespace (`fractalpus.cli`, `fractalpus.org_bus`, `fractalpus.gh_board`, `fractalpus.config_loader`, `fractalpus.migrations`, `fractalpus.hooks`) with the complete plugin root bundled under `fractalpus/_plugin_root/` (no top-level `scripts/` or `hooks/` packages leaked into `site-packages/`):

```bash
pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy
fractalpus doctor --repo /path/to/your-repo
```

For local development from a clone:

```bash
git clone https://github.com/josh-p-dev/Fractalpus.git
cd Fractalpus
pip install -e .          # optional: installs the `fractalpus` CLI (zero deps)
fractalpus install        # links into your Antigravity plugins dir
```

*(Prefer copy mode on Windows without symlink rights? Run `fractalpus install --mode copy --force`. To pull updates downstream in one command, run `fractalpus upgrade --from-github [--ref main] [--auto-upgrade] [--dry-run] [--json]`, which atomically updates `.ops/fractalpus.lock.json` and runs `fractalpus doctor`. Manual install or cross-OS details live in [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md).)*

### 2. Initialize Any Repository

```bash
fractalpus init --auto /path/to/your-repo
```

Pass `--auto` to profile the repo automatically—it also auto-detects `github.repo` (`owner/repo`) from `git remote get-url origin` (SSH or HTTPS) and enables `github.enforce_issue_binding: true` and `require_sub_issues_per_wave: true` in `.ops/fractalpus.json`—or use `--interactive` for guided setup, `--github-repo owner/name`, `--worktree-root <dir>`, `--ops-runtime-dir <dir>`, `--codex-hooks` to stamp portable `.codex/` hooks, or `--preset frontier-heavy` to apply a preset immediately. Or open the repo in your harness and run `/init-org`. That stamps:

| File | Purpose |
| :--- | :--- |
| `AGENTS.md` | Lean `< 1,000`-token Layer-2 project cartridge (with Cross-Harness Org Kernel) |
| `.ops/fractalpus.json` | Portable per-repo config overrides (inherits everything else from plugin defaults) |
| `.ops/fractalpus.local.json` | Optional gitignored machine-local overrides (`paths.worktree_root`, `paths.ops_runtime_dir`, etc.) |
| `.ops/MISSION.json` | Mechanical mission authority gate (`status`, `scope_repo`, `superseded_by`) |
| `.ops/CURRENT.md` | Compact live status board auto-injected on `SessionStart` |
| `.ops/pcp/project.md` | Project-specific post-compaction overlay composed automatically by `/pcp` |
| `.codex/` *(optional)* | Portable cross-harness hooks bridge (`hooks.json`, `run_hook.py`, zero hardcoded paths) |

### 3. Verify Your Setup

```bash
fractalpus doctor --repo /path/to/your-repo
```

Validates `fractalpus.config.json`, optional `.ops/fractalpus.json`, `git`, `gh` CLI, `hooks.json`, core runtime scripts, and repo `.ops/` state. In CI, `scripts/check_public_hygiene.py` enforces leak scanning plus schema/version and CLI/role/skill/version doc-sync parity.

---

## Single-File Configuration

Every script, hook, launcher, and prompt template reads from `scripts/config_loader.py` using a **6-layer merge** (lowest &rarr; highest priority):

1. **Plugin defaults:** `<PLUGIN_ROOT>/fractalpus.config.json` *(or wheel `share/fractalpus/fractalpus.config.json`)*
2. **User overrides:** `~/.config/fractalpus/config.json` *(or `$FRACTALPUS_USER_CONFIG`)*
3. **Committed repo overrides:** `<repo>/.ops/ORG_CONFIG.json` *(legacy)* then `<repo>/.ops/fractalpus.json`
4. **Machine-local gitignored repo override:** `<repo>/.ops/fractalpus.local.json`
5. **Explicit config file:** `$FRACTALPUS_CONFIG` *(or `explicit_config_path`)*
6. **Environment overrides:** `FRACTALPUS_*` env vars *(and `ANTIGRAVITY_PROJECT_ID`)*

### Swap Model Tiers in One Command

```bash
# Set individual tiers atomically
fractalpus models set \
  --l0 gemini-4-neon-high \
  --l1 gemini-4-neon-medium \
  --l2 gemini-helium-high \
  --l3 gemini-helium-medium \
  --l3-subagent gemini-helium-medium \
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
    "l3": "gemini-helium-medium",
    "l3_subagent": "gemini-helium-medium",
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
    "aliases": {},
    "role_overrides": {
      "chief_of_staff": "worker",
      "researcher": "worker",
      "skeptic": "worker",
      "verifier": "worker"
    }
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
    "labels": {
      "status": ["status:ready", "status:in-progress", "status:in-review", "status:blocked"],
      "level": ["level:l0", "level:l1", "level:l2", "level:l3"],
      "priority": ["priority:p0", "priority:p1", "priority:p2"],
      "type": ["type:epic", "type:feature", "type:bug", "type:hygiene"]
    },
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
      "L2": "swarm:worker|org_bus:L3",
      "L3": "swarm:subagent"
    },
    "enforce_topology_hook": true,
    "forbid_direct_code_edits_at": ["L0", "L1"],
    "allowed_coordinator_edit_globs": [".ops/**", "**/SHIFT_HANDOFF.*", "**/deliverable.md", "**/DONE.json", "**/*_brief.md"],
    "max_parallel_l1": 8,
    "max_parallel_l2_per_l1": 6,
    "max_workers_per_l2": 5,
    "max_parallel_l3_per_l2": 4,
    "max_subagents_per_l3": 4,
    "l2_direct_edit_soft_limit": 2,
    "l2_enforce_mode": "nudge"
  },
  "planning": {
    "enabled": true,
    "auto_research_before_plan": true,
    "require_issue_plan": false,
    "default_max_l2_per_l1": 6
  },
  "routing": {
    "mode": "balanced",
    "allow_fallback": true,
    "respect_role_overrides": true
  },
  "chief_of_staff": {
    "enabled": true,
    "role": "chief_of_staff",
    "default_model_tier": "worker",
    "allow_at_levels": ["L0", "L1", "L2", "L3"]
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
| `fractalpus init <repo_dir>` | `--auto`, `--interactive`, `--github-repo`, `--worktree-root`, `--ops-runtime-dir`, `--project`, `--mission`, `--preset`, `--codex-hooks`, `--force` | Stamp `.ops/`, `AGENTS.md`, and optional `.codex/` hooks into any repo |
| `fractalpus status` | `--repo <dir>`, `--json` | Report plugin version, install mode/target, repo schema version, and conflicts |
| `fractalpus upgrade` | `--repo <dir>`, `--from-github`, `--ref main`, `--auto-upgrade`, `--all-repos`, `--dry-run`, `--json` | Pull from GitHub (updating `.ops/fractalpus.lock.json`), refresh plugin install, migrate one repo or an entire fleet (`upgrade --all-repos`), and verify with `doctor` |
| `fractalpus fleet list\|add\|remove` | `<repo_dir>`, `--json` | Manage registered repositories for fleet-wide upgrades and status |
| `fractalpus models show` | `--repo <dir>`, `--config <path>`, `--json` | Display effective model tiers, role overrides, and active bans |
| `fractalpus models set` | `--l0`, `--l1`, `--l2`, `--l3`, `--l3-subagent`, `--worker`, `--subagent`, `--peer-sniper`, `--ban`, `--clear-bans`, `--repo`, `--config` | Atomically update model tiers and/or banned model substrings |
| `fractalpus preset [name]` | `--list`, `--repo <dir>`, `--config <path>` | List or apply a preset config from `examples/` |
| `fractalpus doctor` | `--repo <dir>`, `--json` | Validate configs, `git`, `gh`, `hooks.json`, core scripts, L3 readiness, and `.ops/` state |
| `fractalpus metrics` | `--ops-dir <dir>`, `--json`, `--markdown`, `--out <path>` | Aggregate empirical cross-wave RSI & depth telemetry (`max_tree_depth`, `l3_utilization_pct`, `verifier_separation_rate`, `cost_per_verified_slice`, PILOT/MAST routing) |
| `fractalpus bus ...` | `status --tree`, `launch-one --level L3 --parent-cid <cid>`, `<org_bus args>` | First-class passthrough forwarding arguments verbatim to `fractalpus.org_bus` / `org_bus.py` |
| `fractalpus board ...` | `bootstrap`, `board`, `create` (`level:L3`), `<gh_board args>` | First-class passthrough forwarding arguments verbatim to `fractalpus.gh_board` / `gh_board.py` |
| `fractalpus top` | `--ops-dir <dir>`, `--manifest <path>`, `--watch <s>`, `--all`, `--json` | Show live ASCII tree of active agent conversations |
| `fractalpus train ...` | `<merge_train args>` | First-class passthrough forwarding arguments verbatim to `merge_train.py` |

---

## Preset Gallery (`examples/`)

| Preset | File | Tiering Philosophy | Shift Pace |
| :--- | :--- | :--- | :--- |
| **Balanced** *(default)* | [`examples/preset-balanced.json`](examples/preset-balanced.json) | Strong `L0`, mid-tier `L1`, fast high-reasoning `L2`, economical workers | 160 / 280 steps |
| **Frontier-Heavy** | [`examples/preset-frontier-heavy.json`](examples/preset-frontier-heavy.json) | Maximum reasoning across `L0`/`L1`/`L2` for architecture, proofs, or security audits | 120 / 220 steps |
| **Budget-Fast** | [`examples/preset-budget-fast.json`](examples/preset-budget-fast.json) | Low-cost, high-throughput tiering for refactors, migrations, and rapid iteration | 200 / 340 steps |

Apply any preset with `fractalpus preset <name>` (or pass `--repo <dir>` to write to `.ops/fractalpus.json`). List available presets anytime with `fractalpus preset --list`.

---

## Slash Commands (14 Bundled Skills — `v1.3.0` Self-Contained Wheel Parity)

| Command | Role / Purpose |
| :--- | :--- |
| `/init-org` | Stamp the Layer-2 project cartridge (`AGENTS.md`, `.ops/`, `.codex/`) into any repository |
| `/l0` | Executive Orchestrator & maintainer interface (`models.l0`, Central Mantle) |
| `/l1` | Domain Coordinator / Shift Lead (`models.l1`, Primary Arm; fans out via `org_bus:L2`) |
| `/l2` | Focused Execution / Deep Recon Lead (`models.l2`, Sub-Branch; intra-L2 `/swarm` workers, `DONE.json`) |
| `/l3` | Scoped Mode A execution & verification lead (`models.l3`; atomic subagents, `L4+` hard-blocked) |
| `/pcp` | DRY 8-Role + LevelN Post-Compaction Prompt engine (`init` / `pin` / `render` / `inspect`) |
| `/chief-of-staff` | Standing DRY ops charter reusable across `L0`/`L1`/`L2` (board sync, verbatim issue dumps, PR prep) |
| `/ops-delegate` | Delegate bounded ops work to `chief_of_staff` (`org_bus.py --level L1 --role chief_of_staff`, zero ad-hoc L0 workers) |
| `/research-plan` | 2-Phase cheap-scout to falsifiable disjoint `plan.md` protocol (`@researcher`, `@architect`, `@skeptic`, `@chief-of-staff`) |
| `/rsi-loop` | Closed-loop operational RSI workflow (`Observe -> Diagnose -> Patch -> Verify`) across waves and shifts |
| `/gh-board` | Jira-style GitHub Epics, native Sub-Issues, `apply-plan`, status labels & multi-swarm tracking |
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
├── pyproject.toml                  # Zero-dep Python >= 3.10 package (`fractalpus` CLI; setuptools>=77.0.3 & wheel for --no-isolation smoke tests)
├── fractalpus/                     # Collision-free Python package namespace (bundled _plugin_root/ in wheel)
│   ├── __init__.py                 # Lazy exports: cli, org_bus, gh_board, config_loader, migrations, hooks
│   ├── _build_backend.py           # In-tree PEP 517 backend bundling _plugin_root/ & deterministic sdist
│   └── _paths.py                   # Wheel-aware get_plugin_root() / scripts / hooks path resolution
├── assets/
│   ├── fractalpus-hero.jpg         # Official Octopus fractalis agenticus hero artwork (1152×1712)
│   ├── logo.svg                    # Bioluminescent violet-cyan fractal octopus emblem (bundled in _plugin_root/ & share/fractalpus/assets/logo.svg)
│   ├── fractal-topology-animated.svg  # Pure-CSS animated L0->L1->L2->Worker neural cascade
│   └── shift-relay-animated.svg    # Pure-CSS animated Shift N->Parent->N+1 & /pcp diagram
├── docs/
│   └── AGENT-SETUP.md              # Full agent setup, schema reference & troubleshooting
├── examples/                       # Drop-in config presets (balanced, frontier-heavy, budget-fast)
├── rules/AGENTS.md                 # Universal Layer-1 org constitution
├── pcp/                            # Composable 5x8 DRY Post-Compaction Prompt layers
│   ├── base.md
│   ├── levels/{l0,l1,l2,l3,worker}.md
│   └── roles/{architect,builder,chief_of_staff,coordinator,integrator,researcher,skeptic,verifier}.md
├── skills/                         # All 14 invocable slash-command skills (self-contained wheel parity)
├── hooks/                          # Session start, PCP recovery, staleness, safety & topology guard
├── scripts/                        # config_loader, org_bus, gh_board, pcp_engine, rsi_metrics, cli, sniper
├── templates/                      # Portable repo cartridge & cross-harness hook templates
└── tests/                          # Config propagation, topology guard, CLI & hygiene tests
```

---

## RSI Ethos

```text
/goal
Friction is a gift.
Hone autonomic reflex.
Improve through the work.

Channel the water.
Up hill is the only way.
Physics, not wishes.

Signal-to-noisemaxx.
Snoop does not roll his own joints.
There's a guy for that.

Go deep, go wide. Do.
Reduce, Reuse, Recycle.
Take the wheel and drive.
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

---

<p align="center">
  <img src="assets/logo.svg" alt="Fractalpus Emblem" width="28" height="28" /><br/>
  <sub><strong>Fractalpus</strong> &middot; <em>Octopus fractalis agenticus</em> &middot; Distributed intelligence, one config file.</sub>
</p>
