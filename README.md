**Paste `https://github.com/josh-p-dev/Fractalpus` into your agent and tell it what you want to build (or 'Set this up for me').**

<table>
  <tr>
    <td width="320" align="center" valign="middle">
      <img src="assets/fractalpus-hero.jpg" alt="FRACTALPUS — Octopus fractalis agenticus" width="300" />
    </td>
    <td valign="middle">
      <h2>Turn One Slow, Forgetful AI Chat Into a Fast, Parallel Dev Team</h2>
      <p>
        <strong>Fractalpus</strong> lets you build big features at the same time — without the AI forgetting your plan, stepping on its own files, or burning your best model's quota on busywork.
        One config file. Zero extra dependencies. Works with your existing repo in 60 seconds.
      </p>
      <p>
        <a href="#license"><img alt="License: MITNC-1.0" src="https://img.shields.io/badge/license-MITNC--1.0-8b5cf6.svg" /></a>
        <img alt="Version: 3.1.0" src="https://img.shields.io/badge/version-3.1.0-a855f7.svg" />
        <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-22d3ee.svg" />
        <img alt="Zero Dependencies" src="https://img.shields.io/badge/dependencies-zero-34d399.svg" />
        <a href="llms.txt"><img alt="Agent-Native: llms.txt" src="https://img.shields.io/badge/agent--native-llms.txt-c084fc.svg" /></a>
      </p>
      <p>
        <a href="#normal-ai-chat-vs-fractalpus"><strong>Why Use It</strong></a> &middot;
        <a href="#60-second-quickstart"><strong>Quickstart</strong></a> &middot;
        <a href="#default-models-budgets--unlimited-fan-out"><strong>Defaults</strong></a> &middot;
        <a href="#cross-family-peer-reviewers"><strong>Peer Reviewers</strong></a> &middot;
        <a href="#contributing--join-the-builders"><strong>Contribute</strong></a> &middot;
        <a href="#upgrading--auto-upgrading">Upgrading</a> &middot;
        <a href="#deep-tech-architecture">Architecture</a> &middot;
        <a href="#control-plane--what-shipped-in-v310">v3.1.0</a> &middot;
        <a href="#41-command-cli-reference">CLI</a>
      </p>
      <pre><code>pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v3.1.0/fractalpus-3.1.0-py3-none-any.whl
# Or track main: pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy
fractalpus init --auto  # zero-config setup in your current repo
fractalpus doctor</code></pre>
      <blockquote>
        <strong>For Agents Reading This Repo:</strong> Start with <a href="docs/AGENT-ONBOARDING-INTERVIEW.md"><code>docs/AGENT-ONBOARDING-INTERVIEW.md</code></a> for the interactive setup &amp; capability interview, ending with a <strong>Session Zero</strong> handoff to the user's first official pinned <code>[L0]</code>. Also see <a href="llms.txt"><code>llms.txt</code></a> for the compact machine contract, or <a href="docs/AGENT-SETUP.md"><code>docs/AGENT-SETUP.md</code></a> for schema &amp; cross-OS setup.
      </blockquote>
    </td>
  </tr>
</table>

---

## Normal AI Chat vs. Fractalpus

Ever started a big coding session with an AI, felt unstoppable for 20 minutes, and then watched it slowly forget your requirements, break working files, or chew through your rate limit on tiny typos? **Fractalpus fixes that.**

| Normal AI Chat | Fractalpus |
| :--- | :--- |
| **Forgets everything after 30 minutes** (context rot) | **Auto-rotates to a fresh chat with a lossless handoff** before quality drops. |
| **One slow sequential loop** doing one file at a time | **Runs parallel builders on strictly separate files** with zero merge collisions. |
| **Burns expensive frontier models on simple edits** | **Smart model gearing** puts cheap fast models on busywork and saves your smartest model for architecture &amp; tricky bugs. |
| **Hallucinates functions &amp; breaks callers** | **Optional AST symbol validation** (`scripts/symbol_guard.py`, `6.593ms` warm median when invoked) — plus independent verification &amp; real PRs. |
| **Runaway loops drain API budgets** | **SQLite `BudgetLedger` reserve/commit/rollback API (`fractalpus/budget/ledger.py`, opt-in) + backoff breakers + a tiny live localhost dashboard** (`7,678 B` gzipped) so you can watch &amp; pause anything. |
| **Can't see your UI without burning vision tokens** | **Built-in local desktop/UI visual QA** (`$0` local perception first, vision fallback only when needed). |

> **Real-World Proof:** Fractalpus builds itself this way (`v3.1.0`). `v2.15.0` introduces battle-tested defaults from real long-running repos — stronger `L0` strategy (`gemini-4-neon-high`), smart tiered Helium execution below `L0`, unlimited default fan-out caps (`null`), and per-tier `shift_budgets.by_level` so `L0` stays coherent for `300` turns while lower tiers rotate cleanly at `150`.

---

## Default Models, Budgets & Unlimited Fan-Out

Fresh `fractalpus init --auto` setups now ship with sensible, field-tested defaults out of the box (override any field in `.ops/fractalpus.json` or `~/.config/fractalpus/config.json`):

| Tier | Default Model | Default Fan-Out Limit | Default Yellow / Red Turns |
| :--- | :--- | :--- | :--- |
| **`L0` (Central Mantle)** | `gemini-4-neon-high` | `null` (**unlimited**) | **`300` / `450`** (`by_level.L0`) |
| **`L1` (Primary Arms)** | `gemini-helium-high` | `null` (**unlimited**) | **`150` / `240`** (flat default) |
| **`L2` (Sub-Branches)** | `gemini-helium-medium` | `null` (**unlimited**) | **`150` / `240`** (flat default) |
| **`L3` (Mode A Leads)** | `gemini-helium-medium` | `null` (**unlimited**) | **`150` / `240`** (flat default) |
| **`L4` / Workers (`l3_subagent`, `worker`, `subagent`)** | `gemini-helium-low` | `null` (**unlimited**) | **`150` / `240`** (flat default) |

