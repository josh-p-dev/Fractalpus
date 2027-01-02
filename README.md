<p align="center">
  <img src="assets/fractalpus-banner.svg" alt="Fractalpus — The self-evolving multi-tier autonomous engineering organism that builds itself continuously and builds any project you point it at." width="100%" />
</p>

<h1 align="center">Fractalpus</h1>
<p align="center">
  <strong>A self-evolving, multi-tier autonomous engineering organism that builds itself continuously — and builds any project you point it at.</strong>
</p>
<p align="center">
  Turn any coding agent chat into a coordinated, zero-collision parallel engineering team with isolated git worktrees, smart model routing, Ghost Hands desktop/browser automation, lossless shift handoffs, and zero third-party runtime dependencies.
</p>
<p align="center">
  <a href="#license"><img alt="License: MITNC-1.0" src="https://img.shields.io/badge/license-MITNC--1.0-6d28d9?style=flat-square&amp;labelColor=0f172a" /></a>
  <img alt="Version: 5.21.84" src="https://img.shields.io/badge/version-5.21.84-7e22ce?style=flat-square&amp;labelColor=0f172a" />
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-0e7490?style=flat-square&amp;labelColor=0f172a" />
  <img alt="Zero Dependencies" src="https://img.shields.io/badge/dependencies-zero-047857?style=flat-square&amp;labelColor=0f172a" />
</p>

## Onboarding Prompt — Read-Only First, Consent Before Installing

Built as a **native Antigravity plugin** that pairs seamlessly with **cross-family peer reviewers (Codex / Claude Code)** — and adapts cleanly to **Cursor, Windsurf, and Gemini CLI** too. Paste this block into a chat inside your project. It is **100% read-only first**: your agent will inspect your repo, explain what Fractalpus is and how it helps *your* project, interview you, and **wait for your explicit consent** before installing or modifying anything:

Fractalpus's official install process is to give this prompt to whatever AI you already use. Your AI will go step by step explaining how the custom swarm plugin could help with your specific projects. It can automate the whole install and user preference setup flow right from the same chat. It won't install anything until you give explicit consent. it's just that easy ✨

```text
Help me explore and onboard Fractalpus
(https://github.com/josh-p-dev/Fractalpus) for this project.
Do NOT install anything or modify any files yet until I give consent.

First (read-only):
1. Read https://raw.githubusercontent.com/josh-p-dev/Fractalpus/main/llms.txt
   and https://raw.githubusercontent.com/josh-p-dev/Fractalpus/main/docs/guide/AGENT-ONBOARDING-INTERVIEW.md
2. Inspect my current repo, OS, and environment (without changing anything).

Then walk me through onboarding:
1. Explain in plain English what Fractalpus is (how it works natively as
   an Antigravity plugin, how it pairs with peer reviewers like Codex or
   Claude Code, and how it adapts to whatever agent I am using) and
   specifically how it can help THIS project.
2. Run a short interactive interview with me (my goals, comfort/autonomy
   level, model gearing, optional peer reviewers or API keys).
3. Show me the exact release-plugin install plan (never git cloning the
   repo) and WAIT for my explicit consent before installing or modifying
   anything on my PC — then handle setup with me step-by-step.
```

> [!TIP]
> **Already installed?** Run `fractalpus start` for a 60-second offline quickstart (`$0`, zero API keys), or type `/fractalpus` in your agent chat to launch a dedicated project lead.

---

<table>
  <tr>
    <td width="42%" valign="middle">
      <img src="assets/fractalpus-hero.jpg" alt="Fractalpus — Octopus fractalis agenticus" width="100%" />
    </td>
    <td width="58%" valign="middle">
      <p><strong>Single-chat AI coding feels fast for twenty minutes</strong> — then context rots, parallel edits collide, frontier models burn budget on mechanical grunt work, and ambitious builds stall at 60% done.</p>
      <p><strong>Why Fractalpus is different:</strong> it is not just another prompt pack or single-agent wrapper. It is a self-improving engineering organism that <strong>builds itself continuously</strong> through autonomous waves, CI gates, and continuous micro-releases — and applies that exact same machinery to <strong>build any project you point it at</strong>.</p>
      <ul>
        <li><strong>Real parallel teams, zero file collisions</strong> — isolated git worktrees with strict one-writer-per-file ownership and automatic branch-to-PR stream merging.</li>
        <li><strong>Smart model routing</strong> — frontier models plan, review, and verify while faster models execute disjoint slices in parallel (works great even on a $20 plan).</li>
        <li><strong>Adaptive workflows &amp; reusable scripts</strong> — interactive skills inspect your live repo first, and repeated workflows compile into deterministic local SmartScripts.</li>
        <li><strong>Ghost Hands (Default-ON)</strong> — desktop &amp; browser automation with Hybrid Read / Hardware Write that auto-pauses for logins, MFA, CAPTCHAs, and payments.</li>
        <li><strong>Lossless shift handoffs</strong> — fresh sessions pick up cleanly before context decays, with zero third-party runtime dependencies and one-command upgrades.</li>
      </ul>
    </td>
  </tr>
