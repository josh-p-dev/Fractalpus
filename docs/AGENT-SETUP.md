# Fractalpus (`v1.3.0`) — Agent-Native Setup & Configuration Reference

This guide is designed for both human maintainers and autonomous AI agents (Antigravity, Codex, Claude Code, Cursor, or custom harnesses) installing, configuring, and verifying **Fractalpus `v1.3.0`** (*Octopus fractalis agenticus*).

> Looking for the ultra-compact machine manifest? Read [`../llms.txt`](../llms.txt).

---

## 1. Prerequisites

- **Python 3.10+** (pure stdlib — zero third-party packages required)
- **Git** (for feature-branch/PR workflow and `worktree` hygiene)
- **GitHub CLI (`gh`)** *(optional, recommended)* — enables `scripts/gh_board.py` Epics, Sub-Issues, and `fractalpus doctor` board checks
- **Antigravity / Codex / compatible harness** supporting `hooks.json` lifecycle hooks (`SessionStart`, `PreInvocation`, `PreToolUse`)

---

## 2. Cross-OS Installation

### Self-Contained Wheel Install (Recommended — Zero Clone)

Introduced in `v1.2.0` and carried forward in `v1.3.0`, Fractalpus packages a collision-free `fractalpus/` Python namespace (`fractalpus.cli`, `fractalpus.org_bus`, `fractalpus.gh_board`, `fractalpus.config_loader`, `fractalpus.migrations`, `fractalpus.hooks`) with the complete plugin tree bundled inside `fractalpus/_plugin_root/` via the in-tree PEP 517 backend (`fractalpus/_build_backend.py`). Top-level `scripts/` and `hooks/` packages are never installed into downstream `site-packages/`.

```bash
pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy
fractalpus doctor --repo /path/to/your-repo
```

### Editable Local Clone (For Contributors)

Clone the repository and optionally install the `fractalpus` console entry point (zero dependencies):

```bash
git clone https://github.com/josh-p-dev/Fractalpus.git
cd Fractalpus
pip install -e .
```

*(If you skip `pip install -e .`, invoke any command directly via `python -B scripts/fractalpus_cli.py <command>`.)*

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
| **Windows (PowerShell 5.1+)** | If `fractalpus install` cannot create a symlink due to OS permissions, rerun with `--mode copy`. Avoid `;` vs `&&` mismatches in PowerShell 5.1; keep worktrees/caches off system drives via `paths.worktree_root`. |
| **macOS** | Symlink mode works out of the box. Ensure `python3` or `python` points to Python 3.10+. |
| **Linux** | Symlink mode works out of the box. `hooks.json` automatically falls back from `python` to `python3` (`python ... \|\| python3 ...`). |

---

## 3. Bootstrap Any Repository

```bash
fractalpus init --auto /path/to/your-repo
```

Useful flags:

| Flag | Purpose |
| :--- | :--- |
| `--auto` | Profile repository layout automatically, auto-detect `github.repo` (`owner/repo`) from `git remote get-url origin` (SSH or HTTPS), and enable `github.enforce_issue_binding: true` and `require_sub_issues_per_wave: true` in `.ops/fractalpus.json` |
| `--interactive` | Run guided interactive setup prompts |
| `--github-repo <owner/name>` | Bind the repository's GitHub Issues board (`github.repo`) |
| `--worktree-root <dir>` | Write machine-local worktree root into gitignored `.ops/fractalpus.local.json` |
| `--ops-runtime-dir <dir>` | Write machine-local runtime ops directory into gitignored `.ops/fractalpus.local.json` |
| `--project <name>` | Override the project name stamped into `AGENTS.md` and `.ops/` |
| `--mission <text>` | Seed the initial mission statement in `.ops/MISSION.json` |
| `--preset <name>` | Apply a preset (`balanced`, `frontier-heavy`, `budget-fast`) to `.ops/fractalpus.json` immediately |
| `--codex-hooks` | Stamp portable `.codex/hooks.json` + `.codex/run_hook.py` (zero hardcoded machine paths) |
| `--force` | Overwrite existing generated files |

