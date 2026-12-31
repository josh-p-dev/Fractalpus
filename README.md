<p align="center">
  <img src="assets/fractalpus-banner.svg" alt="Fractalpus — The Antigravity plugin that makes your swarms better, cheaper, and faster so you can actually ship the full thing." width="100%" />
</p>

<table>
  <tr>
    <td width="42%" valign="middle">
      <img src="assets/fractalpus-hero.jpg" alt="Fractalpus — Octopus fractalis agenticus" width="100%" />
    </td>
    <td width="58%" valign="middle">
      <p><strong>Single-chat AI coding feels fast for twenty minutes</strong> — then context decays, parallel edits collide, you burn frontier models on mechanical grunt work, and big projects stall at 60% done.</p>
      <p><strong>Fractalpus turns one chat into a coordinated parallel engineering team:</strong></p>
      <ul>
        <li><strong>Real parallel teams, zero file collisions</strong> — isolated git worktrees with strict one-writer-per-file ownership and automatic branch-to-PR merging.</li>
        <li><strong>Smart model routing</strong> — frontier models plan, review, and verify while faster models execute disjoint slices in parallel.</li>
        <li><strong>Adaptive workflows &amp; reusable scripts</strong> — interactive commands inspect your live repo first, and repeatable tasks compile into fast local scripts.</li>
        <li><strong>Ghost Hands (Default-ON)</strong> — desktop &amp; browser automation in isolated virtual desktops that auto-pauses for logins, MFA, CAPTCHAs, and payments.</li>
        <li><strong>Lossless shift handoffs</strong> — fresh sessions pick up cleanly before context rots, with one-command upgrades.</li>
      </ul>
      <p>Paste the <strong>Step 1</strong> install prompt below to get started in 30 seconds. Once installed, type <strong><code>/fractalpus</code></strong> in any Antigravity chat.</p>
      <p>
        <a href="#license"><img alt="License: MITNC-1.0" src="https://img.shields.io/badge/license-MITNC--1.0-6d28d9?style=flat-square&amp;labelColor=0f172a" /></a>
        <img alt="Version: 5.21.13" src="https://img.shields.io/badge/version-5.21.13-7e22ce?style=flat-square&amp;labelColor=0f172a" />
        <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-0e7490?style=flat-square&amp;labelColor=0f172a" />
        <img alt="Zero Dependencies" src="https://img.shields.io/badge/dependencies-zero-047857?style=flat-square&amp;labelColor=0f172a" />
      </p>
    </td>
  </tr>
</table>

<p align="center">
  <a href="#start-here"><strong>Start Here</strong></a> &middot;
  <a href="#30-second-setup"><strong>30-Second Setup</strong></a> &middot;
  <a href="#how-it-works"><strong>How It Works</strong></a> &middot;
  <a href="#slash-commands"><strong>Slash Commands</strong></a> &middot;
  <a href="#ghost-hands"><strong>Ghost Hands</strong></a> &middot;
  <a href="#share-downstream-feedback"><strong>Share Downstream Feedback</strong></a> &middot;
  <a href="#for-agents--docs"><strong>For Agents &amp; Docs</strong></a>
</p>

## Start Here

### Step 1 — First-Time Install & Setup (Paste Into Any Fresh Chat)

If Fractalpus is not installed yet, paste this plain-English prompt into any Antigravity or coding-agent chat inside your repository. No slash commands needed yet:

```text
Install and set up Fractalpus (https://github.com/josh-p-dev/Fractalpus) in this
repository:

1. Install the latest Fractalpus release wheel (Python 3.10+, zero dependencies).
2. Run `fractalpus install --mode copy` to install the plugin and slash commands.
3. Ask me 3 quick questions about my autonomy profile and feature toggles, then
   run `fractalpus init` non-interactively with my choices.
4. Run `fractalpus doctor` and confirm everything is healthy.

Once setup is verified, stop and tell me I am ready to run Step 2.
```