</table>

<p align="center">
  <a href="#manual-github-release-install"><strong>Manual Install</strong></a> &middot;
  <a href="#daily--power-recipes"><strong>Daily &amp; Power Recipes</strong></a> &middot;
  <a href="#how-it-works"><strong>How It Works</strong></a> &middot;
  <a href="#slash-commands"><strong>Slash Commands</strong></a> &middot;
  <a href="#ghost-hands"><strong>Ghost Hands</strong></a> &middot;
  <a href="#share-downstream-feedback"><strong>Share Downstream Feedback</strong></a> &middot;
  <a href="#for-agents--docs"><strong>For Agents &amp; Docs</strong></a>
</p>

## Manual GitHub Release Install

If you prefer installing manually instead of using the 1-click agent prompt above, always install from the official **GitHub Release** wheel — **never** run `git clone` for a user install, and **never** use a bare PyPI package-name install.

```bash
# Install the latest pinned GitHub Release wheel (Python 3.10+, zero dependencies)
pip install \
  https://github.com/josh-p-dev/Fractalpus/releases/download/v5.21.84/fractalpus-5.21.84-py3-none-any.whl

# Install plugin rules, hooks, and skills (use --mode copy on Windows)
fractalpus install --mode copy

# Initialize this repo interactively (autonomy: careful | balanced | high | ultra-aggro)
fractalpus init --interactive

# Verify hooks, rules, and environment health
fractalpus doctor
```

