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
      <p><strong>Fractalpus turns one chat into a parallel engineering team:</strong></p>
      <ul>
        <li><strong>Real parallel teams</strong> — <code>#unlimited</code> disjoint git worktrees with strict <code>one writer per file</code> ownership across a 4-tier <code>L0 → L1 → L2 → Mode A L3 → /swarm</code> org (plus 1-hop sniper fast lane).</li>
        <li><strong>4-System Architecture</strong> — Pure-Blood S0 (<code>&lt;5ms</code>, <code>$0</code>), optional hosted <code>jev-1.16.0</code> System-1, optional DeepSeek V4.1-1214 <code>:floor</code> System-2, and multi-tier Antigravity/Codex swarms.</li>
        <li><strong>SmartScripts v2 &amp; Emergent Adaptive Skills</strong> — SHA-256-sealed composable workflows and human-facing skills that inspect your live repo before generating tailored <code>ask_question</code> interviews.</li>
        <li><strong>Ghost Hands (Default-ON)</strong> — Hybrid Read / Hardware Write desktop &amp; browser automation in isolated virtual desktops that auto-pauses for logins, MFA, CAPTCHAs, and payments.</li>
        <li><strong>Lossless shift handoffs &amp; continuous micro-releases</strong> — fresh sessions pick up cleanly before context rots, with clean <code>fractalpus upgrade</code>.</li>
      </ul>
      <p>Type <strong><code>/fractalpus</code></strong> in any Antigravity chat to spin up a dedicated project lead (<code>[L0]</code>), or paste a setup prompt below.</p>
      <p>
        <a href="#license"><img alt="License: MITNC-1.0" src="https://img.shields.io/badge/license-MITNC--1.0-6d28d9?style=flat-square&amp;labelColor=0f172a" /></a>
        <img alt="Version: 5.21.3" src="https://img.shields.io/badge/version-5.21.3-7e22ce?style=flat-square&amp;labelColor=0f172a" />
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

**Existing Project (Brownfield — Full Vision to Shipped Reality):**

