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
        <li><strong>Real parallel teams</strong> — isolated git worktrees with strict disjoint file ownership (<code>one writer per file</code>).</li>
        <li><strong>Smart model gearing</strong> — frontier models plan and review; faster, cheaper models execute disjoint slices.</li>
        <li><strong>Lossless shift handoffs</strong> — fresh sessions pick up cleanly before context rots on long-horizon builds.</li>
        <li><strong>Real PRs &amp; honest verification</strong> — feature branches, green CI, and end-to-end checks instead of stubs or fake green mocks.</li>
        <li><strong>Ghost Hands</strong> — parallel browser and desktop automation that automatically pauses for logins, MFA, CAPTCHAs, and payments.</li>
      </ul>
      <p>Type <strong><code>/fractalpus</code></strong> in any Antigravity chat to spin up a dedicated project lead (<code>[L0]</code>), or paste a setup prompt below.</p>
      <p>
        <a href="#license"><img alt="License: MITNC-1.0" src="https://img.shields.io/badge/license-MITNC--1.0-6d28d9?style=flat-square&amp;labelColor=0f172a" /></a>
        <img alt="Version: 5.20.1" src="https://img.shields.io/badge/version-5.20.1-7e22ce?style=flat-square&amp;labelColor=0f172a" />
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
  <a href="#for-agents--docs"><strong>For Agents &amp; Docs</strong></a>
</p>

## Start Here

**Existing Project (Brownfield — Full Vision to Shipped Reality):**

```text
Install and set up Fractalpus (https://github.com/josh-p-dev/Fractalpus) in this repository (install the latest release wheel, run `fractalpus install --mode copy`, walk me through `fractalpus init` so I can pick my autonomy profile and feature toggles, and confirm `fractalpus doctor` passes).

Once Fractalpus is live, do NOT jump straight into coding:
1. Recover my real intent — inspect git history, docs, open issues, and prompt history (`/recover-intent`), and fan out parallel read-only scouts to map what actually works end-to-end today vs. what is half-built, broken, or dead cruft.
2. Interview me (`/grill-me`) — walk me through gaps, trade-offs, architecture, taste, and definition of "done" one question at a time until we are 100% aligned.
3. Plan the roadmap — turn our aligned vision into an ordered GitHub Epic + strictly disjoint Sub-Issue roadmap where every milestone has real end-to-end verification (no mocks, no stubs, no theater).
4. Build it to completion — execute in parallel across isolated worktrees (branch -> PR -> green CI -> merge -> fast-forward main), rotating shifts cleanly before context decays, until verified live. Pause only for logins, MFA, CAPTCHAs, payments, or major pivots.
```

**Optional Addendum — Tokenmaxxer / Ultra-Aggro Gearing:**