> [!NOTE]
> **Windows PowerShell note:** Use a single line for the wheel install command (`pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v5.21.84/fractalpus-5.21.84-py3-none-any.whl`). Always download from [`releases/latest`](https://github.com/josh-p-dev/Fractalpus/releases/latest) when checking for newer builds.

### Already Installed? 60-Second Quickstart (Offline, $0)

```bash
fractalpus start       # detect local tools, write starter .ops/fractalpus.json, run tour
fractalpus status      # live org state & active shifts
fractalpus demo        # 10-second interactive tour of Fractalpus
fractalpus catalog     # browse executable SmartScripts across bundled packs
```

| Profile | Gear | Parallelism | Autopilot | Auto-Upgrade | Release Train | Ghost Hands |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: |
| `careful` | `cruise` | Conservative (`2` slots) | Off | Off | Off | Off |
| `balanced` *(default)* | `high` | `#unlimited` disjoint | Off | Off | Off | On |
| `high` | `high` | `#unlimited` disjoint | On | Off | Off | On |
| `ultra-aggro` | `overdrive` | `#unlimited` disjoint | On | On | On | On |

> **Upgrade anytime:** `fractalpus upgrade --from-github --ref main --auto-upgrade` (or `--latest` for the newest GitHub Release wheel). Continuous micro-releases ship cleanly to every downstream repo.

---

## Daily & Power Recipes

Once installed, open a fresh chat in your repository (Antigravity, Claude Code, Codex, Cursor, Windsurf, or Gemini CLI) and pick the level that fits your task:

**Beginner — One Command:**

```text
/fractalpus <what you want to build, fix, or ship>
```

**Everyday Workflow:**

```text
/plan <interview repo & lock disjoint Epic plan>
/megaswarm <build & verify slices in parallel>
/anti-monkey-paw <hostile audit for shortcuts>
/guide <inspect live repo & recommend the next command>
/swarm-status <health, active work & blockers>
/update <upgrade cleanly & verify doctor passes>
```

**Power-User & Tokenmaxxer:**

```text
/ambitionmaxx <engage max-ambition standards>
/exorcise <audit repo & purge cruft, stubs, dead rules>
/prompts <browse, inject, or pin Prompt Vault entries>
/setup <configure org, autonomy profile & optional keys>
```

<details>
<summary><strong>Copy-Paste Playbooks: Brownfield, Greenfield, Tokenmaxxer &amp; Exorcism</strong></summary>

**Existing Project (Brownfield — Full Vision to Shipped Reality):**

```text
/fractalpus /ambitionmaxx
@prompt:AmbitionMaxx

Do NOT jump straight into coding. Run the full 4-phase loop on this repo:
1. Phase 1 — Recover Intent & Repo Truth: Run `/exorcise` to purge legacy
   cruft, dead stubs, and artificial caps, and fan out parallel read-only scouts
   to map what works end-to-end vs. what is broken.
2. Phase 2 — Frozen Plan: Run `/plan` to explore frontier unlocks and lock a
   strictly disjoint GitHub Epic & Sub-Issue plan.
3. Phase 3 — Parallel Execution: Run `/megaswarm` to build and verify every
   slice in parallel worktrees and stream-merge green PRs, rotating shifts
   cleanly.
4. Phase 4 — Hostile Audit & Release: Run `/anti-monkey-paw` and verify live
   until cleanly merged. Pause only for logins, MFA, CAPTCHAs, payments, or
   pivots.
```

**New Project (Greenfield — Idea to Shipped Product):**

```text
/fractalpus /ambitionmaxx
@prompt:AmbitionMaxx

Let's take my new project idea from scratch to a shipped product:
1. Run `/plan` to explore high-leverage unlocks and lock my exact vision and
   definition of "done" into a strictly disjoint GitHub Epic & Sub-Issue
   roadmap.
2. Run `/megaswarm` to build and verify every slice end-to-end in parallel
   worktrees (branch -> PR -> green CI -> stream-merge).
3. Run `/anti-monkey-paw` for a hostile quality audit and verify live before
   closing out.
```

**Optional Addendum — Tokenmaxxer / Ultra-Aggro Gearing:**

```text
Use `--autonomy ultra-aggro` (`overdrive` gear, `#unlimited` disjoint parallel
fan-out, autopilot ON, auto-upgrade ON, release train ON, Ghost Hands ON) and
place worktrees on a high-free-space drive if needed. Anchor our ethos across
compactions and shift handoffs with `/prompts` `@prompt:AmbitionMaxx`. Never
invent artificial worker, tab, or concurrency caps — govern fan-out strictly by
disjoint file ownership and real backpressure.
```

**Optional Addendum — De-Sandbagging & Repo Exorcism:**

```text
Run an aggressive `/exorcise` audit during Phase 1 before planning new work:
push a safe git archive tag, then hunt down and purge legacy overly cautious
caps, mock-tautologies, half-wired stubs, and obsolete rules left behind by
prior AI runs. Follow up with `/anti-monkey-paw` and `/ambitionmaxx` so we
build only what serves my real vision.
```

</details>

*Run `/fractalpus` from any normal agent chat to bootstrap a dedicated pinned project lead (`[L0]`) — it checks setup, recovers intent or interviews you if needed, and fans out parallel work.*

> [!TIP]
> **For Coding Agents:** Read [`llms.txt`](llms.txt) for the compact machine contract, [`docs/guide/AGENT-ONBOARDING-INTERVIEW.md`](docs/guide/AGENT-ONBOARDING-INTERVIEW.md) for the interactive onboarding interview, or [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) for cross-OS setup and config schemas.

### Model Gearing — `(Recommended)` `$20`-Plan Default Preset

> *"It's not the size of the model that counts, it's how you use it... if you have a wicked smahht brain in charge."* — Josh Peterson

The canonical `(Recommended)` default preset keeps frontier capacity at `L0` and runs high-leverage parallel execution cheaply — ideal for users on the `$20` plan. Tune or preview dry-run diffs anytime with `/setup` (`fractalpus gear`):

| Tier / Role | Model (resolved from `fractalpus.config.json` / `.ops/fractalpus.json`) |
| :--- | :--- |
| `L0` | High-tier coordinator (`models.l0` — inspect via `fractalpus models status`) |
| `L1` | Balanced lead (`models.l1` — inspect via `fractalpus models status`) |
| `L2`, `L3`, `l3_subagent`, `worker`, `subagent`, `peer_sniper` | Fast eco-tier (`models.l2` / `models.l3` / `models.worker` — inspect via `fractalpus models status`) |

---

## How It Works

```text
L0 Project Lead (strategy & ground-truth)
 └── L1 Workstream Leads (domain coordination & ops)
      └── L2 Feature Leads (scoped feature branches)
           └── Mode A L3 Execution Leads (branch/shift execution)
                └── Native /swarm Workers (disjoint file ownership)