```text
[fractalpus](slashCommand;fractalpus) [ambitionmaxx](slashCommand;ambitionmaxx) @prompt:AmbitionMaxx

Install and set up Fractalpus (https://github.com/josh-p-dev/Fractalpus) in this repository (install the latest release wheel, run `fractalpus install --mode copy`, walk me through `fractalpus init` so I can pick my autonomy profile and feature toggles, and confirm `fractalpus doctor` passes).

Once Fractalpus is live, do NOT jump straight into coding:
1. Phase 1 — Recover Intent & Repo Truth: Run [recover-intent](slashCommand;recover-intent) (plus optional [exorcise](slashCommand;exorcise) to purge legacy cruft, mock-tautologies, and artificial caps) and fan out parallel read-only scouts to map what actually works end-to-end today vs. what is half-built or broken.
2. Phase 2 — Frontier Brainstorm & Frozen Plan: Run [brainstorm](slashCommand;brainstorm) for Box A+Z frontier unlocks, then [mega-plan](slashCommand;mega-plan) (emergent adaptive repo interview + parallel read-only scouts + cross-family `@skeptic` falsification + frozen strictly disjoint GitHub Epic & Sub-Issues with real end-to-end verification).
3. Phase 3 — Parallel Swarm Execution: Run [megaswarm](slashCommand;megaswarm) (Blood S0 conflict-cone 0%-overlap proof + `#unlimited` disjoint parallel worktrees + stream-merge of green PRs), rotating shifts cleanly before context decays.
4. Phase 4 — Hostile Audit & Ship: Run [anti-monkey-paw](slashCommand;anti-monkey-paw) (Two-Blade Code Monkey's Paw hostile audit) and [ship](slashCommand;ship) until verified live. Pause only for logins, MFA, CAPTCHAs, payments, or major pivots.
```

**New Project (Greenfield — Idea to Frontier Product):**

```text
[fractalpus](slashCommand;fractalpus) [ambitionmaxx](slashCommand;ambitionmaxx) @prompt:AmbitionMaxx

Install and set up Fractalpus (https://github.com/josh-p-dev/Fractalpus) in this repository (`fractalpus install --mode copy`, walk me through `fractalpus init`, and verify `fractalpus doctor` passes).

1. Run [brainstorm](slashCommand;brainstorm) to explore Box A+Z frontier unlocks for my idea.
2. Run [mega-plan](slashCommand;mega-plan) to lock my exact vision, architecture, and definition of "done" into a frozen strictly disjoint GitHub Epic & Sub-Issue roadmap.
3. Run [megaswarm](slashCommand;megaswarm) to build and verify every slice end-to-end in `#unlimited` parallel worktrees (branch -> PR -> green CI -> stream-merge).
4. Run [anti-monkey-paw](slashCommand;anti-monkey-paw) for a hostile Two-Blade audit and [ship](slashCommand;ship) the finished product.
```

**Optional Addendum — Tokenmaxxer / Ultra-Aggro Gearing:**

```text
Use `--autonomy ultra-aggro` (`overdrive` gear, `#unlimited` disjoint parallel fan-out, autopilot ON, auto-upgrade ON, release train ON, Ghost Hands ON) and place worktrees on a high-free-space drive if needed. Anchor our ethos across compactions and shift handoffs with [pcp](slashCommand;pcp) @prompt:AmbitionMaxx. Never invent artificial worker, tab, or concurrency caps — govern fan-out strictly by disjoint file ownership and real system backpressure.
```

**Optional Addendum — De-Sandbagging & Hyper-Aggressive Repo Exorcism:**

```text
Run an aggressive [exorcise](slashCommand;exorcise) audit during Phase 1 before planning new work: push a safe git archive tag, then hunt down and purge legacy overly cautious caps, mock-tautologies, half-wired stubs, and obsolete rules/dogma left behind by prior AI runs. Follow up with [anti-monkey-paw](slashCommand;anti-monkey-paw) and [ambitionmaxx](slashCommand;ambitionmaxx) so we build only what serves my real frontier vision.
```

**Daily Launch — One Command:**

```text
[fractalpus](slashCommand;fractalpus) <what you want to build, fix, or ship>
```

**Quick 1-Liner Recipes:**

```text
[brainstorm](slashCommand;brainstorm) <explore Box A+Z frontier ideas before planning>
[mega-plan](slashCommand;mega-plan) <interview + scouts + @skeptic + frozen disjoint GitHub Epic>
[megaswarm](slashCommand;megaswarm) <0%-overlap Blood S0 proof + #unlimited parallel worktrees + stream-merge>
[ship](slashCommand;ship) <verify live, release, and fast-forward main>
[guide](slashCommand;guide) <self-aware feature compass for your live repo>
[pp](slashCommand;pp) <browse, inject, or save reusable Prompt Vault entries>
[pcp](slashCommand;pcp) @prompt:AmbitionMaxx <anchor ethos & role framing across compactions and shift handoffs>
```

*Run [fractalpus](slashCommand;fractalpus) from any normal Antigravity chat to bootstrap a dedicated pinned project lead (`[L0]`) — it checks setup, recovers intent or interviews you if needed, and fans out parallel work.*

> [!TIP]
> **For Coding Agents:** Read [`llms.txt`](llms.txt) for the compact machine contract, or [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) for cross-OS setup and config schemas.

---

## 30-Second Setup

```bash
pip install \
  https://github.com/josh-p-dev/Fractalpus/releases/download/v5.21.3/fractalpus-5.21.3-py3-none-any.whl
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

- **Prompt Vault (`@prompt:AmbitionMaxx`, [pp](slashCommand;pp), [pcp](slashCommand;pcp)):** Inject curated frontier prompts or pin durable ethos/role context across compactions and shift handoffs.
- **Self-Aware Feature Compass ([guide](slashCommand;guide)):** Inspects your live repository and recommends the exact Fractalpus skill, workflow, or organ for what you are trying to do next.
- **Podcast Studio ([podcast](slashCommand;podcast)):** Turns your repo, git history, or swarm run into a multi-host podcast or voice memo via modular SmartScripts and pluggable Local/Cloud TTS (Kokoro, OS native, Gemini, OpenAI, ElevenLabs).
- **Privacy-Safe Feedback ([fractalpus-feedback](slashCommand;fractalpus-feedback) + [submit-feedback](slashCommand;submit-feedback)):** Makes sharing redacted downstream feedback effortless and 100% opt-in.

| Command | What It Does |
| :--- | :--- |
| [fractalpus](slashCommand;fractalpus) | Start a dedicated pinned `[L0]` project lead from any normal chat (handles setup, intent recovery, alignment, and parallel fan-out) |
| [ambitionmaxx](slashCommand;ambitionmaxx) | Engage maximum-ambition frontier engineering ethos and de-sandbagged execution standards |
| [brainstorm](slashCommand;brainstorm) | Explore Box A+Z frontier unlocks, high-leverage ideas, and architectural trade-offs before locking a plan |
| [mega-plan](slashCommand;mega-plan) | Run an emergent adaptive repo interview + parallel read-only scouts + cross-family `@skeptic` falsification + frozen strictly disjoint GitHub Epic & Sub-Issues |
| [megaswarm](slashCommand;megaswarm) | Execute a frozen plan with Blood S0 conflict-cone 0%-overlap proof, `#unlimited` disjoint parallel worktrees, and stream-merge of green PRs |
| [anti-monkey-paw](slashCommand;anti-monkey-paw) | Run a Two-Blade Code Monkey's Paw hostile audit to catch shortcuts, mock-tautologies, and subtle regressions before shipping |
| [ship](slashCommand;ship) | Run end-to-end verification, land green PRs, release cleanly, and fast-forward `main` |
| [guide](slashCommand;guide) | Self-aware feature compass that inspects your live repo and surfaces the right Fractalpus command or workflow |
| [pp](slashCommand;pp) | Browse, inject, or save reusable Prompt Vault entries (e.g. `@prompt:AmbitionMaxx`) |
| [pcp](slashCommand;pcp) | Pin and re-anchor Persistent Context Prompts (`@prompt:AmbitionMaxx`, role frames, ethos) across compactions and shift handoffs |
| [recover-intent](slashCommand;recover-intent) | Recover original project goals from repo history and map real gaps against live code |
| [exorcise](slashCommand;exorcise) | Audit a repository to separate real safety invariants from outdated cruft, artificial caps, and dead rules |
| [ghost-hands](slashCommand;ghost-hands) | Control desktop apps or parallel browsers with Hybrid Read / Hardware Write Ghost Hands (auto-pauses for logins, MFA, CAPTCHAs, payments, or destructive actions) |
| [podcast](slashCommand;podcast) | Turn your repo, git history, swarm run, or topic into a multi-host podcast or voice memo via modular SmartScripts + Local/Cloud TTS |
| [smartscripts](slashCommand;smartscripts) | Create, inspect, and run SHA-256-sealed reusable deterministic + AI SmartScripts v2 workflows |
| [init-org](slashCommand;init-org) | Set up Fractalpus in a repository with an autonomy profile and feature toggles |
| [status](slashCommand;status) | One-tap plain-English health, active work, open PRs, blockers, and disk/worktree summary |
| [upgrade](slashCommand;upgrade) | Check your installed version, upgrade cleanly, and verify `fractalpus doctor` passes |
| [setup-keys](slashCommand;setup-keys) | Configure optional OpenRouter and Jev API keys securely without echoing secrets |
| [fractalpus-feedback](slashCommand;fractalpus-feedback) | Run an emergent adaptive feedback interview, collect optional OS/system specs, and write a redacted local draft + Redaction Audit preview under `.ops/feedback/` (zero external sends) |
| [submit-feedback](slashCommand;submit-feedback) | Review a local `.ops/feedback/` draft and, only after you type the exact verbatim consent phrase, post it publicly to `josh-p-dev/Fractalpus` GitHub Discussions (with automatic Issue fallback) |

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

1. **Run [fractalpus-feedback](slashCommand;fractalpus-feedback)** — Starts an emergent adaptive interview tailored to your project. You choose the depth, gearing, focus areas, redaction strictness, and whether to include effortless Fractalpus version + OS/system specs. Everything is written locally to `.ops/feedback/` alongside a clear **Redaction Audit** preview (zero external sends!).
2. **Review & optionally edit the local draft** — Open the redacted markdown draft in `.ops/feedback/`, verify that zero private IP, PII, tokens, or repo secrets remain, and tweak anything you want.
3. **Run [submit-feedback](slashCommand;submit-feedback)** — When you are completely happy with the draft, run [submit-feedback](slashCommand;submit-feedback) and type the exact verbatim consent phrase:
   `I consent to public submission of this feedback.`
   Fractalpus posts your approved draft publicly to `josh-p-dev/Fractalpus` GitHub Discussions (with an automatic labeled GitHub Issue fallback if Discussions are disabled).

**Copy-Paste Downstream L0 Prompt (paste directly into your Fractalpus `[L0]` project chat):**

```text
Run [fractalpus-feedback](slashCommand;fractalpus-feedback) in this repository to help improve Fractalpus upstream (`josh-p-dev/Fractalpus`).

1. Fan out an emergent adaptive feedback interview with me — let me choose depth, gearing, focus areas (wins, friction, bugs, feature ideas), and redaction strictness.
2. Ask for my explicit consent before collecting Fractalpus version, OS, and high-level system specs (CPU/RAM/Python/install mode).
3. Automatically redact all proprietary IP, private repo names, file paths, usernames, PII, and secrets, and write the draft + Redaction Audit preview locally under `.ops/feedback/` with ZERO external network sends.
4. Pause and show me the local draft so I can review or edit it myself.
5. Only when I am ready, hand off to [submit-feedback](slashCommand;submit-feedback) and wait for me to type the exact verbatim consent phrase (`I consent to public submission of this feedback.`) before posting to `josh-p-dev/Fractalpus` GitHub Discussions (or labeled Issue fallback).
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
| **Version** | `v5.21.3` | `pyproject.toml` |
| **Top-Level CLI Commands** | `256` | AST (`fractalpus_cli.py` + `fractalpus/commands/`) |
| **Bundled Skills** | `39` (`21` human `/` commands) | `skills/*/SKILL.md` |
| **Roles & Levels** | `5` levels × `16` core roles | `pcp/levels/` × `pcp/roles/` |
| **Live Scripts** | `74` | `scripts/*.py` |
| **Core Python Modules** | `1743` | `fractalpus/**/*.py` |
| **Native Blood Crates** | `52` | `fractalpus-native/*/package.blood` |
| **Registered Organ Probes** | `10` (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`) | `fractalpus/organ_probes/` |
| **Model Defaults (`fractalpus.config.json`)** | L0 `gemini-4-neon-xhigh` · L1 `gemini-helium-high` · L2 `gemini-helium-medium` · L3 `gemini-helium-medium` · Worker `gemini-helium-low` | `fractalpus.config.json` (`models`) |
| **Shift Budgets (Turns)** | L0 `150/175` · L1–L3 `150/175` | `fractalpus.config.json` (`shift_budgets`) |
| **Gear & Auto-Transmission** | `cruise` (`auto_transmission: true`) | `fractalpus.config.json` (`gear_state`) |
| **Topology & Sniper Fast Path** | `#unlimited` (`null` caps) · coupling-based 1-hop sniper | `fractalpus.config.json` (`topology`) |

<details>
<summary>Compact Inventory (16 PCP roles · 39 skills · 52 Blood crates)</summary>

- **Native Blood Crates (52):** `architect` · `autopilot` · `autopilot_fast_ticks` · `autopilot_ipc` · `budget_ledger_s0` · `bus` · `bus_comms` · `bus_dispatch` · `bus_router_s0` · `bus_status_fast` · `cli`
  `cli_doctor_fast` · `conflict_cone_s0` · `contract_verify_s0` · `cutover_oracle_s0` · `dirty_tile_s0` · `disjoint_glob_s0` · `doctrine_gate_s0` · `hook_policy_s0` · `hooks` · `humanizer` · `input_lease_arbiter`
  `intel` · `kernel` · `lifecycle` · `mcp` · `memory` · `memory_cone_s0` · `multi_repo_hub_s0` · `octopus_brain` · `oracle_rsi` · `podcast` · `proc_hygiene_s0` · `quality_gates` · `release_verify_s0` · `seat_fabric_s0`
  `skill_route_s0` · `smartscript_dag_s0` · `smartscript_match_s0` · `smartscript_runner` · `smartscript_seal_s0` · `smartscripts` · `squad_spec_s0` · `stack_detect_s0` · `stigmergy_s0` · `sys_ffi` · `train_queue_s0`
  `wire_mesh` · `worktree_diff_s0` · `world_delta_index_s0` · `world_ring_shm` · `world_state_delta_s0`
- **PCP Roles (16):** `architect` · `blood_worker` · `bounty_hunter` · `builder` · `chief_of_staff` · `coordinator` · `formal_prover` · `ghost_hands_operator` · `integrator` · `mutation_verifier` · `oss_diplomat`
  `researcher` · `showrunner` · `skeptic` · `taste_critic` · `verifier`
- **Skills (39):** `/ambitionmaxx` · `/anti-monkey-paw` · `/astra-sniper` · `/blood` · `/borax-party` · `/brainstorm` · `/chief-of-staff` · `/exorcise` · `/fractalpus` · `/fractalpus-feedback` · `/gh-board`
  `/gh-portal` · `/ghost-hands` · `/guide` · `/humanizer` · `/init-org` · `/jev` · `/l0` · `/l1` · `/l2` · `/l3` · `/mega-plan` · `/megaswarm` · `/ops-delegate` · `/pcp` · `/peer-reviewer` · `/podcast` · `/pp`
  `/recover-intent` · `/research-plan` · `/rsi-loop` · `/setup-keys` · `/shatter` · `/shift-handoff` · `/ship` · `/smartscripts` · `/status` · `/submit-feedback` · `/upgrade`

</details>

Full CLI inventory (256 commands): see [`llms.txt`](llms.txt) and [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md).
<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->

</details>

---

## License

MIT + NO CLAUDE License (**MITNC-1.0**, `SPDX-License-Identifier: LicenseRef-MITNC-1.0`) — see [`LICENSE`](LICENSE) and the [upstream license](https://github.com/the-shop/mitnc).

<p align="center">
  <sub><strong>Fractalpus</strong> &middot; <em>Octopus fractalis agenticus</em> &middot; One config file, parallel teams.</sub>
</p>