### Step 2 — Once Installed: Daily & Power Recipes

After Step 1 finishes, start a fresh chat and pick the level that fits your task:

**Beginner — One Command:**

```text
[fractalpus](slashCommand;fractalpus) <what you want to build, fix, or ship>
```

**Everyday Workflow:**

```text
[brainstorm](slashCommand;brainstorm) <explore high-leverage ideas first>
[mega-plan](slashCommand;mega-plan) <interview repo & lock disjoint Epic plan>
[megaswarm](slashCommand;megaswarm) <build & verify slices in parallel>
[anti-monkey-paw](slashCommand;anti-monkey-paw) <hostile audit for shortcuts>
[ship](slashCommand;ship) <verify live, release cleanly, fast-forward main>
[guide](slashCommand;guide) <inspect live repo & recommend the next command>
[status](slashCommand;status) <plain-English health, active work & blockers>
```

**Power-User & Tokenmaxxer:**

```text
[ambitionmaxx](slashCommand;ambitionmaxx) <engage max-ambition standards>
[exorcise](slashCommand;exorcise) <audit repo & purge cruft, stubs, dead rules>
[pp](slashCommand;pp) <browse, inject, or save reusable Prompt Vault entries>
[pcp](slashCommand;pcp) @prompt:AmbitionMaxx <pin ethos across shift handoffs>
```

<details>
<summary><strong>Copy-Paste Playbooks: Brownfield, Greenfield, Tokenmaxxer &amp; Exorcism</strong></summary>

**Existing Project (Brownfield — Full Vision to Shipped Reality):**

```text
[fractalpus](slashCommand;fractalpus) [ambitionmaxx](slashCommand;ambitionmaxx)
@prompt:AmbitionMaxx

Do NOT jump straight into coding. Run the full 4-phase loop on this repo:
1. Phase 1 — Recover Intent & Repo Truth: Run
   [recover-intent](slashCommand;recover-intent) (plus optional
   [exorcise](slashCommand;exorcise) to purge legacy cruft, dead stubs, and
   artificial caps) and fan out parallel read-only scouts to map what works
   end-to-end vs. what is broken.
2. Phase 2 — Brainstorm & Frozen Plan: Run
   [brainstorm](slashCommand;brainstorm) for frontier unlocks, then
   [mega-plan](slashCommand;mega-plan) to lock a strictly disjoint GitHub Epic
   & Sub-Issue plan.
3. Phase 3 — Parallel Execution: Run [megaswarm](slashCommand;megaswarm) to
   build and verify every slice in parallel worktrees and stream-merge green
   PRs, rotating shifts cleanly.
4. Phase 4 — Hostile Audit & Ship: Run
   [anti-monkey-paw](slashCommand;anti-monkey-paw) and
   [ship](slashCommand;ship) until verified live. Pause only for logins, MFA,
   CAPTCHAs, payments, or major pivots.
```

**New Project (Greenfield — Idea to Shipped Product):**

```text
[fractalpus](slashCommand;fractalpus) [ambitionmaxx](slashCommand;ambitionmaxx)
@prompt:AmbitionMaxx

Let's take my new project idea from scratch to a shipped product:
1. Run [brainstorm](slashCommand;brainstorm) to explore high-leverage unlocks
   and architecture trade-offs.
2. Run [mega-plan](slashCommand;mega-plan) to lock my exact vision and
   definition of "done" into a strictly disjoint GitHub Epic & Sub-Issue
   roadmap.
3. Run [megaswarm](slashCommand;megaswarm) to build and verify every slice
   end-to-end in parallel worktrees (branch -> PR -> green CI -> stream-merge).
4. Run [anti-monkey-paw](slashCommand;anti-monkey-paw) for a hostile quality
   audit and [ship](slashCommand;ship) the result.
```

**Optional Addendum — Tokenmaxxer / Ultra-Aggro Gearing:**