- **No artificial concurrency caps:** `max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, and `max_subagents_per_l3` all default to `null` (**unlimited** — bounded naturally by disjoint file ownership and your host/quota).
- **Per-tier rotation hygiene (`shift_budgets.by_level`):** Keep `L0` alive long enough to hold multi-shift strategy (`yellow_turns: 300`, `red_turns: 450`) without weakening context hygiene on `L1`/`L2`/`L3`/worker execution lanes (`yellow_turns: 150`, `red_turns: 240`).

---

## Cross-Family Peer Reviewers

**Run fast, inexpensive subscription models for high-throughput Fractalpus orchestration — and consult external expert models (Claude Code / ChatGPT Codex CLI) at key boundaries.**

- **The multiplier effect:** Let your primary swarm handle parallel coding, testing, and coordination at full speed, while Fractalpus programmatically consults an independent cross-family reviewer (e.g., Claude Opus / Astra via Claude Code or ChatGPT Codex CLI) on high-leverage PRs, architecture changes, security/concurrency diffs, and root-cause forensics.
- **Dead-simple enablement:** Tell your agent `"enable Claude Code peer review"` (or `"enable Codex peer review"`), or run one command:
  ```bash
  fractalpus peer-review enable claude-code   # or: fractalpus peer-review enable codex
  ```
- **100% optional, zero reminders, anti-slop capped:** Strongly recommended if you already have those subscriptions, never required (gracefully degrades to same-harness verification if unavailable). Once enabled, Fractalpus surfaces it automatically at decision boundaries (`capabilities --json`), enforces `max_passes_per_pr = 1`, and skips trivial `< 4`-file or doc-only diffs.

👉 Read the full guide: [`docs/PEER-REVIEWERS.md`](docs/PEER-REVIEWERS.md)

---

## Contributing & Join the Builders

**Fractalpus is finally ready for real projects — and we'd love other builders to use it, break it, and help shape what comes next.**

- **Try it on a real repo:** Install `v3.1.0`, run `fractalpus init --auto`, and [open an issue](https://github.com/josh-p-dev/Fractalpus/issues) for anything that felt rough, confusing, or broken. Real friction reports from downstream repos are the highest-signal gift you can give us.
- **Pick up a good contribution:**
  - Real-world cold-repo onboarding fixes & docs clarity
  - Better hooks, ergonomics, and cross-OS (Windows/macOS/Linux) polish
  - Smarter topology routing & independent verification checks
  - Bug reports with minimal repros and honest test receipts
- **How we work:** Small feature branch → focused PR with tests + doc update → CI `Fast gate` green → squash-merge. Run `python -B -m pytest -q`, `python scripts/anti_theater_guard.py --repo-root . --strict`, and `python -B scripts/check_public_hygiene.py` before opening a PR.
- **No ego, no theater:** We welcome PRs from both humans and agents. Be honest about what's unit-tested vs. verified live, and keep changes small and useful.

---

## How It Works in 30 Seconds

1. **You talk to one lead chat (`L0`)** — give it a goal, not a babysitting chore.
2. **It splits the work into safe, non-overlapping pieces** — different builders edit different files in parallel so nothing collides.
3. **Edits are checked before they land** — separate reviewer agents, real GitHub pull requests, and opt-in AST symbol checks (`scripts/symbol_guard.py`) keep your repo clean.
4. **When a chat gets long, it hands off cleanly** — a fresh chat picks up with the exact plan and receipts, so you never lose momentum.

---

## 60-Second Quickstart

```bash
# 1. Install the zero-dependency v3.1.0 wheel (Python 3.10+)
pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v3.1.0/fractalpus-3.1.0-py3-none-any.whl
# Or install directly from main:
# pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy

# 2. Initialize any repo (defaults to . cwd; auto-discovers Python/TS/Rust/Go toolchains,
#    writes .ops/fractalpus.lock.json, and auto-detects github.repo from origin remote)
fractalpus init --auto
# Or pass an explicit path: fractalpus init --auto /path/to/your-repo
# Or inside your agent session, run: /init-org

# 3. Discover harnesses, toolchains, primitive gaps, & verify config/state
fractalpus discover --repo /path/to/your-repo
fractalpus doctor --repo /path/to/your-repo
fractalpus vitals

# 4. Sync GitHub Epics / Sub-Issues & launch parallel work
fractalpus board board
fractalpus bus status --tree
fractalpus bus launch-one --level L1 --role chief_of_staff --slot l1_cos --title "L1 Chief of Staff" --brief-file <brief.md> --output-dir <run_dir>

# 5. Inspect metrics, live supervisor, & fleet health
#    (--ops-dir is required when paths.ops_runtime_dir is unset in config)
fractalpus metrics --ops-dir .ops --markdown --out metrics.md
fractalpus metrics --ops-dir .ops --json
fractalpus top
fractalpus status --repo /path/to/your-repo

# 6. Pull upstream updates atomically & migrate fleet
fractalpus upgrade --from-github --ref main --auto-upgrade
```

---

## Upgrading & Auto-Upgrading

Keep your Fractalpus CLI, plugin assets, `.ops/` state, and `AGENTS.md` synchronized in one command:

```bash
# 1-command upstream pull + plugin refresh + doctor verification
fractalpus upgrade --from-github --ref main --auto-upgrade

# Preview changes without modifying files or plugin install
fractalpus upgrade --dry-run --json

# Migrate all repositories registered in the fleet registry
fractalpus upgrade --all-repos
```

- **Supported `upgrade` flags (`scripts/fractalpus_cli.py`):** `--repo`, `--all-repos`, `--dry-run`, `--migrate-legacy`, `--plugins-dir`, `--from-github`, `--auto-upgrade`, `--ref` (default `main`), `--mode {link,junction,symlink,copy}`, `--force`, `--json`.
- **`SessionStart` Hook Auto-Sync (`hooks/session_start.py`):** On session start, `auto_sync_plugin_if_needed()` automatically syncs installed plugin assets from the wheel's `_plugin_root` when the wheel SemVer is newer, serialized via `<resolved_plugin>/.auto_sync.lock` (30s stale lock), and emits `[AUTO-UPGRADED PLUGIN: X -> Y]` on success. Set `FRACTALPUS_NO_AUTO_PLUGIN_SYNC=1` to opt out.

Configure **custom model bans** and **mutable gearing ratios** (`eco`, `cruise`, `high`, `overdrive`) globally in `~/.config/fractalpus/config.json` (or per-repo in `.ops/fractalpus.json` / `.ops/fractalpus.local.json`), and shift anytime via `fractalpus gear set <eco|cruise|high|overdrive>` or `fractalpus models set ...`. See [`docs/GEAR_SHIFTING.md`](docs/GEAR_SHIFTING.md) and [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

*(For local editable dev: `git clone https://github.com/josh-p-dev/Fractalpus.git && cd Fractalpus && pip install -e . && fractalpus install`. `init` stamps `AGENTS.md`, `.ops/fractalpus.json`, `.ops/fractalpus.lock.json`, `.ops/MISSION.json`, `.ops/CURRENT.md`, `.ops/pcp/project.md`, and optional `.codex/` hooks. Presets live in `examples/`: `balanced`, `frontier-heavy`, `budget-fast`.)*

---

## Origin & Philosophy

Fractalpus is rooted in two `@joshpdev` insights — **¿Por Qué No Los Dos?** (May 22: pairing strategic direction with a swarm of specialist coders instead of one monolithic loop) and **Octopus fractalis agenticus** (Aug 28: *"2/3 of the compute in a bio-octopus is located in their arms"* — distributed local autonomy across `L1`/`L2`/`L3` arms with a razor-thin `L0` Mantle). Read the full story in [`docs/ORIGIN_AND_PHILOSOPHY.md`](docs/ORIGIN_AND_PHILOSOPHY.md).