```

1. **Builds Itself & Any Repo You Point It At:** Fractalpus uses its own multi-tier worktree topology, CI gates, and continuous micro-release loop to evolve itself daily — and drops straight into any greenfield or brownfield repository to ship features, fixes, migrations, and docs the exact same way.
2. **Disjoint `#unlimited` Worktrees & Adaptive Topology:** Complex multi-subsystem epics run the strict 4-tier `L0 -> L1 -> L2 -> Mode A L3 -> /swarm` org with `one writer per file` in isolated git worktrees. Focused fixes and isolated disjoint codemods take the **1-hop sniper fast lane** (`fractalpus bus launch-sniper`) with zero multi-tier overhead.
3. **4-System Architecture:**
   - **System-0 (Pure-Blood `fractalpus-native`, `<5ms`, `$0`):** Deterministic policy, disjoint-glob locks, routing, and SHA-256-sealed **SmartScripts v2** workflows.
   - **System-1 (Optional Hosted `jev-1.16.0`):** Fast calibrated visual grounding, triage, and semantic classification (see [`docs/guide/JEV-SETUP.md`](docs/guide/JEV-SETUP.md)).
   - **System-2 (Optional DeepSeek V4.1-1214 `:floor`):** Low-cost structured planning and synthesis.
   - **Multi-Tier Antigravity & Codex Swarms:** Frontier models plan, review, and verify while faster models execute disjoint slices in parallel.
4. **Emergent Adaptive Human-Facing Skills:** Interactive skills (`/fractalpus`, `/setup`, `/podcast`, `/feedback`, `/exorcise`) inspect your real repository context first, then generate tailored multi-round questions instead of rigid boilerplate forms.
5. **Lossless Shift Handoffs & Continuous Micro-Releases:** Fresh sessions pick up cleanly from structured handoffs before context decays, and `fractalpus upgrade` keeps downstream repos current with zero friction.
6. **Safety & Honesty Rails:** Every change lands through feature branches, PRs, and green CI with zero committed secrets and real end-to-end verification.

---

## Slash Commands

Every command adapts to your live project context and saves durable preferences via `fractalpus skill-config`. Featured highlights:

- **Prompt Vault (`@prompt:AmbitionMaxx`, `/prompts`):** Inject curated frontier prompts or pin durable ethos/role context across compactions and shift handoffs.
- **Self-Aware Feature Compass (`/guide`):** Inspects your live repository and recommends the exact Fractalpus skill, workflow, or organ for what you are trying to do next.
- **Podcast Studio (`/podcast`):** Turns your repo, git history, or swarm run into a multi-host podcast or voice memo via modular SmartScripts and pluggable Local/Cloud TTS (Kokoro, OS native, Gemini, OpenAI, ElevenLabs).
- **Privacy-Safe Feedback (`/feedback`):** Makes sharing redacted downstream feedback effortless and 100% opt-in.

| Command | What It Does |
| :--- | :--- |
| `/fractalpus` | Start a dedicated pinned `[L0]` project lead from any normal chat (handles setup, intent recovery, alignment, and parallel fan-out) |
| `/ambitionmaxx` | Engage maximum-ambition frontier engineering ethos and de-sandbagged execution standards |
| `/plan` | Run an emergent adaptive repo interview + parallel read-only scouts + cross-family `@skeptic` falsification + frozen strictly disjoint GitHub Epic & Sub-Issues |
| `/megaswarm` | Execute a frozen plan with 0%-overlap proof, `#unlimited` disjoint parallel worktrees, and stream-merge of green PRs |
| `/anti-monkey-paw` | Run a hostile audit to catch shortcuts, mock-tautologies, and subtle regressions before shipping |
| `/guide` | Self-aware feature compass that inspects your live repo and surfaces the right Fractalpus command or workflow |
| `/prompts` | Browse, inject, save, or pin reusable Prompt Vault entries (`@prompt:AmbitionMaxx`, role frames, ethos) across compactions and shift handoffs |
| `/exorcise` | Audit a repository to separate real safety invariants from outdated cruft, artificial caps, and dead rules |
| `/ghost-hands` | Control desktop apps or parallel browsers with Hybrid Read / Hardware Write Ghost Hands (auto-pauses for logins, MFA, CAPTCHAs, payments, or destructive actions) |
| `/podcast` | Turn your repo, git history, swarm run, or topic into a multi-host podcast or voice memo via modular SmartScripts + Local/Cloud TTS |
| `/setup` | Set up Fractalpus in a repository with an autonomy profile, feature toggles, and optional API keys |
| `/swarm-status` | One-tap plain-English health, active work, open PRs, blockers, and disk/worktree summary |
| `/update` | Check your installed version, upgrade cleanly, and verify `fractalpus doctor` passes |
| `/feedback` | Run an emergent adaptive feedback interview, write a redacted local draft + Redaction Audit preview under `.ops/feedback/`, and optionally post publicly after explicit verbatim consent |