```text
Use `--autonomy ultra-aggro` (`overdrive` gear, `#unlimited` disjoint parallel
fan-out, autopilot ON, auto-upgrade ON, release train ON, Ghost Hands ON) and
place worktrees on a high-free-space drive if needed. Anchor our ethos across
compactions and shift handoffs with [pcp](slashCommand;pcp)
@prompt:AmbitionMaxx. Never invent artificial worker, tab, or concurrency caps
— govern fan-out strictly by disjoint file ownership and real backpressure.
```

**Optional Addendum — De-Sandbagging & Repo Exorcism:**

```text
Run an aggressive [exorcise](slashCommand;exorcise) audit during Phase 1 before
planning new work: push a safe git archive tag, then hunt down and purge legacy
overly cautious caps, mock-tautologies, half-wired stubs, and obsolete rules
left behind by prior AI runs. Follow up with
[anti-monkey-paw](slashCommand;anti-monkey-paw) and
[ambitionmaxx](slashCommand;ambitionmaxx) so we build only what serves my real
vision.
```

</details>

*Run `/fractalpus` from any normal Antigravity chat to bootstrap a dedicated pinned project lead (`[L0]`) — it checks setup, recovers intent or interviews you if needed, and fans out parallel work.*

> [!TIP]
> **For Coding Agents:** Read [`llms.txt`](llms.txt) for the compact machine contract, or [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) for cross-OS setup and config schemas.

---

## 30-Second Setup

```bash
pip install \
  https://github.com/josh-p-dev/Fractalpus/releases/download/v5.21.13/fractalpus-5.21.13-py3-none-any.whl
fractalpus install --mode copy
fractalpus init --interactive       # pick autonomy: careful | balanced | high | ultra-aggro
fractalpus doctor                   # verify hooks, rules, and environment health
fractalpus status                   # live org state & active shifts
fractalpus demo                     # 10-second interactive tour of Fractalpus
fractalpus catalog                  # browse 50+ executable SmartScripts across 8 packs
```

| Profile | Gear | Parallelism | Autopilot | Auto-Upgrade | Release Train | Ghost Hands |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: |
| `careful` | `cruise` | Conservative (`2` slots) | Off | Off | Off | Off |
| `balanced` *(default)* | `high` | `#unlimited` disjoint | Off | Off | Off | On |
| `high` | `high` | `#unlimited` disjoint | On | Off | Off | On |
| `ultra-aggro` | `overdrive` | `#unlimited` disjoint | On | On | On | On |

> **Upgrade anytime:** `fractalpus upgrade --from-github --ref main --auto-upgrade` (or `--latest` for the newest release wheel). Continuous micro-releases ship cleanly to every downstream repo.

---

## How It Works

```text
L0 Project Lead (strategy & ground-truth)
 └── L1 Workstream Leads (domain coordination & ops)
      └── L2 Feature Leads (scoped feature branches)
           └── Mode A L3 Execution Leads (branch/shift execution)
                └── Native /swarm Workers (disjoint file ownership)
```

1. **Disjoint `#unlimited` Worktrees & Adaptive Topology:** Complex multi-subsystem epics run the strict 4-tier `L0 -> L1 -> L2 -> Mode A L3 -> /swarm` org with `one writer per file` in isolated git worktrees. Focused fixes and isolated disjoint codemods take the **1-hop sniper fast lane** (`fractalpus bus launch-sniper`) with zero multi-tier overhead.
2. **4-System Architecture:**
   - **System-0 (Pure-Blood `fractalpus-native`, `<5ms`, `$0`):** Deterministic policy, disjoint-glob locks, routing, and SHA-256-sealed **SmartScripts v2** workflows.
   - **System-1 (Optional Hosted `jev-1.16.0`):** Fast calibrated visual grounding, triage, and semantic classification.
   - **System-2 (Optional DeepSeek V4.1-1214 `:floor`):** Low-cost structured planning and synthesis.
   - **Multi-Tier Antigravity & Codex Swarms:** Frontier models plan, review, and verify while faster models execute disjoint slices in parallel.