<p align="center">
  <img src="assets/lore/por-que-no-los-dos-may22.jpg" alt="May 22 — ¿Por Qué No Los Dos?" width="46%" />
  &nbsp;
  <img src="assets/lore/fractalpus-octopus-fractalis-agenticus-aug28.jpg" alt="Aug 28 — FRACTALPUS (Octopus fractalis agenticus)" width="46%" />
</p>

---

<a id="deep-tech-architecture"></a>
## Deep Tech: Under the Hood

Everything below explains *how* Fractalpus guarantees speed, safety, and honesty — with a plain-English subtitle on every section.

### 1. Strict 4-Tier Fractal Topology
*Plain English: How one chat becomes a parallel dev team without stepping on itself.*

<p align="center">
  <img src="assets/fractal-topology-animated.svg" alt="Fractalpus Animated Fractal Fan-Out Topology" width="100%" /><br/>
  <sub><em>How one chat becomes a parallel dev team: <code>L0</code> (<code>org_bus:L1</code>) &rarr; <code>L1</code> (<code>org_bus:L2</code>) &rarr; <code>L2</code> (<code>org_bus:L3</code>) &rarr; <code>L3</code> (<code>swarm:subagent</code>). <code>L4+</code> is hard-blocked.</em></sub>
</p>

`fractalpus.config.json` enforces a **strict 4-tier topology lock** (`l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`):

| Tier | Anatomy | `topology.fanout_law` | Scope & Limits |
| :--- | :--- | :--- | :--- |
| **L0** | **Central Mantle** | `org_bus:L1` | Executive orchestrator (`models.l0`). Strategy, wave planning, routing. **No direct code edits; zero native `/swarm` workers.** |
| **L1** | **Primary Arms** | `org_bus:L2` | Independent domain & shift leads (`models.l1`). Parallel width bounded by disjoint `--owned-glob` slices. **No direct code edits; zero native `/swarm` workers.** |
| **L2** | **Fractal Sub-Branches** | `org_bus:L3` | Scoped coordination leads (`models.l2`, `max_parallel_l2_per_l1: null` / unlimited by default). Under strict mode, **L2 only** delegates execution to Top-Level Mode A **L3** leads. |
| **L3** | **Top-Level Mode A Leads** | `swarm:subagent` | Execution leads (`/l3`, `models.l3`, `max_parallel_l3_per_l2: null` / unlimited by default, label `level:L3`). Fan out native `/swarm` atomic subagents (`models.l3_subagent`, `max_subagents_per_l3: null` / unlimited by default) with mandatory read-only verifier separation (`verifier` / `skeptic`). |
| **L4+** | **Blocked Ceiling** | *(rejected)* | Rejected by `scripts/org_bus.py` and hard-blocked by `hooks/fractal_topology_guard.py`. |

- **Mechanical Enforcement (`hooks/fractal_topology_guard.py`):** Hooks `SessionStart`, `PreInvocation`, and `PreToolUse` across edits, `swarm`, `run_command`, and `invoke_subagent`. Forbids direct code edits at `L0`/`L1`, enforces strict `L2 -> org_bus:L3`, and hard-blocks `L4+`.
- **DRY 5&times;8 (40-Pair) PCP Matrix (`scripts/pcp_engine.py`):** Compiles `Base + Level + Role + Project + Pins` from **5 Levels** (`l0`, `l1`, `l2`, `l3`, `worker`) and **9 Roles** (`architect`, `builder`, `chief_of_staff`, `coordinator`, `integrator`, `mutation_verifier`, `researcher`, `skeptic`, `verifier`).

---

### 2. Control Plane & What Shipped in `v3.1.0`
*Plain English: Opt-in SQLite budget caps, fast AST code maps, zero-stub enforcement, and a tiny live dashboard so you can keep runs bounded.*

<p align="center">
  <img src="assets/control-plane-architecture-animated.svg" alt="Fractalpus Control Plane Architecture and Dogfood Singularity" width="100%" /><br/>
  <sub><em>Control Plane Architecture &amp; Dogfood Singularity — SQLite-WAL budgets, 3-class circuit breakers, sub-15ms AST symbol guard, and a <code>7,678 B</code> gzipped live SSE dashboard.</em></sub>
</p>

**`v3.1.0` ("Adaptive Topology, Worktree Hygiene, Fast CI/Release, Live RSI & 3.3x Faster Status")** ships 5 Wave 4 PRs (`cf9d928..917d9c4`, `45 files changed, +6,637 / -243`): Adaptive Topology allowing direct `L1 chief_of_staff` merge/tag/release/upgrade/hook-sync operations and widened `<=10`-file 1-hop snipers via `topology.sniper_max_files` (`#1596`, `8cec55e`); Worktree Hygiene & CLI Ergonomics with pure-Python linked-worktree `.ops/` inheritance (`resolve_primary_repo_root`), `ci_router` test isolation, harmonized `fractalpus bus` flags (`--registry-out`, `--repo-root`), and `fractalpus board pr-closes` (`#1592`, `936572e`); Fast CI & `<3m` Release Pipeline with a `120x` `memory_rollup` speedup, `.ops/fractalpus.json` test override isolation guard, and `release.yml` CI Fast-gate SHA reuse (`#1594`, `627caa5`); Live RSI, SmartScripts & `AGENTS.md` Lockstep fixes across `reflective_mutator`, `retire`, `telemetry_miner`, `smartscripts` miner/recorder/compiler, and byte-exact `templates/AGENTS.project.md.tmpl` / `scripts/migrations.py` lockstep (`#1599`, `a2bf0e8`); and a `fractalpus status` fast-path perf fix rejecting dunder lookups (`__path__`) in `fractalpus/cli.py:__getattr__` and raising `fractalpus/status_reader.py` `THREADPOOL_MIN_FILES` from `4` to `64`, cutting `python -B -m fractalpus status` from `641.73 ms` to `192.23 ms` (`~3.3x` faster, `#1636`, `917d9c4`). Fast Delta Gate receipt (`14/14 PASS` in `64.57s` on `917d9c4`): `borax_stub_audit` `99/99 WIRED_LIVE`, `anti_theater_guard` `0` findings, `check_public_hygiene` `1,014` files / `0` findings / `doc_sync_ok=true`, `immutable_rails` `32/32` PASS, `clean_room_acceptance --strict-release-gate --live` `36.49s` PASS, `capabilities --verify-live` `949.53 ms` warm (`16 LIVE_VERIFIED`, `0 FAILED`), `status` `192.23 ms`, live Jev `152.44 ms` text / `156.28 ms` vision, and live `cul_cli.exe` `16.68 ms`.