---

## Ghost Hands

Ghost Hands is **Default-ON** (`balanced`, `high`, `ultra-aggro`) and follows **Canon Law 1 — Hybrid Read / Hardware Write**:

- **Hybrid Read (Read-Only Perception):** Reads OS accessibility trees (UIA/AX), live pixels (WGC/DXGI), and optional hosted `jev-1.16.0` Vision to understand any desktop app or browser UI.
- **Hardware Write (100% Genuine OS Input):** Executes 100% genuine OS hardware-level mouse movement, clicks, drags, scrolls, and keyboard input inside isolated virtual desktops and private Chrome profiles — zero shortcut hollowing (`bpy`/`WM_SETTEXT`/CDP JS injection bypasses are hard-banned).
- **Tier B Human Confirmation Pauses:** Automatically pauses for explicit human confirmation on logins, MFA, CAPTCHAs, payments, external posts/messages, or destructive actions. Real captures stay strictly local outside git.

| Surface | Cost Model | Current Status |
| :--- | :--- | :---: |
| **Local safety rails, kill switch & prompt-injection fencing** | `$0` local pure Python | `UNIT_VERIFIED` |
| **Local desktop & browser automation (UIA / AX / WGC / DXGI / SmartScripts)** | `$0` local (host-dependent) | `UNIT_VERIFIED` |
| **Optional hosted `jev-1.16.0` visual grounding (`https://api.typesafe.ai`)** | Paid hosted HTTPS API (optional via `JEV_API_KEY`) | `LIVE_VERIFIED` |

Full details: [`docs/GHOST-HANDS.md`](docs/GHOST-HANDS.md) · [`docs/OSS-SECURITY-SHIELD.md`](docs/OSS-SECURITY-SHIELD.md).

---

## Share Downstream Feedback

**Help Make Fractalpus Better for Everyone!**

We genuinely love hearing how Fractalpus behaves in your real-world repositories — what flew, what snagged, what felt magical, and what we should fix next. Because real projects contain private code, internal names, and secrets, we built **`/feedback`** so sharing actionable feedback is effortless, strictly private by default, and 100% under your control:

1. **Run `/feedback`** — Starts an emergent adaptive interview tailored to your project. You choose the depth, gearing, focus areas, redaction strictness, and whether to include effortless Fractalpus version + OS/system specs. Everything is written locally to `.ops/feedback/` alongside a clear **Redaction Audit** preview (zero external sends!).
2. **Review & optionally edit the local draft** — Open the redacted markdown draft in `.ops/feedback/`, verify that zero private IP, PII, tokens, or repo secrets remain, and tweak anything you want.
3. **Approve & submit via `/feedback`** — When you are completely happy with the draft, confirm submission and type the exact verbatim consent phrase:
   `I consent to public submission of this feedback.`
   Fractalpus posts your approved draft publicly to `josh-p-dev/Fractalpus` GitHub Discussions (with an automatic labeled GitHub Issue fallback if Discussions are disabled).

**Copy-Paste Downstream L0 Prompt (paste directly into your Fractalpus `[L0]` project chat):**

```text
Run `/feedback` in this repository to help improve Fractalpus upstream
(`josh-p-dev/Fractalpus`).

1. Run an emergent adaptive feedback interview with me — let me choose depth,
   gearing, focus areas (wins, friction, bugs, feature ideas), and redaction
   strictness.
2. Ask for my explicit consent before collecting Fractalpus version, OS, and
   high-level system specs (CPU/RAM/Python/install mode).
3. Automatically redact all proprietary IP, private repo names, file paths,
   usernames, PII, and secrets, and write the draft + Redaction Audit preview
   locally under `.ops/feedback/` with ZERO external network sends.
4. Pause and show me the local draft so I can review or edit it myself.
5. Only when I am ready to submit, wait for me to type the exact verbatim
   consent phrase (`I consent to public submission of this feedback.`) before
   posting to `josh-p-dev/Fractalpus` GitHub Discussions (or labeled Issue
   fallback).
```