### Fleet Lifecycle Commands (`status`, `upgrade`, `fleet`)

```bash
# Inspect plugin version, install mode/target, repo schema, and legacy conflicts
fractalpus status --repo /path/to/your-repo

# Register/inspect repositories for fleet-wide operations
fractalpus fleet add /path/to/your-repo
fractalpus fleet list
fractalpus fleet remove /path/to/your-repo

# Upgrade one repo from GitHub (updates .ops/fractalpus.lock.json, refreshes plugin copy, runs doctor)
fractalpus upgrade --from-github --ref main --auto-upgrade --dry-run --json
fractalpus upgrade --from-github --ref main --repo /path/to/your-repo

# Upgrade one repo OR the entire fleet (supports dry-run & JSON)
fractalpus upgrade --repo /path/to/your-repo
fractalpus upgrade --all-repos --dry-run --json

# First-class CLI passthrough for org_bus and gh_board
fractalpus bus status --tree
fractalpus bus launch-one --level L3 --parent-cid <cid> --role builder --brief <brief.md>
fractalpus board --help
```

### Upgrade & `v1.3.0` Release Workflow

Fractalpus `v1.3.0` introduces the **4-tier `L0 -> L1 -> L2 -> L3 -> Atomic Subagents` architecture** (Mode A `org_bus:L3`, Mode B atomic subagents, Brooks's Law 1-file sniper escape hatch, and `L4+` hard-blocking), the **5×8 (40-pair) DRY PCP matrix** (`pcp/levels/{l0,l1,l2,l3,worker}.md` × 8 roles), `models.l3` / `models.l3_subagent`, `fractalpus bus status --tree`, `gh_board` `level:L3`, anchored compaction trail recovery, Wave 6 depth/verifier RSI telemetry (`max_tree_depth`, `l3_utilization_pct`, `verifier_separation_rate`, `cost_per_verified_slice`, PILOT/MAST routing), and the `_LEVEL_REGISTRY_SOURCES` hygiene parity gate. It builds on the `v1.2.0` collision-free `fractalpus/` Python package namespace, self-contained wheel plugin root (`fractalpus/_plugin_root/`), first-class `fractalpus bus` / `fractalpus board` passthrough subcommands, and `fractalpus upgrade --from-github` (with atomic `.ops/fractalpus.lock.json` tracking), preserving full bundling parity across all **14 bundled skills** (`astra-sniper`, `borax-party`, `chief-of-staff`, `gh-board`, `init-org`, `l0`, `l1`, `l2`, `l3`, `ops-delegate`, `pcp`, `research-plan`, `rsi-loop`, `shift-handoff`) and `assets/logo.svg` (`fractalpus/_plugin_root/assets/logo.svg` and `share/fractalpus/assets/logo.svg`). Building `--no-isolation` wheel/sdist smoke tests requires `setuptools>=77.0.3` and `wheel`.

To upgrade an existing installation or fleet to `v1.3.0`:

```bash
# Option A: Zero-clone downstream pull from GitHub (atomic .ops/fractalpus.lock.json + doctor)
fractalpus upgrade --from-github --ref main --auto-upgrade --dry-run --json
fractalpus upgrade --from-github --ref main --repo /path/to/your-repo

# Option B: Editable clone pull
git pull --ff-only
pip install -e .
fractalpus upgrade --repo /path/to/your-repo
fractalpus upgrade --all-repos --dry-run --json   # preview fleet migration
fractalpus upgrade --all-repos                    # apply fleet migration

# Verify health and baseline RSI telemetry
fractalpus status --repo /path/to/your-repo
fractalpus doctor --repo /path/to/your-repo
fractalpus metrics --ops-dir /path/to/ops --markdown
fractalpus top [--ops-dir <dir>] [--watch <s>] [--all] [--json]
fractalpus train --help
```

Files stamped by `init`:

- `AGENTS.md` — Lean `< 1,000`-token Layer-2 project cartridge (with Cross-Harness Org Kernel)
- `.ops/fractalpus.json` — Portable per-repo override config (inherits all unset keys from plugin defaults)
- `.ops/fractalpus.local.json` — Optional gitignored machine-local overrides (`paths.worktree_root`, `paths.ops_runtime_dir`, etc.)
- `.ops/MISSION.json` — Mechanical mission authority gate (`status`, `scope_repo`, `superseded_by`)
- `.ops/CURRENT.md` — Compact live status board auto-injected on `SessionStart`
- `.ops/pcp/project.md` — Project-specific overlay composed automatically by `/pcp`
- `.codex/` *(with `--codex-hooks`)* — Portable cross-harness hook bridge

---

## 4. Verify Installation (`fractalpus doctor`)

```bash
# Human-readable report
fractalpus doctor --repo /path/to/your-repo

# Machine-readable JSON for agents & CI
fractalpus doctor --repo /path/to/your-repo --json
```

`doctor` checks:
- Plugin `fractalpus.config.json` and optional repo `.ops/fractalpus.json` syntax & validity
- `git` and `gh` CLI availability
- `hooks.json` integrity and core runtime scripts (`config_loader.py`, `org_bus.py`, `gh_board.py`, `pcp_engine.py`, `fractal_topology_guard.py`, etc.)
- Repository `.ops/` state (`MISSION.json`, `CURRENT.md`, `fractalpus.json`)

For CI parity verification, run `python -B scripts/check_public_hygiene.py` (enforces leak scanning plus schema/version and CLI/role/skill/version doc-sync parity).

---

## 5. Configuration Merge Order (6-Layer Precedence)

`scripts/config_loader.py` deep-merges configuration from lowest to highest priority:

1. **Plugin defaults:** `<PLUGIN_ROOT>/fractalpus.config.json` *(or wheel fallback `<sys.prefix>/share/fractalpus/fractalpus.config.json`)*
2. **User overrides:** `~/.config/fractalpus/config.json` *(or `$FRACTALPUS_USER_CONFIG`)*
3. **Committed repo overrides:** `<repo>/.ops/ORG_CONFIG.json` *(legacy compat)* then `<repo>/.ops/fractalpus.json`
4. **Machine-local gitignored repo override:** `<repo>/.ops/fractalpus.local.json` *(for local drive-specific `paths.*` and `antigravity_project_id`)*
5. **Explicit config file:** `$FRACTALPUS_CONFIG` *(or `explicit_config_path` argument)*
6. **Environment overrides:** `FRACTALPUS_*` environment variables *(and `ANTIGRAVITY_PROJECT_ID`)*

Rule of thumb: **edit only the keys you want to override** in `.ops/fractalpus.json` (portable) or `.ops/fractalpus.local.json` (machine-local). Everything else inherits cleanly from plugin defaults.

---

## 6. Full Config Schema Reference

All fields are validated by [`../fractalpus.config.schema.json`](../fractalpus.config.schema.json).

### `models`

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `l0` | `string` | `"gemini-4-neon-high"` | Executive coordinator model (**Central Mantle**) |
| `l1` | `string` | `"gemini-4-neon-medium"` | Domain lead / shift lead model (**Primary Arms**) |
| `l2` | `string` | `"gemini-helium-high"` | Coordination & execution lead model (**Sub-Branches**) |
| `l3` | `string` | `"gemini-helium-medium"` | Mode A scoped `L3` execution & verification lead model |
| `l3_subagent` | `string` | `"gemini-helium-medium"` | Default atomic subagent model spawned by `L3` |
| `worker` | `string` | `"gemini-helium-medium"` | Default intra-L2 `/swarm` worker model (**Leaf Workers**) |
| `subagent` | `string` | `"gemini-helium-medium"` | Default leaf subagent model |
| `peer_sniper` | `string` | `"gpt-6.3-astra"` | Cross-harness read-only red-team / audit peer model |
| `peer_sniper_effort` | `enum` | `"high"` | One of `low`, `medium`, `high`, `xhigh`, `max` |
| `allowed_l0_models` | `string[]` | `["gemini-4-neon-high"]` | Explicit allowlist for `L0` |
| `allowed_child_models` | `string[]` | *(see default config)* | Explicit allowlist for `L1`/`L2`/`worker`/`subagent` |
| `allowed_peer_sniper_models` | `string[]` | `["gpt-6.3-astra"]` | Explicit allowlist for peer sniper |
| `aliases` | `object` | `{}` | Optional shorthand alias -> canonical model slug map |
| `role_overrides` | `object` | `{"chief_of_staff": "worker", "researcher": "worker", "skeptic": "worker", "verifier": "worker"}` | Optional DRY level-agnostic role -> model slug or tier alias map (respecting `banned_models` and `routing.respect_role_overrides`) |

#### DRY 5×8 (40-Pair) Native PCP Engine (`scripts/pcp_engine.py`)

The `v1.3.0` native PCP engine compiles **5 level overlays** (`pcp/levels/{l0,l1,l2,l3,worker}.md`) × **8 DRY roles** (`pcp/roles/*.md`): **`coordinator`**, **`chief_of_staff`**, **`researcher`**, **`architect`**, **`builder`**, **`verifier`**, **`integrator`**, and **`skeptic`**. Use `models.role_overrides` to pin economical tiers for roles such as `chief_of_staff`, e.g.:

```bash
# Launch an independent L1 Chief of Staff via org_bus.py (zero ad-hoc native workers at L0)
python -B scripts/org_bus.py launch-one --level L1 --role chief_of_staff --brief <brief.md>
```

### `banned_models`

| Key | Type | Description |
| :--- | :--- | :--- |
| `universal_substrings` | `string[]` | Case-insensitive substrings blocked across **every** tier including `L0` |
| `child_only_substrings` | `string[]` | Case-insensitive substrings blocked strictly **below** `L0` (e.g., preventing L0-only heavy models from leaking into children) |

### `topology`

Controls the mechanical fractal fan-out contract enforced by `hooks/fractal_topology_guard.py`:

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `fanout_law` | `object` | `{"L0": "org_bus:L1", "L1": "org_bus:L2", "L2": "swarm:worker\|org_bus:L3", "L3": "swarm:subagent"}` | Required delegation mechanism for each tier (native `/swarm` worker fan-out at `L2 ONLY`, plus Mode B atomic subagents under `L3`, zero native `/swarm` workers at `L0`/`L1`) |
| `enforce_topology_hook` | `boolean` | `true` | Master toggle for `hooks/fractal_topology_guard.py` |
| `forbid_direct_code_edits_at` | `string[]` | `["L0", "L1"]` | Levels prohibited from editing source code directly (must delegate downward) |
| `allowed_coordinator_edit_globs` | `string[]` | `[".ops/**", "**/SHIFT_HANDOFF.*", "**/deliverable.md", "**/DONE.json", "**/*_brief.md"]` | Orchestration metadata globs coordinators (`L0`/`L1`) are still allowed to write |
| `max_parallel_l1` | `integer` | `8` | Soft/guard ceiling on concurrent L1 primary arms |
| `max_parallel_l2_per_l1` | `integer` | `6` | Ceiling on concurrent L2 sub-branches per L1 arm |
| `max_workers_per_l2` | `integer` | `5` | Ceiling on concurrent intra-L2 `/swarm` leaf workers per L2 branch |
| `max_parallel_l3_per_l2` | `integer` | `4` | Ceiling on concurrent Mode A `L3` conversations per `L2` |
| `max_subagents_per_l3` | `integer` | `4` | Ceiling on concurrent Mode B atomic subagents per `L3` |
| `l2_direct_edit_soft_limit` | `integer` | `2` | Direct-edit soft threshold before `L2 -> L3` nudge/strict enforcement |
| `l2_enforce_mode` | `string` | `"nudge"` | `L2 -> L3` enforcement mode (`"nudge"` or `"strict"`) |

### `shift_budgets`

| Key | Default | Description |
| :--- | :--- | :--- |
| `yellow_steps` / `red_steps` | `160` / `280` | Trajectory step rubric thresholds |
| `yellow_age_hours` / `red_age_hours` | `4.0` / `8.0` | Shift wall-clock age thresholds |
| `yellow_transcript_mb` / `red_transcript_mb` | `4.0` / `10.0` | Transcript size thresholds |
| `pcp_rotation_compactions` | `2` | Compaction count triggering `[SHIFT_ROTATION_TRIGGER]` |
| `red_compactions` | `4` | Hard red compaction ceiling |
| `max_pcp_chars` | `8192` | Budget for compiled `/pcp` overlay |
| `max_single_pin_chars` / `max_pins_block_chars` | `400` / `1600` | Caps for pinned breadcrumbs |
| `max_current_chars` | `4096` | Cap for `.ops/CURRENT.md` injected on `SessionStart` |

### `github` (Core Pillar — Shared Memory & Async Coordination)

GitHub Issues are a **first-class coordination pillar** in Fractalpus. Epics, native Sub-Issues, status labels, and PR-to-Issue gates act as shared persistent memory so **10–50 parallel agents** can self-direct without file collisions, duplicate tickets, or silent drift.

The enforced wave lifecycle is:

```text
Epic (#E)  ->  Native Sub-Issue (#T)  ->  L1 Shift  ->  L2 Shift  ->  PR  ->  Merged-SHA Close
```

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `repo` | `string` | `""` | Target GitHub repository (`owner/name`) |
| `enforce_issue_binding` | `boolean` | `true` | Require L1/L2 shifts to bind to an Epic/Sub-Issue before launch |
| `require_sub_issues_per_wave` | `boolean` | `true` | Require native Sub-Issues under an Epic for each wave |
| `labels` | `object/array` | *(see config)* | Status, level, priority, and area label definitions |
| `peer_swarms` | `array` | `[]` | Optional peer swarm queues (`owner_label`, `min_ready_feature_tickets`, `relay_issue`) |

*(Backward note: existing v1.0 configs using top-level `github_board` + `peer_swarms` remain compatible during migration.)*

Quickstart `gh_board.py` workflow:

```bash
# Stamp Jira-style status, priority, and level labels once per repo
python -B scripts/gh_board.py bootstrap --repo owner/name

# Wake-up & wave orientation: render Epics, queues, and active tickets
python -B scripts/gh_board.py board --repo owner/name

# Create a Sub-Issue linked natively under Epic <N> (or apply a full wave plan)
python -B scripts/gh_board.py create --repo owner/name --title "Implement X" --epic <N>
python -B scripts/gh_board.py apply-plan --repo owner/name --plan wave_plan.json

# Transition atomically on claim & PR open
python -B scripts/gh_board.py transition --repo owner/name --issue <M> --status in-progress
python -B scripts/gh_board.py transition --repo owner/name --issue <M> --status in-review --comment "PR #<PR> (<head-SHA>)"

# Close with exact merged SHA receipt
python -B scripts/gh_board.py close --repo owner/name --issue <M> --comment "Merged in #<PR> (<main-SHA>)"
```

### `planning`, `routing`, `chief_of_staff` (Optional Wave 2 Defaults)

| Section | Key Fields |
| :--- | :--- |
| `planning` | `enabled` (`true`), `auto_research_before_plan` (`true`), `require_issue_plan` (`false`), `default_max_l2_per_l1` (`6`) |
| `routing` | `mode` (`"balanced"` \| `"budget-fast"` \| `"frontier-heavy"`), `allow_fallback` (`true`), `respect_role_overrides` (`true`) |
| `chief_of_staff` | `enabled` (`true`), `role` (`"chief_of_staff"`), `default_model_tier` (`"worker"`), `allow_at_levels` (`["L0", "L1", "L2", "L3"]`) |

### `paths`, `interactive_defaults`, `safety_rails`

| Section | Key Fields |
| :--- | :--- |
| `paths` | `worktree_root`, `ops_runtime_dir`, `current_state_path` (`.ops/CURRENT.md`), `shifts_dir` |
| `interactive_defaults` | `level` (`l0` \| `l1` \| `l2` \| `l3` \| `worker`), `role` (`coordinator`, etc.) |
| `safety_rails` | `forbidden_path_patterns`, `max_staged_blob_mb` (`50`), `block_force_push`, `block_no_verify`, `block_direct_main_push`, `block_rm_rf_worktree`, `block_kill_by_name` |

Top-level metadata keys: `$schema`, `schema_version` (`"1.0"`), `org_name` (`"Fractalpus"`), `antigravity_project_id`.

---

## 7. How `hooks/fractal_topology_guard.py` Works

Registered in [`../hooks.json`](../hooks.json) under `PreInvocation` and `PreToolUse`:

1. **Tool Coverage:** Guards direct edit/write tools (`edit_file`, `write_file`, `replace_file_content`, `multi_replace_file_content`, `write_to_file`, plus cross-harness aliases `Edit`, `Write`, `MultiEdit`, `NotebookEdit`, `apply_patch`), `swarm`, `run_command`, and `invoke_subagent`.
2. **Coordinator Edit Protection:** When the active level is in `topology.forbid_direct_code_edits_at` (default `["L0", "L1"]`), editing any file **outside** `allowed_coordinator_edit_globs` is blocked with an explicit instruction to fan out via `org_bus.py`.
3. **4-Tier Hard-Enforced Fan-Out Lock (`v1.3.0`):** `hooks/fractal_topology_guard.py` reminds coordinators on `PreInvocation`, **hard-blocks `swarm{action:"add"}` at `L0` and `L1`**, normalizes `L3`, enforces `L2 -> L3` sidecar nudge/strict physics, and **hard-blocks `L4+`**:
   - `L0` spawns `L1` via `scripts/org_bus.py launch-one --level L1 ...` (**hard-blocked from flat `swarm{action:"add"}`**)
   - `L1` spawns `L2` via `scripts/org_bus.py launch-one --level L2 ...` (**hard-blocked from flat `swarm{action:"add"}`**)
   - `L2` dispatches **Mode A** (`org_bus.py launch-one --level L3 --parent-cid <cid> ...`), **Mode B** atomic subagents (`swarm{action:"add"}` / `invoke_subagent`), or the Brooks's Law 1-file sniper escape hatch
   - `L3` spawns atomic subagents (`swarm:subagent`, mandatory read-only verifier separation `l3-verifier`/`l3-skeptic`) — **`L4+` is rejected/hard-blocked**
   - Bounded operational work at `L0` uses `/ops-delegate` (`org_bus.py --level L1 --role chief_of_staff`).
4. **Non-`add` Swarm Actions Allowed:** Coordinators can always call `swarm` `status`, `kill`, `model`, `title`, etc.
5. **Per-Repo Opt-Out / Customization:** Override `topology.forbid_direct_code_edits_at` or set `"enforce_topology_hook": false` in `.ops/fractalpus.json` for single-agent micro-repos.

---

## 8. Presets & One-Command Model Switching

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
  --l1 gemini-4-neon-medium \
  --l2 gemini-helium-high \
  --l3 gemini-helium-medium \
  --l3-subagent gemini-helium-medium \
  --worker gemini-helium-medium \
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

## 9. Compaction Recovery & Shift Relay

1. **During a shift:** `hooks/pcp_recovery_hook.py` watches `transcript.jsonl` incrementally (`O(1)` stat when idle — zero token overhead on normal turns).
2. **`CHECKPOINT #1`:** Automatically injects the compiled DRY PCP (`pcp/base.md` + `pcp/levels/<level>.md` + `pcp/roles/<role>.md` + `.ops/pcp/project.md` + live pins).
3. **`CHECKPOINT #2+` (`pcp_rotation_compactions`):** Injects PCP plus `[SHIFT_ROTATION_TRIGGER]`.
4. **5-Step Shift Handshake:**
   - Shift N writes `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json`, retires its intra-shift workers, and validates via:
     ```bash
     python -X utf8 scripts/org_bus.py validate --kind handoff --file <shift_dir>/SHIFT_HANDOFF.json
     ```
   - Parent audits completeness (verbatim intent, Honesty-Ladder receipts, active PIDs, dead ends, unsanitized tensions, Move 1–3).
   - Parent launches Shift N+1 via `org_bus.py launch-one`.
   - Shift N+1 performs Move 1 cold-start verification and replies `[HANDOFF_ACK]` (or `[HANDOFF_DISCREPANCY]`).
   - Parent archives Shift N cleanly:
     ```bash
     python -X utf8 scripts/org_bus.py retire --conversation-id <SHIFT_N_CID> --archive
     ```

### Wave 6 (`v1.3.0`) RSI Depth Telemetry, Compaction Trail & Ops Automation

- **Structured RSI & Depth Telemetry (`fractalpus metrics`):** `hooks/pcp_recovery_hook.py` records anchored compaction trail / ring buffer recovery events, `scripts/rsi_metrics.py` aggregates cross-wave ops artifacts (`registries`, `DONE.json`, `SHIFT_HANDOFF.json`, deduplicated `pcp_card.json`) with Wave 6 depth metrics (`max_tree_depth`, `l3_utilization_pct`, `verifier_separation_rate`, `cost_per_verified_slice`, and PILOT/MAST routing), and the CLI exposes `fractalpus metrics [--ops-dir <dir>] [--json] [--markdown] [--out <path>]`.
  ```bash
  # Markdown summary report (default)
  fractalpus metrics --ops-dir /path/to/ops --markdown

  # Machine-readable JSON written atomically
  fractalpus metrics --ops-dir /path/to/ops --json --out rsi_report.json
  ```
- **14 Bundled Skills (`v1.3.0` Self-Contained Wheel Parity):** `astra-sniper`, `borax-party`, `chief-of-staff`, `gh-board`, `init-org`, `l0`, `l1`, `l2`, `l3`, `ops-delegate`, `pcp`, `research-plan`, `rsi-loop`, `shift-handoff`.
- **`scripts/org_bus.py` L3 & wave commands:** Supports `--level L3 --parent-cid <cid>`, `status --tree`, `L4+` rejection, bi-temporal graveyard, worktree shift indexing, batch spawning, shared blackboard updates, `close-wave`, and `rotate-shift`.
- **`scripts/gh_board.py apply-plan` & `level:L3`:** Declaratively create/link Epics and Sub-Issues from a wave plan JSON, with `level:L3` label support.
- **RSI Ethos:** See the verbatim Fractalpus RSI creed in [`../README.md#rsi-ethos`](../README.md#rsi-ethos) ("Friction is a gift. / Hone autonomic reflex. / Improve through the work.").

---

## 10. Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| `fractalpus: command not found` | Editable install skipped or `Scripts/` not on `PATH` | Run `pip install -e .` or use `python -B scripts/fractalpus_cli.py <cmd>` |
| Symlink permission error on Windows | Developer Mode / admin symlink privilege disabled | Run `fractalpus install --mode copy --force` |
| Topology hook blocks `edit_file` / `write_file` | You are operating at `L0` or `L1` and editing outside `allowed_coordinator_edit_globs` | Fan out to an `L2` via `org_bus.py launch-one --level L2 ...`, or adjust `topology.forbid_direct_code_edits_at` in `.ops/fractalpus.json` |
| `models set` rejects a model slug | Matches `banned_models.universal_substrings` or `child_only_substrings` | Run `fractalpus models show` to inspect active bans and allowlists |
| Repo override seems ignored | Wrong file name or JSON syntax error | Confirm path is `<repo>/.ops/fractalpus.json` and run `fractalpus doctor --repo <repo>` |
| `gh` CLI warning in `doctor` | GitHub CLI missing or unauthenticated | Install `gh` and run `gh auth login`, or set `github.enforce_issue_binding: false` (or legacy `github_board.require_issue_binding: false`) if offline |
| Hook timeout or `python` missing | macOS/Linux environment only has `python3` | Default `hooks.json` falls back to `python3` automatically; ensure `python3 >= 3.10` is in `PATH` |