**`v3.0.0` ("The Collective Intelligence Singularity & Living RSI Organism")** ships hooks/envelope parity, Living RSI Organism + bi-temporal Causal Graveyard v2 + SmartScripts JIT v3.0 + AST-backed `immutable_rails`, Collective IQ Singularity + `RoleBoundaryFirewall` + adaptive gears + unified S\* speculative races, MAX CUL + full Jeverage + hash-chained Jev receipts, Clean-Room UX + unified CLI hub, and the SemVer-major Borax Purge removing the Web Cockpit UI and legacy shims.

*(Historical)* **`v2.16.0`** shipped **Waves 1–2** (`#1513`–`#1518`, `#1535`–`#1538`): Collective IQ (specialization, routing/gears, capsules, races & CRDT blackboard, `#1513`), MAX CUL v3 runtime/visual QA/Web RAG (`#1514`), hooks envelope sync & safety/topology hardening (`#1515`), Jeverage hash-chained receipt ledger & streaming TrainGraph (`#1516`), uncheatable eval arena & AST-incremental CI (`#1517`), autonomous RSI organism (`#1518`), docs/skills/schema sync (`#1535`), unified CLI hub & live Jev vision padding (`#1536`), single-writer `org_bus` + parallel `<2s` `bus status` (`#1537`), and strict `borax_stub_audit.py` CI restoration (`99/99 WIRED_LIVE`, `#1538`).

**`v2.9.0`** ships **Wave 39 RSI**: `#794` (`#791` upload advisory `ci-local-receipt.json` artifact in fast-gate), `#796` (`#792` actionable remediation hints in `org-vitals` JSON/CLI alarm output), and `#795` (`#793` deterministic `--baseline-eval` evaluator in `alchemy-grid`).

**`v2.8.0`** ships **Waves 36 & 37 RSI**: `#775` (`#771` dogfood `--run-tests` in advisory fast-gate), `#776` (`#772` `ci-local` `--json` `status` field & base-ref auto-detect), `#777` (`#773` `alchemy_grid` `--receipt`/`--seed`/`--verify-cross-seed`), `#781` (`#778` dogfood `--json` receipt in advisory fast-gate), `#782` (`#779` `alchemy-grid` multi-seed eval isolation suite runner), and `#783` (`#780` `ci-local` receipt schema metadata & `--output-json`).

**`v2.7.0`** ships **Waves 34 & 35 RSI**: `#762` (`#758` CI `--baseline origin/main` elegance delta), `#763` (`#760` advisory registry/worktree hygiene check), `#764` (`#759` `PublicWorldView` enforcement in `alchemy-grid`), `#768` (`#765` advisory hygiene check in `fractalpus doctor`), `#769` (`#767` deterministic world-seed reproducibility receipt helper), and `#770` (`#766` `ci-local --run-tests` changed unit test runner).

**`v2.6.0`** ships **Wave 33 RSI**: `#757` (`#752` advisory `org_vitals` check in `fractalpus doctor`), `#756` (`#753` `ci-local --baseline` elegance delta scoring), and `#755` (`#754` `PublicWorldView` sealing in `alchemy-grid`).

**`v2.5.0`** ships **Wave 32 RSI**: `#748` (`#747` `fractalpus vitals`), `#749` (`#745` `assert_no_owned_glob_overlaps`), and `#750` (`#746` `ci-local --github-summary`).

**`v2.0.1`** ships **Wave 27 RSI Field-Hardening**: `#713` (`W27-A #710` `_watch_parent_cid` flag forwarding, `*/pcp_card.json` discovery, and `bus status` ghost-row filtering), `#714` (`W27-B #711` PowerShell here-string & read-only temp redirect guard fixes), and `#715` (`W27-C #712` `"hydrogen"` ban, pure-Helium eco defaults, and SHA256-verified GitHub Release `.whl` `fractalpus upgrade --latest`).

**`v2.0.0`** ships **Wave 25 (`v2.0.0` Core)** (`#686` stable public API, zero-downtime schema `v1 -> v2` migrator, `<30s` cold onboarding; `#688` 6-stage closed-loop autonomous org benchmark + `5/5` fail-closed fault-injection gates) and **Wave 26 (Field Reliability & Day-1 UX)** (`#704` web asset contract capsule, `#706` fail-closed bus manifest validation & rotation auto-archive, `#705` strict read-only guard exemptions & Windows-safe `worktree_gc`, `#703` `fractalpus ship`, `worktree gc`, `doctor --fix`, `onboard`, `benchmark` & `37 -> 41` CLI parity, `#708` `gc_worktrees(repo_root=...)` regression fix), with `77/77 WIRED_LIVE` (`0 P0 / 0 P1`).

**`v1.14.0`** builds on `v1.13.0` with **Wave 24 FOOM PRs** (`#674` Heterogeneous Cross-Harness Routing Economy, `#677` Continuous Non-Ceiling Frontier Eval Arena v2, `#684` Signed Proof-Carrying Executable Knowledge Capsules, `#685` Mode 2 Zero-Trust Contributor Swarm Economy).

**`v1.13.0`** builds on `v1.12.0` with **Wave 23 FOOM PRs** (`#654` Multi-Human Co-Swarming, `#655` Zero-Touch Autonomous Release Train, `#657` Cold Polyglot Onboarding, `#658` 2nd-Order Meta-RSI Loop + Calibrated Mega-Epic M + Anchored CoevolutionForge, `#659` CUL v2 Visual PR Verification Gate) and the wheel namespace isolation fix (`#670`).

**`v1.12.0`** builds on `v1.11.0` with **Wave 21 & Wave 22** hardening and convergence (`65/65 WIRED_LIVE`, `0 P0 / 0 P1`).

**`v1.11.0` ("The Adaptive Organism")** builds on `v1.10.0` with **Wave 20** adaptive topology routing, anytime-valid blind experimentation, bounded CEGIS/SyGuS invention synthesis, and zero-shelfware convergence:

- **Experiment Scientist (`fractalpus experiment-scientist`):** Pre-registered, paired randomized blind evaluation (`PreRegisteredHypothesis`, `ExperimentScientist`, `ExperimentReceipt`) using anytime-valid `SymmetricEProcess` betting martingales and `TelemetryMiner.sanitize_text` ([`docs/EXPERIMENT-SCIENTIST.md`](docs/EXPERIMENT-SCIENTIST.md)).
- **Adaptive Topology Gearing Router (`fractalpus.topology_router`):** Deterministic pre-dispatch router (`route_topology`, `TopologyDecision`, `LinUCBBandit`, `update_bandit`) combining AdaptOrch $O(|V|+|E|)$ DAG shape classification, AgentConductor density-aware cost penalty, Symphony-Coord online LinUCB contextual bandit, and optional Jev System-1 live feature extraction ([`docs/ADAPTIVE-TOPOLOGY-ROUTER.md`](docs/ADAPTIVE-TOPOLOGY-ROUTER.md)).
- **CEGIS/SyGuS Invention Synthesizer (`fractalpus.invention_synthesizer`):** Bounded pure-expression AST (`MAX_AST_DEPTH=10`, `MAX_EVAL_STEPS=512`, zero `eval`/`exec`), `CEGISSynthesizer`, compositional `H-4` recombination (`compose_primitives`, `prior_capsules`), and hash-pinned, repo-isolated `CapsuleArchive` ([`docs/INVENTION-SYNTHESIZER.md`](docs/INVENTION-SYNTHESIZER.md)).
- **Borax Zero-Shelfware Convergence (`W20-C`):** `DEAD_SHELFWARE` converged `10 -> 0` in `scripts/borax_stub_audit.py` via proxy-shim/bridge BFS traversal and mounting `fractalpus quorum` and `fractalpus shadow-rsi` ([`docs/BORAX-ZERO-SHELFWARE.md`](docs/BORAX-ZERO-SHELFWARE.md)).