---

## For Agents & Docs

| Document | Purpose |
| :--- | :--- |
| [`docs/guide/AGENT-ONBOARDING-INTERVIEW.md`](docs/guide/AGENT-ONBOARDING-INTERVIEW.md) | Interactive onboarding & lifecycle interview router for all coding agents |
| [`docs/guide/FIRST-5-MINUTES.md`](docs/guide/FIRST-5-MINUTES.md) | 5-minute hands-on launch guide (`fractalpus demo`, `/fractalpus`, `fractalpus catalog`) |
| [`docs/guide/PODCAST-STUDIO.md`](docs/guide/PODCAST-STUDIO.md) | `/podcast` Studio Engine guide (modular SmartScripts + Local/Cloud TTS providers) |
| [`docs/README.md`](docs/README.md) | Complete documentation hub organized by reader journey |
| [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) | Cross-OS install, config schemas, and onboarding contract |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Control-plane, topology, hook, and organ architecture |
| [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md) | Verified capability matrix and runtime inventory |
| [`docs/GHOST-HANDS.md`](docs/GHOST-HANDS.md) | Ghost Hands desktop & browser actuation |
| [`docs/OSS-SECURITY-SHIELD.md`](docs/OSS-SECURITY-SHIELD.md) | Security shield, privacy rail, and threat model |
| [`docs/ROADMAP.md`](docs/ROADMAP.md) | Active milestones and next-version plans |
| [`CHANGELOG.md`](CHANGELOG.md) · [`CONTRIBUTING.md`](CONTRIBUTING.md) · [`llms.txt`](llms.txt) | Release ledger, PR verification rules, and compact agent contract |

<details>
<summary>Live Repository Metrics &amp; Inventory</summary>