3. **Emergent Adaptive Human-Facing Skills:** Interactive skills (`/fractalpus`, `/init-org`, `/podcast`, `/fractalpus-feedback`, `/exorcise`) inspect your real repository context first, then generate tailored multi-round `ask_question` prompts instead of rigid boilerplate forms.
4. **Lossless Shift Handoffs & Continuous Micro-Releases:** Fresh sessions pick up cleanly from structured handoffs before context decays, and `fractalpus upgrade` keeps downstream repos current with zero friction.
5. **Safety & Honesty Rails:** Every change lands through feature branches, PRs, and green CI with zero committed secrets and real end-to-end verification.

---

## Slash Commands

Every command adapts to your live project context and saves durable preferences via `fractalpus skill-config`. Featured highlights:

- **Prompt Vault (`@prompt:AmbitionMaxx`, `/pp`, `/pcp`):** Inject curated frontier prompts or pin durable ethos/role context across compactions and shift handoffs.
- **Self-Aware Feature Compass (`/guide`):** Inspects your live repository and recommends the exact Fractalpus skill, workflow, or organ for what you are trying to do next.
- **Podcast Studio (`/podcast`):** Turns your repo, git history, or swarm run into a multi-host podcast or voice memo via modular SmartScripts and pluggable Local/Cloud TTS (Kokoro, OS native, Gemini, OpenAI, ElevenLabs).
- **Privacy-Safe Feedback (`/fractalpus-feedback` + `/submit-feedback`):** Makes sharing redacted downstream feedback effortless and 100% opt-in.

| Command | What It Does |
| :--- | :--- |
| `/fractalpus` | Start a dedicated pinned `[L0]` project lead from any normal chat (handles setup, intent recovery, alignment, and parallel fan-out) |
| `/ambitionmaxx` | Engage maximum-ambition frontier engineering ethos and de-sandbagged execution standards |
| `/brainstorm` | Explore high-leverage ideas, frontier unlocks, and architectural trade-offs before locking a plan |
| `/mega-plan` | Run an emergent adaptive repo interview + parallel read-only scouts + cross-family `@skeptic` falsification + frozen strictly disjoint GitHub Epic & Sub-Issues |
| `/megaswarm` | Execute a frozen plan with 0%-overlap proof, `#unlimited` disjoint parallel worktrees, and stream-merge of green PRs |
| `/anti-monkey-paw` | Run a hostile audit to catch shortcuts, mock-tautologies, and subtle regressions before shipping |
| `/ship` | Run end-to-end verification, land green PRs, release cleanly, and fast-forward `main` |
| `/guide` | Self-aware feature compass that inspects your live repo and surfaces the right Fractalpus command or workflow |
| `/pp` | Browse, inject, or save reusable Prompt Vault entries (e.g. `@prompt:AmbitionMaxx`) |
| `/pcp` | Pin and re-anchor Persistent Context Prompts (`@prompt:AmbitionMaxx`, role frames, ethos) across compactions and shift handoffs |
| `/recover-intent` | Recover original project goals from repo history and map real gaps against live code |
| `/exorcise` | Audit a repository to separate real safety invariants from outdated cruft, artificial caps, and dead rules |
| `/ghost-hands` | Control desktop apps or parallel browsers with Hybrid Read / Hardware Write Ghost Hands (auto-pauses for logins, MFA, CAPTCHAs, payments, or destructive actions) |
| `/podcast` | Turn your repo, git history, swarm run, or topic into a multi-host podcast or voice memo via modular SmartScripts + Local/Cloud TTS |
| `/smartscripts` | Create, inspect, and run SHA-256-sealed reusable deterministic + AI SmartScripts v2 workflows |
| `/init-org` | Set up Fractalpus in a repository with an autonomy profile and feature toggles |
| `/status` | One-tap plain-English health, active work, open PRs, blockers, and disk/worktree summary |
| `/upgrade` | Check your installed version, upgrade cleanly, and verify `fractalpus doctor` passes |
| `/setup-keys` | Configure optional OpenRouter and Jev API keys securely without echoing secrets |
| `/fractalpus-feedback` | Run an emergent adaptive feedback interview, collect optional OS/system specs, and write a redacted local draft + Redaction Audit preview under `.ops/feedback/` (zero external sends) |
| `/submit-feedback` | Review a local `.ops/feedback/` draft and, only after you type the exact verbatim consent phrase, post it publicly to `josh-p-dev/Fractalpus` GitHub Discussions (with automatic Issue fallback) |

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