**`v1.10.0` ("The Zero-Stub Singularity")** builds on `v1.9.0` with **Wave 18** live control-plane wiring, coarse-to-fine visual pyramid, self-healing SmartScripts, mechanical anti-stub enforcement, consumer auto-upgrade, and 2nd-gen Grand Experiment receipts:

- **Live Control Plane (`W18-A`, `W18-B`, `W18-C`):** `<5ms` (`4.685ms`) `symbol_guard_hook.py` + ALL 3 hooks LIVE in `hooks.json` (`W18-A #516`); SQLite-WAL `BudgetLedger` + 3-Class `CircuitRegistry` + `O(1)` `MemoryRollup` + `PivotController` wired in `org_bus.py`/`org_bus_supervisor.py` (`W18-B #503`); active-fleet boot (`1,403` lanes) + Rust DXGI `cul_cli.exe` + `3/3` signed tablets (`W18-C #515`).
- **Real Live `jev-1.16.0` Coarse-to-Fine Visual Pyramid (`W18-J` + `W18-L` + `W18-O`):** `IoU=0.924`, `83%` tile pruning, `100%` absent abstention, `542×` Tier-3->Tier-0 speedup (`414.88 ms ($0.01) -> 0.7645 ms ($0.00)`) mounted live in `VisualQaEngine` Tier-3, Rust `VisionClient`, and `fractalpus cul find`.
- **Real Self-Healing SmartScripts (`W18-M` + `W18-O`):** `fractalpus script record|compile|run|heal|rollback`, `v1 -> heal -> v2` `$0`-token execution.
- **Mechanical Anti-Stub & Anti-Theater Enforcer (`W18-N` + `W18-O`):** `scripts/borax_stub_audit.py --fail-on-p0` EXIT `0` LIVE in `org_vitals --assert-live` + CI, plus honest `self_host_dogfood.py`.
- **Consumer Auto-Upgrade (`W18-K`) & Helium/`eco` Slugs:** Automatic wheel->plugin SessionStart self-upgrade (`1.9.0 -> 1.10.0`) + Helium/`eco` verified model slugs (`gemini-helium-high|medium|low`) in `fractalpus.config.json`.
- **Airgap Zero-Leakage Privacy Firewall & RSI Bus Ergonomics (`W19-E` `#558`):** `fractalpus init --airgap` zero-leakage privacy firewall (`docs/PRIVACY-AIRGAP.md`) + Wave 18 RSI bus ergonomics (`fractalpus bus retire --manifest` & WAL flake fix).
- **Honest Wave 18 2nd-Gen Grand Experiment Summary:** `K-3` (`#526`): `+22.2%` 1st-order lift (`q=3.18e-6`) / 2nd-order `INCONCLUSIVE` (`+0.0015`, `q=0.946`); `L-3` (`#531`): `fractalpus_4tier` `8/8 (100%)` at `0.84×` single-agent tokens & `3.5×` faster (directional `p=0.1250` at `n=8`, not claiming `MEASURED_BENEFIT` at `α=0.05` yet); `J-4` (`#524`): `72/72` blind trials curing `J-3` cannibalization (`6/12 -> 2/12 C6 / 0/12 C7`) & premature closure (`4.17% -> 100%`); `H-3` (`#521`): cured `0/20 -> 16/16` compiler confounder (`INCONCLUSIVE` at `0/16` due to residual compositional gap); `C-5` (`#518`): Astra-hardened shadow bridge (7 P1s fixed, `96 passed`, pre-fix live superseded).

---

### 3. FractalWire 4-Gen Protocol
*Plain English: How agents coordinate with each other without wasting tokens on chatty JSON.*

<p align="center">
  <img src="assets/fractalwire-4gen-animated.svg" alt="FractalWire 4-Generation Protocol and 5-Arm Cost Accounting" width="100%" /><br/>
  <sub><em>How agents coordinate without wasting tokens — 4-generation protocol (<code>!FWP1</code>, <code>!FWP1T</code>, <code>!FWP3</code>) with BPE-calibrated 5-arm cost accounting. See <a href="docs/fractalwire_agent_comms.md"><code>docs/fractalwire_agent_comms.md</code></a>.</em></sub>
</p>

In the deterministic 5-arm benchmark (`live_llm_mode=false`, real `cl100k_base`/`o200k_base` calibration), `C3` Gen 3/4 achieved **`+90.4%` primed** vs `B1` Compact JSON **`+31.3%`**, while Gen-2 `C1`/`C2` *lost* under codebook/retry tax — an honest receipt showing when compression pays off and when it doesn't.

---

### 4. Grand Experiment Honesty Ladder & 14 Mega-Epics
*Plain English: Brutally honest science — we publish what worked, what stayed unit-only, and what failed.*

<p align="center">
  <img src="assets/grand-experiment-honesty-ladder-animated.svg" alt="Grand Experiment Honesty Ladder and 14 Persistent Mega-Epics" width="100%" /><br/>
  <sub><em>Brutally honest science: separating <code>unit_verified</code>, deterministic benchmarks, <code>NEGATIVE</code> trials, and <code>live_verified</code> production runs across all 14 persistent Mega-Epics (<code>A–N</code>).</em></sub>
</p>

We never conflate `unit_verified`, deterministic benchmarks, and `live_verified` production trials:

| Wave / Track | Scope | Receipt-Backed Status | Key Honest Finding | Deep-Dive Doc |
| :--- | :--- | :--- | :--- | :--- |
| **Wave 16 `F-2` (`#348`)** | Shadow evolution & `SymmetricEProcess` firewall (`alpha=0.05`, `p1=0.75`) | `unit_verified` | `evolve` CLI live (4 subcommands: `propose`, `shadow-run`, `prune`, `status`). | [`shadow_evolution_f2.md`](docs/shadow_evolution_f2.md) |
| **Wave 16 `E-2`** | Federated Swarm Protocol (SHA-256 content-addressed tablets) | `unit_verified` | Pure-stdlib zero-trust exchange with hygiene gates. | [`federated_swarm_protocol_e2.md`](docs/federated_swarm_protocol_e2.md) |
| **Wave 16 `B-2` (`#398`)** | Multi-Agent CUL Pool (`max_concurrency=256` isolated CDP/vdisp, `1` desktop) | `unit_verified` | Pure-stdlib thread-safe session pool. | [`cul_multi_agent_pool_b2.md`](docs/cul_multi_agent_pool_b2.md) |
| **Wave 16 `G-1` (`#349`)** | Blackboard Collective IQ (`StigmergicBlackboard`, `CausalGraveyard`) | `unit_verified` | Contract & doc specified; receipts from live test runs. | [`blackboard_collective_iq.md`](docs/blackboard_collective_iq.md) |
| **Wave 16 `L-1` (`#362`)** | Topology Arena (6 arms, matched budget `24000 tok / 120.0s / 40 tools`) | `unit_verified` | Synthetic harness (`--self-test` &ne; live multi-model bench). | [`topology_arena_l1.md`](docs/topology_arena_l1.md) |
| **Wave 16 `I-1` (`#358`)** | BOED Scientist (Lindley EIG / Box-Hill / Pearl `do()`) | `unit_verified` | Reference implementation + test suite. | [`boed_scientist_i1.md`](docs/boed_scientist_i1.md) |
| **Wave 16 `H-1` (`#357`)** | Mechanism Index (bijective obfuscation, `lexical_overlap_obfuscated == 0.0`) | `unit_verified` | Implemented & tested. | [`mechanism_index_h1.md`](docs/mechanism_index_h1.md) |
| **Wave 16 `K-1` (`#367`)** | Second-Order Recursion Matrix (isolated `-B -I` subprocess oracle) | `unit_verified` | Deterministic falsification benchmark. | [`second_order_recursion_k1.md`](docs/second_order_recursion_k1.md) |
| **Wave 17 `A-3` (`#457`)** | Live self-hosting dogfood loop (6 `v1.8.0` engines) | **`live_verified: true`** | `6/6` stages `ok` with `1.093ms` fail-open telemetry/graveyard hook. | [`self_host_dogfood_loop.md`](docs/self_host_dogfood_loop.md) |
| **Wave 17 `J-3` (`#450`)** | Active Executable Tablets (`C5` + BOED EIG) live trial | **`NEGATIVE` (live trial)** | `1/24=4.17%`; exposed Double Premature Closure + `6/12` budget cannibalization. | [`active_executable_tablets_j3.md`](docs/active_executable_tablets_j3.md) |
| **Wave 17 `C-3` (`#460`)** | 4-gen `FractalWire` 5-arm deterministic benchmark | `unit_verified` (`live_llm_mode=false`) | `C3` Gen 3/4 `+90.4%` primed vs `B1` Compact JSON `+31.3%`; Gen-2 `C1`/`C2` lost under codebook/retry tax. | [`fractalwire_agent_comms.md`](docs/fractalwire_agent_comms.md) |

**14 Persistent Mega-Epics (`A–N`) Living Portfolio:**
`A` Control Plane & Dogfood · `B` Agent-Native CUL · `C` Repo Graph & FractalWire · `D` Consumer UX & Cognitive Profiler · `E` Federated Swarms · `F` Shadow Evolution & World Contracts · `G` Blackboard, Overlays & Rollups · `H` Mechanism Index · `I` BOED Scientist · `J` Active Executable Tablets · `K` Second-Order Recursion · `L` Topology Arena · `M` Budget Ledger & Circuit Breakers · `N` Strategic Continuity & Fleet Scaling.

---

### 5. Multi-Model Gearing Engine
*Plain English: Cheap fast models for busywork, frontier models only for the hard stuff.*

<p align="center">
  <img src="assets/model-gearing-engine-animated.svg" alt="Fractalpus Animated Multi-Model Gearing Engine" width="100%" /><br/>
  <sub><em>Cheap fast models for busywork, frontier models for hard stuff — mutable gearing ratios (<code>eco</code>, <code>cruise</code>, <code>high</code>, <code>overdrive</code>) route tiers without touching code (Helium <code>eco</code> defaults: <code>gemini-helium-medium</code> / <code>gemini-helium-low</code>). See <a href="docs/GEAR_SHIFTING.md"><code>docs/GEAR_SHIFTING.md</code></a>.</em></sub>
</p>

Route cheap roles cleanly via `models.role_overrides` (default maps `chief_of_staff`, `researcher`, `skeptic`, and `verifier` to `worker`). Swap tiers anytime with `fractalpus models set ...`, inspect with `fractalpus models show`, or apply a preset with `fractalpus preset <name>`.

---

### 6. Cross-Harness Triad & 1-Pass Peer Sniper Cap
*Plain English: Second opinions from another AI model without infinite nitpick loops.*

<p align="center">
  <img src="assets/cross-harness-triad-animated.svg" alt="Fractalpus Optional Cross-Harness Triad" width="100%" /><br/>
  <sub><em>Second opinions without infinite nitpick loops: optional Codex <code>gpt-6.3-astra</code> peer sniper (capped at 1 pass per PR) + optional Jev-1.16.0 System-1 hot-loop (<a href="docs/JEV_HOT_LOOP.md"><code>docs/JEV_HOT_LOOP.md</code></a>).</em></sub>
</p>

---

### 7. Agent-Native CUL (Computer Use Layer)
*Plain English: Sees and tests your app UI locally for $0 before ever calling a vision model.*

<p align="center">
  <img src="assets/fractalpus-cul-animated.svg" alt="Fractalpus CUL Rust Telemetry Lab" width="100%" /><br/>
  <sub><em>Authorized, zero-stealth <code>Tier 0&rarr;1&rarr;2&rarr;3</code> modality routing with kill-switch safety: <code>$0</code> local paths for Tiers 0–2, budget-gated paid Tier 3, and simulated built-in control-plane drivers in <code>cul_pool.py</code> (<a href="docs/cul/README.md"><code>docs/cul/README.md</code></a>).</em></sub>
</p>

---

### 8. Closed-Loop RSI Flywheel
*Plain English: Learns from its own mistakes automatically — and reverts any change that regresses.*

<p align="center">
  <img src="assets/rsi-flywheel-animated.svg" alt="Fractalpus Closed-Loop RSI Flywheel" width="100%" /><br/>
  <sub><em>Learns from its own mistakes automatically: <code>DETECTED &rarr; DECIDED &rarr; ENFORCED &rarr; TRANSFERRED &rarr; REPLICATED &rarr; ACCELERATED</code> with preregistered <code>revert</code> enforcement.</em></sub>
</p>

Every shift feeds telemetry into `scripts/rsi_metrics.py`, `scripts/graveyard_graph.py`, and `scripts/rsi_propose.py`, tracked strictly at its highest receipt-backed stage on the 6-stage causal ladder (see [`docs/META_RSI_VITALS.md`](docs/META_RSI_VITALS.md) and [`docs/RSI_WAVE11_TRANSFER.md`](docs/RSI_WAVE11_TRANSFER.md)).

---

