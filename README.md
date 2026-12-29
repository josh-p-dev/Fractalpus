<p align="center">
  <img src="assets/fractalpus-banner.svg" alt="Fractalpus — One chat becomes a parallel engineering team." width="100%" />
</p>

<h2 align="center">One Chat Becomes a Parallel Engineering Team</h2>

<p align="center">
  Parallel AI engineering teams for real repositories — isolated git worktrees, real PRs, honest verification, and lossless long-horizon shifts.
</p>

<p align="center">
  <a href="#license"><img alt="License: MITNC-1.0" src="https://img.shields.io/badge/license-MITNC--1.0-6d28d9?style=flat-square&amp;labelColor=0f172a" /></a>
  <img alt="Version: 5.5.1" src="https://img.shields.io/badge/version-5.5.1-7e22ce?style=flat-square&amp;labelColor=0f172a" />
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-0e7490?style=flat-square&amp;labelColor=0f172a" />
  <img alt="Dependencies: zero" src="https://img.shields.io/badge/dependencies-zero-047857?style=flat-square&amp;labelColor=0f172a" />
</p>

<p align="center">
  <a href="#start-here-copy-paste-into-your-agent"><strong>Start Here</strong></a> &middot;
  <a href="#30-second-quickstart"><strong>Quickstart</strong></a> &middot;
  <a href="#whats-live"><strong>What's Live</strong></a> &middot;
  <a href="#the-living-organism-architecture"><strong>Architecture</strong></a> &middot;
  <a href="#honest-live_verified-receipts"><strong>Receipts</strong></a> &middot;
  <a href="#documentation-hub--contributing"><strong>Docs</strong></a>
</p>

## Start Here: Copy-Paste Into Your Agent

**Existing Project (Brownfield — Full Vision to Shipped Reality):**

```text
Install and set up Fractalpus (https://github.com/josh-p-dev/Fractalpus) in this repository (install the latest release wheel, run `fractalpus install --mode copy`, walk me through `fractalpus init` so I can choose my autonomy profile and feature toggles, and confirm `fractalpus doctor` passes).

Once Fractalpus is live, do NOT jump straight into coding:
1. Recover my real intent — inspect git history, docs, open issues, and any prompt history (`/recover-intent`), and fan out parallel read-only scouts across the codebase to map what actually works end-to-end today vs. what is half-built, broken, or unnecessary cruft.
2. Interview me (`/grill-me`) — walk me through the gaps, trade-offs, architecture, taste, and definition of "done" one question at a time until we are 100% aligned on my exact vision.
3. Plan the full mega-swarm — turn our aligned vision into an ordered GitHub Epic + strictly disjoint Sub-Issue roadmap where every milestone has real end-to-end verification (no mocks, no stubs, no theater).
4. Build it to completion — execute in parallel across isolated branches and worktrees (branch -> PR -> green CI -> merge -> fast-forward main), rotating shifts cleanly before context decays, and keep working on an ultra-long horizon until the entire product is genuinely built and verified live to my vision. Pause only for real human walls (logins, MFA, CAPTCHAs, payments, or major product pivots).
```

**Optional Addendum — Tokenmaxxer / Ultra-Aggro Gearing:**