```text
Use `--autonomy ultra-aggro` (`overdrive` gear, `#unlimited` disjoint parallel fan-out, autopilot ON, auto-upgrade ON, release train ON, Ghost Hands ON) and place worktrees on a high-free-space drive if needed. Never invent artificial worker/tab/concurrency caps — govern fan-out strictly by disjoint file ownership and real system backpressure.
```

**Optional Addendum — De-Sandbagging & Hyper-Aggressive Repo Exorcism:**

```text
Run an aggressive `/exorcise` audit during Phase 1 before planning new work: push a safe git archive tag, then hunt down and purge legacy overly cautious caps, mock-tautologies, half-wired stubs, and obsolete rules/dogma left behind by prior AI runs so we build only what serves my real vision.
```

**New Project (Greenfield):**

```text
Install and set up Fractalpus (https://github.com/josh-p-dev/Fractalpus) in this repository (`fractalpus install --mode copy`, walk me through `fractalpus init`, and verify `fractalpus doctor` passes).
Interview me with `/grill-me` to lock my exact vision, architecture, and definition of "done" before writing code.
Turn our plan into a strictly disjoint GitHub Epic + Sub-Issue roadmap and build and verify it end-to-end in parallel worktrees (branch -> PR -> green CI -> merge).
```

**Daily Launch — One Command:**

```text
/fractalpus <what you want to build, fix, or ship>
```

*Run `/fractalpus` from any normal Antigravity chat to bootstrap a dedicated pinned project lead (`[L0]`) — it checks setup, recovers intent or interviews you if needed, and fans out parallel work.*

> [!TIP]
> **For Coding Agents:** Read [`llms.txt`](llms.txt) for the compact machine contract, or [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) for cross-OS setup and config schemas.

---

## 30-Second Setup

```bash
pip install \
  https://github.com/josh-p-dev/Fractalpus/releases/download/v5.20.1/fractalpus-5.20.1-py3-none-any.whl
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

> **Upgrade anytime:** `fractalpus upgrade --from-github --ref main --auto-upgrade` (or `--latest` for the newest release wheel).

---

## How It Works

```text
L0 Project Lead (strategy & ground-truth)
 └── L1 Workstream Leads (domain coordination & ops)
      └── L2 Feature Leads (scoped feature branches)
           └── L3 Execution Leads (branch/shift execution)
                └── Parallel Workers (disjoint file ownership)
```

1. **Disjoint Worktrees:** Each parallel worker owns a non-overlapping file set (`one writer per file`) in its own isolated git worktree, with `#unlimited` parallelism bounded only by file ownership and host resources.
2. **Fast Path for Focused Fixes:** Focused fixes and isolated disjoint changes route directly via `fractalpus bus launch-sniper` without multi-tier overhead.
3. **Smart Model Gearing & Optional Accelerators:** Frontier models plan and review while faster models execute. Optional OpenRouter `:floor`, hosted `jev-1.16.0` API, and Codex peer review are strictly opt-in and never block offline users.
4. **Lossless Shift Handoffs:** Fresh sessions pick up cleanly from structured handoffs before context decays on long-horizon builds.
5. **Safety & Honesty Rails:** Every change lands through feature branches, PRs, and green CI with zero committed secrets and real end-to-end verification.

---

## Slash Commands

Every `/` command includes interactive first-run setup saved durably via `fractalpus skill-config`. Featured highlight: **`/podcast`** turns your repo, git history, or swarm into a multi-host podcast or voice memo via modular SmartScripts and pluggable Local/Cloud TTS (Kokoro, OS native, Gemini, OpenAI, ElevenLabs).

| Command | What It Does |
| :--- | :--- |
| `/fractalpus` | Start a dedicated pinned `[L0]` project lead from any normal chat (handles setup, intent recovery, alignment, and parallel fan-out) |
| `/podcast` | Turn your repo, git history, swarm run, or topic into a multi-host podcast or voice memo via modular SmartScripts + Local/Cloud TTS |
| `/init-org` | Set up Fractalpus in a repository with an autonomy profile and feature toggles |
| `/status` | One-tap plain-English health, active work, open PRs, blockers, and disk/worktree summary |
| `/upgrade` | Check your installed version, upgrade cleanly, and verify `fractalpus doctor` passes |
| `/setup-keys` | Configure optional OpenRouter and Jev API keys securely without echoing secrets |
| `/recover-intent` | Recover original project goals from repo history and map real gaps against live code |
| `/exorcise` | Audit a repository to separate real safety invariants from outdated cruft and dead rules |
| `/cul` | Control desktop apps or parallel browsers with Ghost Hands (auto-pauses for logins, MFA, CAPTCHAs, payments) |
| `/smartscripts` | Create, inspect, and run fast reusable deterministic + AI workflows |

---

## Ghost Hands

Ghost Hands lets agents operate real desktop apps and parallel browser tabs in isolated virtual desktops without stealing your focus, while automatically pausing for human confirmation on logins, MFA, CAPTCHAs, payments, or destructive actions. Real captures stay strictly local outside git.

| Surface | Cost Model | Current Status |
| :--- | :--- | :---: |
| **Local safety rails, kill switch & prompt-injection fencing** | `$0` local pure Python | `UNIT_VERIFIED` |
| **Local desktop & browser automation (UIA / DXGI / DOM / SmartScripts)** | `$0` local (host-dependent) | `UNIT_VERIFIED` |
| **Optional hosted `jev-1.16.0` visual grounding (`https://api.typesafe.ai`)** | Paid hosted HTTPS API (optional via `JEV_API_KEY`) | `LIVE_VERIFIED` |

Full details: [`docs/GHOST-HANDS.md`](docs/GHOST-HANDS.md) · [`docs/OSS-SECURITY-SHIELD.md`](docs/OSS-SECURITY-SHIELD.md).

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
| **Version** | `v5.20.1` | `pyproject.toml` |
| **Top-Level CLI Commands** | `277` | AST (`fractalpus_cli.py` + `fractalpus/commands/`) |
| **Bundled Skills** | `29` (`10` human `/` commands) | `skills/*/SKILL.md` |
| **Roles & Levels** | `5` levels × `16` core roles | `pcp/levels/` × `pcp/roles/` |
| **Live Scripts** | `73` | `scripts/*.py` |
| **Core Python Modules** | `1793` | `fractalpus/**/*.py` |
| **Native Blood Crates** | `47` | `fractalpus-native/*/package.blood` |
| **Registered Organ Probes** | `10` (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`) | `fractalpus/organ_probes/` |
| **Model Defaults (`fractalpus.config.json`)** | L0 `gemini-4-neon-xhigh` · L1 `gemini-helium-high` · L2 `gemini-helium-medium` · L3 `gemini-helium-medium` · Worker `gemini-helium-low` | `fractalpus.config.json` (`models`) |
| **Shift Budgets (Turns)** | L0 `150/175` · L1–L3 `150/175` | `fractalpus.config.json` (`shift_budgets`) |
| **Gear & Auto-Transmission** | `cruise` (`auto_transmission: true`) | `fractalpus.config.json` (`gear_state`) |
| **Topology & Sniper Fast Path** | `#unlimited` (`null` caps) · coupling-based 1-hop sniper | `fractalpus.config.json` (`topology`) |

<details>
<summary>Compact Inventory (16 PCP roles · 29 skills · 47 Blood crates)</summary>

- **Native Blood Crates (47):** `architect` · `autopilot` · `autopilot_fast_ticks` · `autopilot_ipc` · `budget_ledger_s0` · `bus` · `bus_comms` · `bus_dispatch` · `bus_router_s0` · `bus_status_fast` · `cli`
  `cli_doctor_fast` · `cutover_oracle_s0` · `dirty_tile_s0` · `disjoint_glob_s0` · `hook_policy_s0` · `hooks` · `humanizer` · `input_lease_arbiter` · `intel` · `kernel` · `lifecycle` · `mcp` · `memory` · `memory_cone_s0`
  `multi_repo_hub_s0` · `octopus_brain` · `oracle_rsi` · `podcast` · `proc_hygiene_s0` · `quality_gates` · `release_verify_s0` · `seat_fabric_s0` · `skill_route_s0` · `smartscript_dag_s0` · `smartscript_match_s0`
  `smartscript_runner` · `smartscript_seal_s0` · `smartscripts` · `stigmergy_s0` · `sys_ffi` · `train_queue_s0` · `wire_mesh` · `worktree_diff_s0` · `world_delta_index_s0` · `world_ring_shm` · `world_state_delta_s0`
- **PCP Roles (16):** `architect` · `blood_worker` · `bounty_hunter` · `builder` · `chief_of_staff` · `coordinator` · `formal_prover` · `ghost_hands_operator` · `integrator` · `mutation_verifier` · `oss_diplomat`
  `researcher` · `showrunner` · `skeptic` · `taste_critic` · `verifier`
- **Skills (29):** `/astra-sniper` · `/blood` · `/borax-party` · `/chief-of-staff` · `/exorcise` · `/fractalpus` · `/gh-board` · `/gh-portal` · `/ghost-hands` · `/humanizer` · `/init-org` · `/jev` · `/l0` · `/l1` · `/l2`
  `/l3` · `/ops-delegate` · `/pcp` · `/peer-reviewer` · `/podcast` · `/recover-intent` · `/research-plan` · `/rsi-loop` · `/setup-keys` · `/shatter` · `/shift-handoff` · `/smartscripts` · `/status` · `/upgrade`

</details>

Full CLI inventory (277 commands): see [`llms.txt`](llms.txt) and [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md).
<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->

</details>

---

## License

MIT + NO CLAUDE License (**MITNC-1.0**, `SPDX-License-Identifier: LicenseRef-MITNC-1.0`) — see [`LICENSE`](LICENSE) and the [upstream license](https://github.com/the-shop/mitnc).

<p align="center">
  <sub><strong>Fractalpus</strong> &middot; <em>Octopus fractalis agenticus</em> &middot; One config file, parallel teams.</sub>
</p>