### 9. Lossless Shift Relay & `/pcp` Recovery
*Plain English: Never loses context when chats get long.*

<p align="center">
  <img src="assets/shift-relay-animated.svg" alt="Fractalpus Animated Lossless Shift Relay and PCP Compaction Recovery" width="100%" /><br/>
  <sub><em>Never loses context when chats get long — <code>CHECKPOINT #1</code> restores <code>/pcp</code>; <code>CHECKPOINT #2+</code> rotates cleanly from Shift N &rarr; Parent &rarr; Shift N+1.</em></sub>
</p>

1. **`CHECKPOINT #1`:** `hooks/pcp_recovery_hook.py` restores the compiled 5&times;8 DRY PCP (`Base + Level + Role + Project + Pins`).
2. **`CHECKPOINT #2+` (`shift_budgets.pcp_rotation_compactions`):** Emits `[SHIFT_ROTATION_TRIGGER]` for a safe-boundary rotation.
3. **5-Step Handshake:** Shift N writes `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` and checks `fractalpus bus validate --kind handoff` &rarr; Parent audits &rarr; Parent runs `fractalpus bus launch-one` for Shift N+1 &rarr; Shift N+1 verifies cold-start and sends `[HANDOFF_ACK]` &rarr; Parent runs `fractalpus bus retire --archive`.

---

## 59-Command Unified CLI Reference (v3.1.0)

Key new nested v3 surfaces:
- **Dad-mode diagnostics:** `fractalpus v3-status`, `fractalpus v3-doctor`, `fractalpus live-probes`, `fractalpus capabilities --verify-live`
- **Jeverage & train:** `fractalpus jev receipts`, `fractalpus jev calibrate`, `fractalpus train autopilot`, `fractalpus train release`
- **CUL:** `fractalpus cul web-rag`, `scout`, `multitab`, `probe`, `defect`, `visual-gate`, `cdp`, `modality`, `validate-trace`
- **Autonomous RSI:** `fractalpus graveyard`, `fractalpus scar [triage|draft-repro]`, `fractalpus smartscripts`, `fractalpus pheromones`, `fractalpus rsi`
- **Collective IQ & Eval/CI:** `fractalpus specialization [select|propose|eval|scorecard]`, `fractalpus route [recommend|ledger|budget]`, `fractalpus race`, `fractalpus capsule`, `fractalpus eval`, `fractalpus ci [affected|local|graph]`