```text
Autonomy & Gearing Addendum (Tokenmaxxer / Ultra-Aggro):
Use `--autonomy ultra-aggro` (`overdrive` gear, `#unlimited` disjoint parallel fan-out, hardened `autopilot` ON, `auto_upgrade` ON, `release_train` ON, `ghost_hands` ON, `adhoc_interceptor` OFF) and route worktrees to a high-free-space drive if needed (e.g. `D:\`). Never invent artificial worker/tab/concurrency caps — govern fan-out strictly by disjoint file ownership and real system backpressure.
```

**Optional Addendum — De-Sandbagging & Hyper-Aggressive Repo Exorcism (for repos scarred by prior Claude / overly cautious AI runs):**

```text
Exorcism Addendum (De-Sandbagging & Cruft Purge):
Run an aggressive `/exorcise` audit during Phase 1 before planning new work: hunt down and flag every artificially conservative cap, mock-tautology test, half-wired stub, defensive over-engineered abstraction, dead workaround, and obsolete rule/dogma left behind by previous overly cautious or sandbagged AI sessions (e.g. legacy Claude runs). Push a git archive tag so nothing is lost, verify what actually runs end-to-end, strip the dead weight ruthlessly, and build only what directly serves my real vision.
```

**New Project (Greenfield):**

```text
Install and set up Fractalpus (https://github.com/josh-p-dev/Fractalpus) in this repository (`fractalpus install --mode copy`, walk me through `fractalpus init`, and verify `fractalpus doctor` passes).
Interview me with `/grill-me` to lock my exact vision, architecture, and definition of "done" before writing code.
Then turn our plan into a strictly disjoint GitHub Epic + Sub-Issue roadmap and build and verify it end-to-end in parallel worktrees (branch -> PR -> green CI -> merge).
```

> [!TIP]
> **For Coding Agents:** Read [`llms.txt`](llms.txt) for the compact machine contract, or [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) for cross-OS setup and config schemas.

---

## What Fractalpus Is

Single-thread AI chat feels fast for twenty minutes — then context drifts, parallel edits collide, and progress stalls on broken assumptions. **Fractalpus** turns one chat into a parallel engineering team inside any real repository: each worker owns a disjoint slice of files in its own isolated git worktree, changes land through real PRs and CI, long-running shifts hand off losslessly before context decays, and every claim is backed by honest end-to-end verification instead of mocks or guesswork.

---

## 30-Second Quickstart

```bash
pip install \
  https://github.com/josh-p-dev/Fractalpus/releases/download/v5.5.1/fractalpus-5.5.1-py3-none-any.whl
# Or track main: pip install git+https://github.com/josh-p-dev/Fractalpus.git
fractalpus install --mode copy
fractalpus init --interactive       # pick autonomy: careful | balanced | high | ultra-aggro
fractalpus doctor                   # verify hooks, rules, and environment health
fractalpus status                   # live org state & active shifts
```

- **`fractalpus install --mode copy`** installs hooks, bundled skills, and rules cleanly without external dependencies.
- **`fractalpus init --interactive`** lets you pick an autonomy profile (`careful`, `balanced`, `high`, `ultra-aggro`) and toggle features (autopilot, auto-upgrade, Ghost Hands, release train).
- **`fractalpus doctor`** checks hook health, config validity, and repo hygiene in one command.
- **`fractalpus status`** shows active shifts, topology state, and current org health.

> **Upgrade anytime:** `fractalpus upgrade --from-github --ref main --auto-upgrade` (or `--latest` for the newest release wheel). Contributors: `pip install -e . && fractalpus install`.

---

<a id="whats-live"></a>
<!-- FRACTALPUS:AUTOGEN:README_HIGHLIGHTS:START -->
## What's Live in v5.5.1

| Pillar | Verified Runtime Capability |
| :--- | :--- |
| **4-System Architecture** | **System-0** Unified `18`-Crate Native Blood Core (`<5ms` target, dual-mode parity with fail-closed Python fallback) · **System-1** Hosted `jev-1.16.0` (optional) · **System-2** Embedded OpenRouter `:floor` · **System-2** Agentic Swarm + optional Cross-Family Codex/Astra (explicitly opt-in — never blocks users without Codex). |
| **Autonomic Living Organs** | `plan-council`, `shatter`, `hunt-smartscripts`, `reopen-ideas`, `deliverable-qa`, `release-train`, `auto-upgrade`, and Standing Self-Ops Authority. |
| **Pragmatic 3-Substrate & Anti-Brick Shield** | Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-cul/` for Win32/DXGI (experimental Mojo archived at tag `archive/experimental-mojo`); pure-stdlib Bucket-A hooks, `python -I -S -B` isolation canary, atomic A/B rollback, and out-of-band watchdog. |
| **Honest `LIVE_VERIFIED` Receipts** | Synced with `docs/FOOM_RECEIPT.md`: `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED**; 12-cluster live holdout **FALSIFIED** (`e < 20`). |
<!-- FRACTALPUS:AUTOGEN:README_HIGHLIGHTS:END -->

---

## The Living Organism Architecture

```text
L0 (strategy & ground-truth)
 └── L1 (domain lead; direct chief_of_staff ops)
      └── L2 (feature coordinator; strict delegation)
           └── Mode A L3 (branch/shift execution lead)
                └── /swarm atomic workers (disjoint owned_globs)
```

- **`#unlimited` disjoint parallelism:** Default topology caps are `null` across all tiers in `fractalpus.config.json`, bounded only by strict non-overlapping file ownership (`one writer per file`) and real task coupling.
- **1-hop sniper fast path (`sniper_max_files: 20`):** Focused fixes up to `20` files route directly via `fractalpus bus launch-sniper`; multi-subsystem waves keep strict 4-tier isolation.
- **4-System Architecture:**
  - **System-0 Native Blood (`<5ms` target, dual-mode parity):** `fractalpus-native/` runs SHA-256-verified 3-OS Blood binaries with fail-closed Python fallback (`scripts/dual_mode_dispatch.py`).
  - **System-1 Hosted `jev-1.16.0` (optional/opt-in):** Low-latency triage and vision grounding via hosted HTTPS API with deterministic offline parity.
  - **System-2 Embedded OpenRouter `:floor`:** Cost-aware embedded reasoning routing via `fractalpus intel`.
  - **System-2 Agentic Swarm + optional Cross-Family Codex/Astra:** Disjoint parallel workers with optional cross-family peer review. **Codex/Astra and Jev are strictly optional/opt-in and never block users who do not have Codex installed.**
- **Autonomic Living Organs:** `plan-council`, `shatter`, `hunt-smartscripts`, `reopen-ideas`, `deliverable-qa`, `release-train`, `auto-upgrade`, and Standing Self-Ops Authority.
- **Pragmatic 3-Substrate:** Python control plane + native Blood (`fractalpus-native/`) + Rust CUL (`crates/fractalpus-cul/`) for Win32/DXGI; experimental Mojo is archived at tag `archive/experimental-mojo`.
- **Push-First Comms v2:** Agents communicate via `send_message` and `fractalpus bus send|directory|inbox|done` with `@role`/`#topic` routing and a singleton `autopilot` heartbeat — eliminating polling loops.
- **3-Layer Anti-Brick Shield:** `python -I -S -B` hook isolation canaries (`fractalpus/hook_isolation_canary.py`) and atomic A/B plugin staging guard against broken upgrades.
- **Lossless `/pcp` shift relay & QualityMaxx gearing:** Compiled `5 × 16` Post-Compaction Prompts rotate sessions before context decay, while `auto_transmission: true` (`cruise` default) routes tiers with zero banned models.
- **Safety & verification rails:** `32/32` AST-backed `immutable_rails` (`exit 3`), Bucket A Security Shield, independent read-only verifiers, and real GitHub PRs gate merges to `main`.

Deep dives: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) · [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md) · [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md).

