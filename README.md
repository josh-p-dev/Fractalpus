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
        <img alt="Version: 1.5.3" src="https://img.shields.io/badge/version-1.5.3-a855f7.svg" />
        <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-22d3ee.svg" />
        <img alt="Zero Dependencies" src="https://img.shields.io/badge/dependencies-zero-34d399.svg" />
        <a href="llms.txt"><img alt="Agent-Native: llms.txt" src="https://img.shields.io/badge/agent--native-llms.txt-c084fc.svg" /></a>
      </p>
      <p>
        <a href="#30-second-quick-start"><strong>Quickstart</strong></a> &middot;
        <a href="#strict-4-tier-architecture">Architecture</a> &middot;
        <a href="#wave-7-control-plane-v140">Wave 7</a> &middot;
        <a href="#11-command-cli-reference">CLI</a> &middot;
        <a href="#14-bundled-skills">Skills</a> &middot;
        <a href="docs/AGENT-SETUP.md">Agent Setup</a>
      </p>
      <pre><code>pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy
fractalpus init --auto /path/to/your-repo
fractalpus doctor --repo /path/to/your-repo</code></pre>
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

## 30-Second Quick Start

```bash
# 1. Install self-contained zero-dependency wheel (Python 3.10+)
pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy

# 2. Initialize any repo (auto-detects github.repo from origin remote)
fractalpus init --auto /path/to/your-repo

# 3. Verify config, git, gh CLI, hooks, scripts, and .ops/ state
fractalpus doctor --repo /path/to/your-repo

# 4. Sync GitHub Epics / Sub-Issues & launch work via native CLI
fractalpus board board
fractalpus bus status --tree
fractalpus bus launch-one --level L1 --role chief_of_staff --brief <brief.md>

# 5. Inspect RSI Cockpit & fleet health
fractalpus metrics --markdown --out cockpit.md
fractalpus metrics --json
fractalpus status --repo /path/to/your-repo

# 6. Pull upstream updates atomically & migrate fleet
fractalpus upgrade --from-github --ref main --auto-upgrade
fractalpus upgrade --all-repos
```

*(For local editable dev: `git clone https://github.com/josh-p-dev/Fractalpus.git && cd Fractalpus && pip install -e . && fractalpus install`. `init` stamps `AGENTS.md`, `.ops/fractalpus.json`, `.ops/MISSION.json`, `.ops/CURRENT.md`, `.ops/pcp/project.md`, and optional `.codex/` hooks. Presets live in `examples/`: `balanced`, `frontier-heavy`, `budget-fast`.)*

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
| **L1** | **Primary Arms** | `org_bus:L2` | Independent domain & shift leads (`models.l1`, `max_parallel_l1: 8`). Decompose Epics into L2 leads. **No direct code edits; zero native `/swarm` workers.** |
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

Route cheap roles cleanly via `models.role_overrides` (default maps `chief_of_staff`, `researcher`, `skeptic`, and `verifier` to `worker`). Swap tiers anytime with `fractalpus models set ...`, inspect with `fractalpus models show`, or apply a preset with `fractalpus preset <name>`.

---

## Wave 7 Control Plane (`v1.4.0`)

Transparency matters — `v1.4.0` distinguishes **shipped runtime features on this branch** from **staged Wave 7 config schemas** whose companion modules are planned roadmap items:

| Capability | Config Section (`fractalpus.config.json`) | Status in `v1.4.0` Branch |
| :--- | :--- | :--- |
| **Native CLI & `/l3` Skill Parity** | `topology`, `github` | **Shipped** — 11 CLI commands, 14 skills, strict 4-tier lock |
| **Swarm RSI Cockpit & Depth Tree** | `shift_budgets` | **Shipped** — `fractalpus metrics --markdown\|--json` (plus HTML cockpit via `rsi_metrics.py --format html`), `fractalpus bus status --tree`, self-healing `fractalpus board audit` |
| **Self-Contained Wheel Packaging** | `schema_version: "1.0"` | **Shipped** — `fractalpus/` namespace, bundled `_plugin_root/`, `share/fractalpus/{hooks,scripts}`, and `share/fractalpus/assets/logo.svg` data files |
| **Supervisor & Stall Recovery** | `supervisor` (`stall_seconds`, `loop_threshold`, `max_restarts`, `restart_policy`, `auto_escalate_model`) | **Config schema staged** — companion `org_bus_supervisor.py` / `fractalpus top` planned roadmap |
| **Bi-Temporal Graveyard Graph** | `graveyard` (`path`, `inject_max_scars`, `inject_max_chars`, `require_receipt_verified`) | **Config schema staged** — companion `graveyard_graph.py` planned roadmap |
| **Immutable Contract Lock** | `contract_lock` (`enabled`, `lockfile: ".ops/contract.sha256"`) | **Config schema staged** — companion contract-lock tooling planned roadmap |
| **AST-Checked Merge Train** | `merge_train` (`ast_interface_check`, `default_test_cmd`) | **Config schema staged** — companion `merge_train.py` / `fractalpus train` planned roadmap |
| **Adaptive Shadow Routing** | `adaptive_routing` (`mode: "shadow"`, `ledger_path`, `high_risk_threshold`, `min_samples_for_rec`) | **Config schema staged** — companion `routing_bandit.py`, `rsi_propose.py`, `benchmarks/canary_harness.py` planned roadmap |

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