We genuinely love hearing how Fractalpus behaves in your real-world repositories — what flew, what snagged, what felt magical, and what we should fix next. Because real projects contain private code, internal names, and secrets, we built **`/fractalpus-feedback`** and **`/submit-feedback`** so sharing actionable feedback is effortless, strictly private by default, and 100% under your control:

1. **Run `/fractalpus-feedback`** — Starts an emergent adaptive interview tailored to your project. You choose the depth, gearing, focus areas, redaction strictness, and whether to include effortless Fractalpus version + OS/system specs. Everything is written locally to `.ops/feedback/` alongside a clear **Redaction Audit** preview (zero external sends!).
2. **Review & optionally edit the local draft** — Open the redacted markdown draft in `.ops/feedback/`, verify that zero private IP, PII, tokens, or repo secrets remain, and tweak anything you want.
3. **Run `/submit-feedback`** — When you are completely happy with the draft, run `/submit-feedback` and type the exact verbatim consent phrase:
   `I consent to public submission of this feedback.`
   Fractalpus posts your approved draft publicly to `josh-p-dev/Fractalpus` GitHub Discussions (with an automatic labeled GitHub Issue fallback if Discussions are disabled).

**Copy-Paste Downstream L0 Prompt (paste directly into your Fractalpus `[L0]` project chat):**

```text
Run [fractalpus-feedback](slashCommand;fractalpus-feedback) in this repository
to help improve Fractalpus upstream (`josh-p-dev/Fractalpus`).

1. Run an emergent adaptive feedback interview with me — let me choose depth,
   gearing, focus areas (wins, friction, bugs, feature ideas), and redaction
   strictness.
2. Ask for my explicit consent before collecting Fractalpus version, OS, and
   high-level system specs (CPU/RAM/Python/install mode).
3. Automatically redact all proprietary IP, private repo names, file paths,
   usernames, PII, and secrets, and write the draft + Redaction Audit preview
   locally under `.ops/feedback/` with ZERO external network sends.
4. Pause and show me the local draft so I can review or edit it myself.
5. Only when I am ready, hand off to
   [submit-feedback](slashCommand;submit-feedback) and wait for me to type the
   exact verbatim consent phrase
   (`I consent to public submission of this feedback.`) before posting to
   `josh-p-dev/Fractalpus` GitHub Discussions (or labeled Issue fallback).
```

---

## For Agents & Docs