---

## Honest `LIVE_VERIFIED` Receipts

Every claim in Fractalpus follows the **Honesty Ladder** (*Intended* != *Implemented* != *Tested* != *Merged* != *Verified Live*), aligned with [`docs/FOOM_RECEIPT.md`](docs/FOOM_RECEIPT.md). Live inventory metrics below are synced directly from the repository:

<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->
| Metric | Live Value | Source |
| :--- | :--- | :--- |
| **Version** | `v5.5.1` | `pyproject.toml` |
| **Top-Level CLI Commands** | `141` | AST (`fractalpus_cli.py` + `fractalpus/commands/`) |
| **Bundled Skills** | `28` | `skills/*/SKILL.md` |
| **PCP Matrix** | `5 × 16` (`5` levels × `16` core roles) | `pcp/levels/` × `pcp/roles/` |
| **Live Scripts** | `76` | `scripts/*.py` |
| **Core Python Modules** | `1094` | `fractalpus/**/*.py` |
| **Native Blood Crates** | `18` | `fractalpus-native/*/package.blood` |
| **Registered Organ Probes** | `10` (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`) | `fractalpus/organ_probes/` |
| **Model Defaults (`fractalpus.config.json`)** | L0 `gemini-4-neon-xhigh` · L1 `gemini-helium-high` · L2 `gemini-helium-medium` · L3 `gemini-helium-medium` · Worker `gemini-helium-low` | `fractalpus.config.json` (`models`) |
| **Shift Budgets (Turns)** | L0 `150/175` · L1–L3 `150/175` | `fractalpus.config.json` (`shift_budgets`) |
| **Gear & Auto-Transmission** | `cruise` (`auto_transmission: true`) | `fractalpus.config.json` (`gear_state`) |
| **Topology & Sniper Fast Path** | `#unlimited` (`null` caps) · `sniper_max_files: 20` | `fractalpus.config.json` (`topology`) |
| **Native Hook Latency (`<5ms` target)** | `PENDING / NOT YET MEASURED` | `docs/FOOM_RECEIPT.md` |
| **`#368` Holdout Status** | 24-cluster: `PENDING / NOT YET MEASURED` · 12-cluster live: `FALSIFIED` (`e < 20`) | `docs/FOOM_RECEIPT.md` |

<details>
<summary>Compact Inventory (16 PCP roles · 28 skills · 18 Blood crates)</summary>

- **Native Blood Crates (18):** `architect` · `autopilot` · `bus_comms` · `cli` · `hooks` · `humanizer` · `intel` · `kernel` · `lifecycle` · `mcp` · `memory` · `octopus_brain` · `oracle_rsi` · `podcast` · `quality_gates`
  `smartscripts` · `sys_ffi` · `wire_mesh`
- **PCP Roles (16):** `architect` · `blood_worker` · `bounty_hunter` · `builder` · `chief_of_staff` · `coordinator` · `formal_prover` · `ghost_hands_operator` · `integrator` · `mutation_verifier` · `oss_diplomat`
  `researcher` · `showrunner` · `skeptic` · `taste_critic` · `verifier`
- **Skills (28):** `/astra-sniper` · `/blood` · `/borax-party` · `/chief-of-staff` · `/cul` · `/exorcise` · `/fractalpus` · `/gh-board` · `/gh-portal` · `/humanizer` · `/init-org` · `/jev` · `/l0` · `/l1` · `/l2` · `/l3`
  `/ops-delegate` · `/pcp` · `/peer-reviewer` · `/recover-intent` · `/research-plan` · `/rsi-loop` · `/setup-keys` · `/shatter` · `/shift-handoff` · `/smartscripts` · `/status` · `/upgrade`

</details>

Full CLI inventory (141 commands): see [`llms.txt`](llms.txt) and [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md).
<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->

Release history lives in [`CHANGELOG.md`](CHANGELOG.md). Benchmark receipts, negative results, and historical wave logs live in [`docs/EXPERIMENTS.md`](docs/EXPERIMENTS.md).

---

## Ghost Hands (Universal Actuation) — North Star & Honesty Ladder

**North Star:** Project Ghost Hands (`MAX CUL v4`) gives agents safe, non-intrusive keyboard-and-mouse actuation across desktop apps and parallel real Chrome/Edge browser tabs via **Multi-HDESK** isolation and **Procedural Cerebellum `<40ms`** replay without stealing human focus (`before_hwnd == after_hwnd`).

| Surface | Cost Model | Current Status |
| :--- | :--- | :---: |
| **`TierPolicy`, `.ops/cul_kill_switch`, `[UNTRUSTED_WEB_CONTENT]` fencing, Multi-HDESK & Bucket A Security Shield** | `$0.00` local pure Python | `UNIT_VERIFIED` |
| **Local UIA / DXGI / `PrintWindow` / DOM / Procedural Cerebellum `<40ms` SmartScripts** | `$0.00` local (host-dependent) | `UNIT_VERIFIED` *(runtime requires host binary/CDP)* |
| **Tier 3 visual grounding via optional hosted `jev-1.16.0` Vision API (`https://api.typesafe.ai`)** | Paid hosted HTTPS API (optional via `JEV_API_KEY`) | `LIVE_VERIFIED` *(deterministic offline parity)* |
| **End-to-end zero-AXTree multi-app autonomous actuation across arbitrary desktop software** | Hybrid `$0` local + optional hosted Jev | **North Star** *(active roadmap)* |

Hard safety invariants stay fail-closed: **Strict Anti-CAPTCHA-Bypass Law**, `[UNTRUSTED_WEB_CONTENT]` fencing, atomic `.ops/cul_kill_switch` (`exit 2`, `"abstained": true`), loopback-only CDP (`127.0.0.1`), and the **Hard Privacy Rail** (real captures stay strictly outside git).

Full specification: [`docs/GHOST-HANDS-CUL.md`](docs/GHOST-HANDS-CUL.md) · Security model: [`docs/OSS-SECURITY-SHIELD.md`](docs/OSS-SECURITY-SHIELD.md).

---

## Documentation Hub & Contributing

| Document | Purpose |
| :--- | :--- |
| [`docs/README.md`](docs/README.md) | Complete documentation hub organized by reader journey |
| [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) | Cross-OS install, config schemas, and onboarding contract |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Control-plane, topology, hook, and organ architecture |
| [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md) | Verified capability matrix (`10/10 ACTIVE_LIVE`, `44/44` loops) |
| [`docs/GHOST-HANDS-CUL.md`](docs/GHOST-HANDS-CUL.md) | Ghost Hands (`MAX CUL v4`) desktop & browser actuation |
| [`docs/OSS-SECURITY-SHIELD.md`](docs/OSS-SECURITY-SHIELD.md) | Bucket A Security Shield, Hard Privacy Rail, and threat model |
| [`docs/ROADMAP.md`](docs/ROADMAP.md) | Active milestones and next-version plans |
| [`docs/EXPERIMENTS.md`](docs/EXPERIMENTS.md) | Benchmark index, Honesty Ladder framing, and research archive |
| [`CHANGELOG.md`](CHANGELOG.md) · [`CONTRIBUTING.md`](CONTRIBUTING.md) · [`llms.txt`](llms.txt) | SemVer ledger, PR verification rules, and agent machine contract |

Before opening a PR, run the fast diff-scoped local parity check:

```bash
fractalpus ci-local --pre-pr-parity
```

---

## License

MIT + NO CLAUDE License (**MITNC-1.0**, `SPDX-License-Identifier: LicenseRef-MITNC-1.0`) — see [`LICENSE`](LICENSE). The [upstream license](https://github.com/the-shop/mitnc) grants MIT-style permissions while excluding Anthropic, PBC and specified affiliates, crawlers, training pipelines, and automated systems from all license rights.

<p align="center">
  <img src="assets/logo.svg" alt="Fractalpus Emblem" width="28" height="28" /><br/>
  <sub><strong>Fractalpus</strong> &middot; <em>Octopus fractalis agenticus</em> &middot; Distributed intelligence, one config file.</sub>
</p>