## 11-Command CLI Reference

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus board` | `bootstrap`, `create`, `link`, `transition`, `comment`, `close`, `board`, `audit`, `apply-plan` | GitHub Epics, native Sub-Issues, status labels, and self-healing audit |
| `fractalpus bus` | `launch`, `launch-one`, `launch-sniper`, `status`, `watch`, `retire`, `rebind`, `validate`, `board-post`, `board-read`, `board-clear`, `audit-worktrees`, `close-wave`, `rotate-shift` | Conversation lifecycle, `status --tree`, blackboard, zero-token OS watcher |
| `fractalpus crosscheck` | `--base <sha> --a <sha> --b <sha>` | 4-variant behavioral crosscheck backed by `behavioral_crosscheck` (exits `0` `no_interaction_in_probes`, `1` `interaction_found`/`branch_already_broken`, `2` invalid args, `3` `inconclusive_merge_conflict`/`inconclusive_env_error`) |
| `fractalpus doctor` | `--repo <dir>`, `--json` | Validate configs, `git`, `gh`, `hooks.json`, core scripts, and `.ops/` state |
| `fractalpus fleet` | `add`, `list`, `remove` | Manage registered repositories for multi-repo status and upgrades |
| `fractalpus init` | `--auto`, `--interactive`, `--github-repo`, `--worktree-root`, `--ops-runtime-dir`, `--preset`, `--codex-hooks`, `--force` | Stamp `AGENTS.md`, `.ops/`, and optional `.codex/` bridge into any repo |
| `fractalpus install` | `--target <dir>`, `--mode symlink\|copy`, `--force` | Install Fractalpus into your Antigravity plugins directory |
| `fractalpus metrics` | `--ops-dir <dir>`, `--json`, `--markdown`, `--out <path>` | Swarm RSI metrics & depth/verifier telemetry aggregator (`--format html` via `rsi_metrics.py`) |
| `fractalpus models` | `set` (`--l0`..`--l3-subagent`, `--worker`, `--ban`), `show` | Atomically update or inspect effective model tiers, overrides, and bans |
| `fractalpus preset` | `[name]`, `--list`, `--repo <dir>`, `--config <path>` | List or apply `balanced`, `frontier-heavy`, or `budget-fast` presets |
| `fractalpus gear` | `show\|set <eco\|cruise\|high\|overdrive>`, `--scope <org\|epic:N\|slot:name\|path:glob>`, `--min-gear`, `--max-gear`, `--override` | Inspect or set automatic transmission gears and envelopes ([`docs/GEAR_SHIFTING.md`](docs/GEAR_SHIFTING.md)) |
| `fractalpus status` | `--repo <dir>`, `--json` | Report plugin version (`1.5.3`), install mode, repo schema, and conflicts |
| `fractalpus train` | `run --crosscheck [--crosscheck-policy {advisory,gate}] [--crosscheck-cmd <cmd>]` | Merge-train execution with optional 4-variant behavioral crosscheck (`docs/wave11_cli.md`) |
| `fractalpus upgrade` | `--repo <dir>`, `--from-github`, `--ref main`, `--auto-upgrade`, `--all-repos`, `--dry-run`, `--json` | Pull upstream updates, update `.ops/fractalpus.lock.json`, migrate fleet |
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

## 14 Bundled Skills

| Skill | Purpose |
| :--- | :--- |
| `/astra-sniper` | Scoped 1-pass cross-harness read-only peer red-team & multimodal judge (`models.peer_sniper`) |
| `/borax-party` | Anti-slop Borax hunts, Prior-Art Pyramid ascension, and Swarm Cup culture |
| `/chief-of-staff` | Standing DRY ops charter reusable across `L0`–`L3` (board sync, verbatim dumps, PR prep) |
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

10 scripts ship in `scripts/` on `v1.4.0`:
`check_public_hygiene.py`, `config_loader.py`, `fractalpus_cli.py`, `gh_board.py`, `invoke_astra_portable.py`, `migrations.py`, `org_bus.py`, `pcp_engine.py`, `repo_profiler.py`, `rsi_metrics.py`.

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