<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->
| Metric | Live Value | Source |
| :--- | :--- | :--- |
| **Version** | `v5.21.84` | `pyproject.toml` |
| **Top-Level CLI Commands** | `243` | AST (`fractalpus_cli.py` + `fractalpus/commands/`) |
| **Bundled Skills** | `48` (`16` human `/` commands) | `skills/*/SKILL.md` |
| **Roles & Levels** | `5` levels × `16` core roles | `pcp/levels/` × `pcp/roles/` |
| **Live Scripts** | `84` | `scripts/*.py` |
| **Core Python Modules** | `2423` | `fractalpus/**/*.py` |
| **Native Blood Crates** | `110` | `fractalpus-native/*/package.blood` |
| **Registered Organ Probes** | `13` (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`) | `fractalpus/organ_probes/` |
| **Model Defaults (`fractalpus.config.json`)** | L0 `gemini-4-neon-high` · L1 `gemini-helium-medium` · L2 `gemini-helium-low` · L3 `gemini-helium-low` · Worker `gemini-helium-low` | `fractalpus.config.json` (`models`) |
| **Shift Budgets (Turns)** | L0 `180/280` · L1–L3 `600/800` | `fractalpus.config.json` (`shift_budgets`) |
| **Gear & Auto-Transmission** | `cruise` (`auto_transmission: true`) | `fractalpus.config.json` (`gear_state`) |
| **Topology & Sniper Fast Path** | `#unlimited` (`null` caps) · coupling-based 1-hop sniper | `fractalpus.config.json` (`topology`) |

<details>
<summary>Compact Inventory (16 PCP roles · 48 skills · 110 Blood crates)</summary>

- **Native Blood Crates (110):** `airlock_hash_s0` · `architect` · `audio_route_s0` · `autopilot` · `autopilot_fast_ticks` · `autopilot_ipc` · `backoff_window_s0` · `backpressure_s0` · `budget_ledger_s0`
  `budget_rollup_s0` · `bus` · `bus_comms` · `bus_compact_s0` · `bus_dispatch` · `bus_envelope_lint_s0` · `bus_router_s0` · `bus_status_fast` · `cards_index_s0` · `census_scanner_s0` · `cli` · `cli_doctor_fast`
  `conflict_cone_s0` · `contract_verify_s0` · `cutover_oracle_s0` · `dag_topo_s0` · `diff_scope_s0` · `dirty_hash_s0` · `dirty_tile_s0` · `disjoint_glob_s0` · `disk_reap_s0` · `doctrine_gate_s0` · `epoch_stamp_s0`
  `focus_guard_s0` · `freshness_decay_s0` · `git_lock_probe_s0` · `hdesk_lease_s0` · `headroom_s0` · `hook_policy_s0` · `hooks` · `humanizer` · `hwnd_bounds_s0` · `hygiene_scan_s0` · `inject_filter_s0`
  `input_lease_arbiter` · `intel` · `kernel` · `lease_broker_s0` · `lease_reap_s0` · `ledger_indexer_s0` · `lifecycle` · `lock_path_s0` · `mcp` · `meld_sync_s0` · `memory` · `memory_cone_s0` · `merkle_proof_s0`
  `motif_hash_s0` · `multi_repo_hub_s0` · `octopus_brain` · `oracle_rsi` · `pheromone_decay_s0` · `plan_seal_s0` · `play_lint_s0` · `podcast` · `policy_pack_s0` · `pqc_sha384_s0` · `pr_queue_rank_s0` · `proc_hygiene_s0`
  `prompt_scan_s0` · `quality_gates` · `quorum_fence_s0` · `read_share_metrics_s0` · `receipt_digest_s0` · `receipt_hmac_s0` · `release_verify_s0` · `scar_cluster_s0` · `scar_dedup_s0` · `seat_fabric_s0`
  `seat_pressure_s0` · `seat_sched_s0` · `share_hit_s0` · `shift_card_scan_s0` · `skill_lint_s0` · `skill_route_s0` · `slot_cutover_s0` · `smartscript_dag_s0` · `smartscript_match_s0` · `smartscript_runner`
  `smartscript_seal_s0` · `smartscript_verify_s0` · `smartscripts` · `sniper_scope_s0` · `squad_spec_s0` · `stack_detect_s0` · `stigmergy_s0` · `surface_id_s0` · `sys_ffi` · `theater_guard_s0` · `tile_cohere_s0`
  `tile_coherence_s0` · `train_queue_s0` · `uia_cache_s0` · `wal_dedup_s0` · `wasapi_meter_s0` · `wire_mesh` · `worktree_diff_s0` · `world_delta_index_s0` · `world_ring_shm` · `world_state_delta_s0` · `yield_gate_s0`
- **PCP Roles (16):** `architect` · `blood_worker` · `bounty_hunter` · `builder` · `chief_of_staff` · `coordinator` · `formal_prover` · `ghost_hands_operator` · `integrator` · `mutation_verifier` · `oss_diplomat`
  `researcher` · `showrunner` · `skeptic` · `taste_critic` · `verifier`
- **Skills (48):** `/ambitionmaxx` · `/anti-monkey-paw` · `/astra-sniper` · `/blood` · `/borax-party` · `/brainstorm` · `/chief-of-staff` · `/claude-sniper` · `/depot-contribute` · `/exorcise` · `/feedback`
  `/fractalpus` · `/fractalpus-feedback` · `/gh-board` · `/gh-portal` · `/ghost-hands` · `/guide` · `/humanizer` · `/init-org` · `/jev` · `/l0` · `/l1` · `/l2` · `/l3` · `/mega-plan` · `/megaswarm` · `/model-gearing`
  `/ops-delegate` · `/pcp` · `/peer-reviewer` · `/plan` · `/podcast` · `/pp` · `/prompts` · `/recover-intent` · `/research-plan` · `/rsi-loop` · `/setup` · `/setup-keys` · `/shatter` · `/shift-handoff` · `/ship`
  `/smartscripts` · `/status` · `/submit-feedback` · `/swarm-status` · `/update` · `/upgrade`

</details>

Full CLI inventory (243 commands): see [`llms.txt`](llms.txt) and [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md).
<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->

</details>

---

## License

MIT + NO CLAUDE License (**MITNC-1.0**, `SPDX-License-Identifier: LicenseRef-MITNC-1.0`) — see [`LICENSE`](LICENSE) and the [upstream license](https://github.com/the-shop/mitnc).

<p align="center">
  <sub><strong>Fractalpus</strong> &middot; <em>Octopus fractalis agenticus</em> &middot; One config file, parallel teams.</sub>
</p>