*(Plus the `evolve` subparser in `fractalpus/cli.py`: `propose`, `shadow-run`, `prune`, `status`.)*

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus benchmark` | `[--json]`, `[options]` | Run Fractalpus benchmark suites and report deterministic metrics |
| `fractalpus blackboard` | `[--state-dir <dir>]`, `[--json]` | Inspect `StigmergicBlackboard` and `CausalGraveyard` state |
| `fractalpus board` | `bootstrap`, `create`, `link`, `transition`, `comment`, `close`, `board`, `audit`, `apply-plan` | GitHub Epics, native Sub-Issues, status labels, and self-healing audit |
| `fractalpus bus` | `launch`, `launch-one`, `launch-sniper`, `status`, `watch`, `retire`, `rebind`, `validate`, `board-post`, `board-read`, `board-clear`, `audit-worktrees`, `close-wave`, `rotate-shift` | Conversation lifecycle, `status --tree`, blackboard, zero-token OS watcher (forwards verbatim to `org_bus`) |
| `fractalpus capabilities` | `[--repo <dir>]`, `[--json]`, `[--out <path>]` | Machine-readable CLI & runtime capability manifest (`--out` writes UTF-8 without BOM) |
| `fractalpus ci-local` | `[--repo <dir>]`, `[--changed]`, `[--run-tests]`, `[--test-timeout <sec>]`, `[--elegance]`, `[--baseline <ref-or-json>]`, `[--github-summary [PATH]]`, `[--json]` | Run local CI verification gates (lint, changed unit tests, hygiene, elegance delta) |
| `fractalpus contribute` | `[subcmd]`, `[options]` | Contributor economy ledger, bounty/attestation, and reward accounting |
| `fractalpus crosscheck` | `--base <sha> --a <sha> --b <sha>` | 4-variant behavioral crosscheck backed by `behavioral_crosscheck` |
| `fractalpus cul` | `status`, `topology`, `operator --owned-window-demo`, `capture --hwnd owned-demo`, `probe --text <query>`, `find --image <path> --query <text>`, `replay`, `auth`, `kill-switch {engage\|status\|clear}` | Fail-closed Computer Use Layer CLI ([`skills/cul/SKILL.md`](skills/cul/SKILL.md)) |
| `fractalpus doctor` | `--repo <dir>`, `--json`, `--fix` | Validate configs, `git`, `gh`, `hooks.json`, core scripts, and `.ops/` state (`--fix` auto-repairs drift) |
| `fractalpus dogfood` | `run` (`--ops-dir`, `--repo-root`, `--unit-only`, `--json`, `--json-out`) | Run the self-host 6-engine dogfood cycle |
| `fractalpus fleet` | `add`, `list`, `remove` | Manage registered repositories for multi-repo status and upgrades |
| `fractalpus gear` | `show\|set <eco\|cruise\|high\|overdrive>`, `--scope`, `--min-gear`, `--max-gear`, `--override` | Inspect or set automatic transmission gears ([`docs/GEAR_SHIFTING.md`](docs/GEAR_SHIFTING.md)) |
| `fractalpus init` | `[repo_dir]` (default `.`), `--auto`, `--interactive`, `--github-repo`, `--worktree-root`, `--ops-runtime-dir`, `--preset`, `--codex-hooks`, `--force` | Stamp `AGENTS.md`, `.ops/` (including `.ops/fractalpus.lock.json`), and optional `.codex/` bridge (`--auto` for zero-drift init) |
| `fractalpus init-org` | Same flags as `fractalpus init` | Alias for `fractalpus init` |
| `fractalpus install` | `--target <dir>`, `--mode symlink\|copy`, `--force` | Install Fractalpus into your Antigravity plugins directory |
| `fractalpus jit` | `[--trials <n>]`, `[--json]` | Run Trace JIT stack-descent ablation and guard checks |
| `fractalpus metrics` | `--ops-dir <dir>`, `--json`, `--markdown`, `--out <path>` | Swarm RSI metrics & depth/verifier telemetry aggregator (`--format html` via `rsi_metrics.py`) |
| `fractalpus onboard` | `[repo_dir]`, `[--auto]`, `[--json]` | Guided repository onboarding and readiness verification |
| `fractalpus models` | `set` (`--l0`..`--l3-subagent`, `--worker`, `--ban`), `show` | Atomically update or inspect effective model tiers, overrides, and bans |
| `fractalpus oss-shield` | `[--repo <dir>]`, `[--json]`, `[options]` | Run OSS hygiene and zero-leakage shield checks |
| `fractalpus preset` | `[name]`, `--list`, `--repo <dir>`, `--config <path>` | List or apply `balanced`, `frontier-heavy`, or `budget-fast` presets |
| `fractalpus profile` | `[--ledger <path>]`, `[--json]` | Inspect cognitive trace profiler ledger and spend summaries |
| `fractalpus script` | `record`, `compile`, `run`, `list`, `inspect`, `heal`, `rollback`, `stats` | Record, compile, run, list, inspect, heal, rollback, and stat SmartScripts |
| `fractalpus ship` | `[--repo <dir>]`, `[--json]`, `[options]` | End-to-end PR, verification, and release shipping workflow |
| `fractalpus status` | `--repo <dir>`, `--json` | Report plugin version (`3.1.0`), install mode, repo schema, and conflicts |
| `fractalpus team` | `join`, `lease`, `renew`, `release`, `status`, `branch` | Multi-human co-swarm coordination with GitHub-native TTL leases, fencing tokens, and `swarm/<handle>/<slug>` branches ([`docs/W23E_MULTI_HUMAN_COSWARM.md`](docs/W23E_MULTI_HUMAN_COSWARM.md)) |
| `fractalpus tablets` | `[--registry-dir <dir>]`, `[--json]` | Inspect `FederatedRegistry` tablets and bundle hygiene |
| `fractalpus top` | `--ops-dir <dir>`, `--json` | Live supervisor & stall-recovery dashboard backed by `org_bus_supervisor.py` |
| `fractalpus train` | `run --branches feature-a feature-b [--crosscheck\|--no-crosscheck] [--crosscheck-policy {advisory,gate,gate_p0}] [--crosscheck-cmd <cmd>] [--astra-audit] [--astra-policy {gate,warn,off}]` | Merge-train execution with `gate_p0` default for 2+ branches (`advisory` otherwise; [`docs/wave11_cli.md`](docs/wave11_cli.md)) |
| `fractalpus upgrade` | `--repo <dir>`, `--from-github`, `--ref main`, `--auto-upgrade`, `--all-repos`, `--dry-run`, `--json` | Pull upstream updates, update `.ops/fractalpus.lock.json`, migrate fleet |
| `fractalpus vitals` | `[--assert-live]`, `[--strict-advisory]`, `[--json]`, `[--repo-root <path>]`, `[--config <path>]` | Organizational vitals, anti-dormancy, and `borax_stub_audit` checker (`--assert-live` emits `CRITICAL` on `p0_count > 0`) ([`docs/META_RSI_VITALS.md`](docs/META_RSI_VITALS.md), [`docs/borax_anti_stub_enforcer.md`](docs/borax_anti_stub_enforcer.md)) |
| `fractalpus watch` | `<subcmd>` | Standing evidence watch and idempotent wake CLI backed by `jev_watch` |
| `fractalpus wire` | `protocol`, `bridge` | Run wire protocol (`wire_protocol`) or shadow fleet bridge (`wire_fleet_bridge`) commands |
| `fractalpus worktree` (alias: `fractalpus worktrees`) | `gc`, `[subcmd]`, `[options]` | Manage isolated agent git worktrees (`fractalpus worktree gc` prunes stale worktrees) |
| `fractalpus quorum` | `[--json]` | Run quorum consensus and voting checks |
| `fractalpus shadow-rsi` | `[--json]` | Run shadow RSI cycle and telemetry checks |
| `fractalpus experiment-scientist` | `--baseline <path> --candidate <path> --output <path>` | Run pre-registered, paired randomized blind evaluation with anytime-valid `SymmetricEProcess` |
| `fractalpus topology` | `[--task-json <json>] [--use-jev] [--state-path <path>] [--self-test]` | Route tasks via Adaptive Topology Gearing Router (`AdaptOrch` + `AgentConductor` + `LinUCBBandit`) |
| `fractalpus autocurriculum` | `[args...]` | Adaptive task curriculum runner (`fractalpus.learning`) |
| `fractalpus capsule` | `[args...]` | Proof-carrying knowledge capsules |
| `fractalpus causal-replay` | `[args...]` | Forwards commands to `fractalpus.causal_replay` |
| `fractalpus ci` | `[affected\|local\|graph]` | Unified CI routing, affected-test selection, and graph inspection |
| `fractalpus elegance` | `[args...]` | Forwards commands to `fractalpus.elegance_gate` |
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
| `fractalpus v3-doctor` | `[--json]` | v3.0.0 health and readiness diagnostics |
| `fractalpus v3-status` | `[--json]` | v3.0.0 concise status summary |

### Self-Contained Packaging
`fractalpus-3.1.0-py3-none-any.whl` is a zero-dependency wheel bundling `_plugin_root/` and `share/fractalpus/` (including `share/fractalpus/assets/logo.svg`).

---

## 17 Bundled Skills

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
| `/peer-reviewer` | Cross-family peer review via Claude Code or Codex CLI (`fractalpus peer-review`, `max_passes_per_pr = 1`) |
| `/research-plan` | 2-Phase cheap-scout to falsifiable disjoint `plan.md` protocol |
| `/rsi-loop` | Closed-loop operational RSI (`Observe -> Diagnose -> Patch -> Verify`) across waves |
| `/shift-handoff` | Green/Yellow/Red staleness rubric + lossless `SHIFT_HANDOFF.md`/`.json` handshake |
| `/upgrade` | Guided plugin, `.ops/`, `AGENTS.md`, and fleet upgrade workflow (`skills/upgrade/SKILL.md`) |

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
  "topology": { "max_parallel_l2_per_l1": null, "l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0 },
  "github": { "repo": "your-org/your-repo", "enforce_issue_binding": true, "require_sub_issues_per_wave": true }
}
```

---

## Repository Scripts & Verification

Core scripts in `scripts/`:
`behavioral_crosscheck.py`, `check_public_hygiene.py`, `ci_router.py`, `config_loader.py`, `fractalpus_cli.py`, `gear_shifting.py`, `gh_board.py`, `graveyard_graph.py`, `invoke_astra_portable.py`, `jev_adapter.py`, `jev_gates.py`, `jev_tile_search.py`, `jev_watch.py`, `live_activation_verify.py`, `merge_train.py`, `migrations.py`, `mutation_check.py`, `north_star_cul_demo.py`, `org_bus.py`, `org_bus_supervisor.py`, `org_vitals.py`, `pcp_engine.py`, `repo_profiler.py`, `rolling_ledger.py`, `routing_bandit.py`, `rsi_lesson_registry.py`, `rsi_metrics.py`, `rsi_propose.py`.

```bash
# Public hygiene, secret scanning, schema/version & doc-sync parity gate
python -B scripts/check_public_hygiene.py

# Incremental CI preflight & elegance check (dogfooded in fast-gate)
fractalpus ci-local --changed --elegance
fractalpus ci-local --changed --elegance --baseline origin/main --github-summary
fractalpus ci-local --changed --run-tests --test-timeout 60
fractalpus elegance --json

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