| Document | Purpose |
| :--- | :--- |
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
| **Version** | `v5.21.13` | `pyproject.toml` |
| **Top-Level CLI Commands** | `210` | AST (`fractalpus_cli.py` + `fractalpus/commands/`) |
| **Bundled Skills** | `40` (`22` human `/` commands) | `skills/*/SKILL.md` |
| **Roles & Levels** | `5` levels × `16` core roles | `pcp/levels/` × `pcp/roles/` |
| **Live Scripts** | `81` | `scripts/*.py` |
| **Core Python Modules** | `1566` | `fractalpus/**/*.py` |
| **Native Blood Crates** | `59` | `fractalpus-native/*/package.blood` |
| **Registered Organ Probes** | `10` (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`) | `fractalpus/organ_probes/` |
| **Model Defaults (`fractalpus.config.json`)** | L0 `gemini-4-neon-xhigh` · L1 `gemini-helium-high` · L2 `gemini-helium-medium` · L3 `gemini-helium-medium` · Worker `gemini-helium-low` | `fractalpus.config.json` (`models`) |
| **Shift Budgets (Turns)** | L0 `150/175` · L1–L3 `150/175` | `fractalpus.config.json` (`shift_budgets`) |
| **Gear & Auto-Transmission** | `cruise` (`auto_transmission: true`) | `fractalpus.config.json` (`gear_state`) |
| **Topology & Sniper Fast Path** | `#unlimited` (`null` caps) · coupling-based 1-hop sniper | `fractalpus.config.json` (`topology`) |

<details>
<summary>Compact Inventory (16 PCP roles · 40 skills · 59 Blood crates)</summary>

- **Native Blood Crates (59):** `architect` · `autopilot` · `autopilot_fast_ticks` · `autopilot_ipc` · `budget_ledger_s0` · `bus` · `bus_comms` · `bus_compact_s0` · `bus_dispatch` · `bus_router_s0` · `bus_status_fast`
  `cli` · `cli_doctor_fast` · `conflict_cone_s0` · `contract_verify_s0` · `cutover_oracle_s0` · `dirty_tile_s0` · `disjoint_glob_s0` · `disk_reap_s0` · `doctrine_gate_s0` · `hook_policy_s0` · `hooks` · `humanizer`
  `input_lease_arbiter` · `intel` · `kernel` · `lease_broker_s0` · `lifecycle` · `mcp` · `memory` · `memory_cone_s0` · `multi_repo_hub_s0` · `octopus_brain` · `oracle_rsi` · `podcast` · `proc_hygiene_s0`
  `prompt_scan_s0` · `quality_gates` · `release_verify_s0` · `scar_dedup_s0` · `seat_fabric_s0` · `shift_card_scan_s0` · `skill_route_s0` · `smartscript_dag_s0` · `smartscript_match_s0` · `smartscript_runner`
  `smartscript_seal_s0` · `smartscript_verify_s0` · `smartscripts` · `squad_spec_s0` · `stack_detect_s0` · `stigmergy_s0` · `sys_ffi` · `train_queue_s0` · `wire_mesh` · `worktree_diff_s0` · `world_delta_index_s0`
  `world_ring_shm` · `world_state_delta_s0`
- **PCP Roles (16):** `architect` · `blood_worker` · `bounty_hunter` · `builder` · `chief_of_staff` · `coordinator` · `formal_prover` · `ghost_hands_operator` · `integrator` · `mutation_verifier` · `oss_diplomat`
  `researcher` · `showrunner` · `skeptic` · `taste_critic` · `verifier`
- **Skills (40):** `/ambitionmaxx` · `/anti-monkey-paw` · `/astra-sniper` · `/blood` · `/borax-party` · `/brainstorm` · `/chief-of-staff` · `/exorcise` · `/fractalpus` · `/fractalpus-feedback` · `/gh-board`
  `/gh-portal` · `/ghost-hands` · `/guide` · `/humanizer` · `/init-org` · `/jev` · `/l0` · `/l1` · `/l2` · `/l3` · `/mega-plan` · `/megaswarm` · `/model-gearing` · `/ops-delegate` · `/pcp` · `/peer-reviewer` · `/podcast`
  `/pp` · `/recover-intent` · `/research-plan` · `/rsi-loop` · `/setup-keys` · `/shatter` · `/shift-handoff` · `/ship` · `/smartscripts` · `/status` · `/submit-feedback` · `/upgrade`

</details>

Full CLI inventory (210 commands): see [`llms.txt`](llms.txt) and [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md).
<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->

</details>

---

## License

MIT + NO CLAUDE License (**MITNC-1.0**, `SPDX-License-Identifier: LicenseRef-MITNC-1.0`) — see [`LICENSE`](LICENSE) and the [upstream license](https://github.com/the-shop/mitnc).

<p align="center">
  <sub><strong>Fractalpus</strong> &middot; <em>Octopus fractalis agenticus</em> &middot; One config file, parallel teams.</sub>
</p>
