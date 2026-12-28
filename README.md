**Paste `https://github.com/josh-p-dev/Fractalpus` into your agent and tell it what you want to build (or 'Set this up for me').**

<p align="center">
  <img src="assets/fractalpus-v3-banner.svg" alt="Fractalpus v3 — Living Agentic Org OS obsidian bioluminescent hero banner featuring the Octopus fractalis agenticus emblem and five core capabilities" width="100%" />
</p>

<h2 align="center">One Chat Becomes a Self-Verifying, Parallel Engineering Org</h2>

<p align="center">
  <strong>10/10 <code>ACTIVE_LIVE</code> organs &middot; Unified native Blood core &middot; 3-Layer Anti-Brick Shield &middot; Rev 43 push-first comms.</strong><br/>
  Python 3.10+ zero-dep control plane + dual-mode native Blood &middot; One config file &middot; Live in 30 seconds.
</p>

<p align="center">
  <a href="#license"><img alt="License: MITNC-1.0" src="https://img.shields.io/badge/license-MITNC--1.0-6d28d9?style=flat-square&amp;labelColor=0f172a" /></a>
  <img alt="Version: 5.3.2" src="https://img.shields.io/badge/version-5.3.2-7e22ce?style=flat-square&amp;labelColor=0f172a" />
  <img alt="Python 3.10+ and Native Blood" src="https://img.shields.io/badge/runtime-Python%203.10%2B%20%2B%20Blood-0e7490?style=flat-square&amp;labelColor=0f172a" />
  <img alt="Dependencies: zero" src="https://img.shields.io/badge/dependencies-zero-047857?style=flat-square&amp;labelColor=0f172a" />
  <a href="llms.txt"><img alt="Agent-Native: llms.txt" src="https://img.shields.io/badge/agent--native-llms.txt-6b21a8?style=flat-square&amp;labelColor=0f172a" /></a>
</p>

<p align="center">
  <a href="#30-second-quickstart"><strong>Quickstart</strong></a> &middot;
  <a href="#whats-live"><strong>What's Live</strong></a> &middot;
  <a href="#the-living-organism-architecture"><strong>Architecture</strong></a> &middot;
  <a href="#honest-live_verified-receipts"><strong>Receipts</strong></a> &middot;
  <a href="#ghost-hands-universal-actuation--north-star--honesty-ladder"><strong>Ghost Hands</strong></a> &middot;
  <a href="#documentation-hub--contributing"><strong>Docs</strong></a>
</p>

> [!TIP]
> **For Coding Agents:** Read [`llms.txt`](llms.txt) for the compact machine contract, or [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) for cross-OS setup and config schemas.

---

## What Fractalpus Is

Single-thread AI chat feels fast for twenty minutes — then context rots, parallel edits collide, and frontier quota burns down on routine diffs. **Fractalpus** is a zero-dependency Python 3.10+ control plane with dual-mode native Blood (`fractalpus-native/`) acceleration — moving toward single-static-binary Pure Blood in `v5.0.0` — that turns one chat into a self-verifying, parallel engineering org inside any repository. It coordinates strictly disjoint workers behind `owned_globs` locks, rotates long sessions losslessly via compiled `/pcp` shift handoffs, and enforces AST-backed immutable safety rails on every change.

---

## 30-Second Quickstart

```bash
pip install \
  https://github.com/josh-p-dev/Fractalpus/releases/download/v5.3.2/fractalpus-5.3.2-py3-none-any.whl
fractalpus install --mode copy
fractalpus init --auto              # <3s stack-aware repo profiling + lockfile
fractalpus status                   # 277ms live org state & shift health
fractalpus capabilities --verify-live
```

- **`fractalpus install --mode copy`** installs SHA-256-synced hooks, bundled skills, and rules cleanly into your environment.
- **`fractalpus init --auto`** profiles your repo stack in `<3s`, writes `.ops/fractalpus.lock.json`, and detects `github.repo` from `origin`.
- **`fractalpus status`** reports live org state, active shifts, and hook health in `277ms`.
- **`fractalpus capabilities --verify-live`** probes all `10/10 ACTIVE_LIVE` organs with verifiable command receipts.

> **Track `main` or upgrade:** `fractalpus upgrade --from-github --ref main --auto-upgrade` (or `--latest` for the newest release wheel). Editable contributors: `pip install -e . && fractalpus install`.

---

<a id="whats-live"></a>
<!-- FRACTALPUS:AUTOGEN:README_HIGHLIGHTS:START -->
## What's Live in v5.3.2

| Pillar | Verified Runtime Capability |
| :--- | :--- |
| **Unified `18`-Crate Native Blood Core (`fractalpus-native/`)** | Pragmatic 3-Substrate architecture: Python orchestrator + dual-mode native Blood (`v0.0.23`, typed `needs`/`fails` effects, fail-closed Python fallback) + Rust `crates/fractalpus-cul/` for Win32/DXGI (experimental Mojo archived at tag `archive/experimental-mojo`). Honesty Ladder (`docs/FOOM_RECEIPT.md`): `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`). |
| **3-Layer Anti-Brick Shield (`v3.9.5+`)** | Pure-stdlib Bucket-A hook law, `python -I -S -B` hook isolation canary (`fractalpus/hook_isolation_canary.py`), atomic A/B plugin staging with auto-rollback, and out-of-band watchdog (`fractalpus/autopilot/daemon_supervisor.py`). |
| **Living MCP Server & Day-0 Awakening (`v3.9.3–v3.9.8`)** | Zero-dep local MCP (`roots/list` workspace auto-resolution, unified Octopus tool surface), `<3s` `init --auto` stack profiling, C5 Arrival Tablets, and universal `.ops/capability_ledger.jsonl` telemetry. |
| **Dual-Engine Cross-Harness Verification & Compounding RSI** | Opt-in cross-harness peer review (`codex` / `gpt-6.3-astra`), Rev-43 Push-First Comms v2 (`@role`/`#topic`, zero `bus watch` polling), Sharded Multi-LLM CoS Pool (`fractalpus ship-sharded`), and Honesty-Ladder receipts (including our Blind 3-Mind Self-Audit & active Rev-57/58 Real-RSI evaluator cure). |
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
- **Dual-mode Native Blood Core & 3-Layer Anti-Brick Shield:** `fractalpus-native/` runs SHA-256-verified 3-OS Blood binaries with fail-closed Python fallback (`scripts/dual_mode_dispatch.py`), while `python -I -S -B` hook isolation canaries (`fractalpus/hook_isolation_canary.py`) and atomic A/B plugin staging guard against broken upgrades.
- **Rev 43 Push-First Comms v2:** Agents communicate via `send_message` and `fractalpus bus send|directory|inbox|done` with `@role`/`#topic` routing and a singleton `autopilot` heartbeat — eliminating polling loops.
- **Lossless `/pcp` shift relay & QualityMaxx gearing:** Compiled `5 × 16` Post-Compaction Prompts rotate sessions before context decay, while `auto_transmission: true` (`cruise` default) routes tiers with zero banned models.
- **Safety & verification rails:** `32/32` AST-backed `immutable_rails` (`exit 3`), Bucket A Security Shield, independent read-only verifiers, and real GitHub PRs gate merges to `main`.

Deep dives: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) · [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md) · [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md).

---

## Honest `LIVE_VERIFIED` Receipts

Every claim in Fractalpus follows the **Honesty Ladder** (*Intended* != *Implemented* != *Tested* != *Merged* != *Verified Live*). Live inventory metrics below are synced directly from the repository:

<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->
| Metric | Live Value | Source |
| :--- | :--- | :--- |
| **Version** | `v5.3.2` | `pyproject.toml` |
| **Top-Level CLI Commands** | `147` | AST (`fractalpus_cli.py` + `fractalpus/commands/`) |
| **Bundled Skills** | `29` | `skills/*/SKILL.md` |
| **PCP Matrix** | `5 × 16` (`5` levels × `16` core roles) | `pcp/levels/` × `pcp/roles/` |
| **Live Scripts** | `78` | `scripts/*.py` |
| **Core Python Modules** | `1009` | `fractalpus/**/*.py` |
| **Native Blood Crates** | `18` | `fractalpus-native/*/package.blood` |
| **Registered Organ Probes** | `10` (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`) | `fractalpus/organ_probes/` |
| **Model Defaults (`fractalpus.config.json`)** | L0 `gemini-4-neon-xhigh` · L1 `gemini-helium-high` · L2 `gemini-helium-medium` · L3 `gemini-helium-medium` · Worker `gemini-helium-low` | `fractalpus.config.json` (`models`) |
| **Shift Budgets (Turns)** | L0 `38/50` · L1–L3 `36/48` | `fractalpus.config.json` (`shift_budgets`) |
| **Gear & Auto-Transmission** | `cruise` (`auto_transmission: true`) | `fractalpus.config.json` (`gear_state`) |
| **Topology & Sniper Fast Path** | `#unlimited` (`null` caps) · `sniper_max_files: 20` | `fractalpus.config.json` (`topology`) |
| **Native Hook Latency (`<5ms` target)** | `PENDING / NOT YET MEASURED` | `docs/FOOM_RECEIPT.md` |
| **`#368` Holdout Status** | 24-cluster: `PENDING / NOT YET MEASURED` · 12-cluster live: `FALSIFIED` (`e < 20`) | `docs/FOOM_RECEIPT.md` |

<details>
<summary>Live Inventory (147 CLI commands · 16 PCP roles · 29 skills · 18 Blood crates)</summary>

- **Native Blood Crates (18):** `architect` · `autopilot` · `bus_comms` · `cli` · `hooks` · `humanizer` · `intel` · `kernel` · `lifecycle` · `mcp` · `memory` · `octopus_brain` · `oracle_rsi` · `podcast` · `quality_gates`
  `smartscripts` · `sys_ffi` · `wire_mesh`
- **PCP Roles (16):** `architect` · `blood_worker` · `bounty_hunter` · `builder` · `chief_of_staff` · `coordinator` · `formal_prover` · `ghost_hands_operator` · `integrator` · `mutation_verifier` · `oss_diplomat`
  `researcher` · `showrunner` · `skeptic` · `taste_critic` · `verifier`
- **Skills (29):** `/astra-sniper` · `/auto-composer` · `/blood` · `/borax-party` · `/chief-of-staff` · `/compose-now` · `/cul` · `/exorcise` · `/gh-board` · `/gh-portal` · `/humanizer` · `/hunt-smartscripts`
  `/init-org` · `/jev` · `/l0` · `/l1` · `/l2` · `/l3` · `/ops-delegate` · `/pcp` · `/peer-reviewer` · `/podcast` · `/recover-intent` · `/research-plan` · `/rsi-loop` · `/setup-keys` · `/shatter` · `/shift-handoff`
  `/upgrade`
- **CLI Commands (147):** `fractalpus arch-svg` · `fractalpus architect` · `fractalpus auction` · `fractalpus auto-upgrade` · `fractalpus autocurriculum` · `fractalpus autophagy-bot` · `fractalpus autopilot`
  `fractalpus autopilot-verify` · `fractalpus belief-dag` · `fractalpus benchmark` · `fractalpus blackboard` · `fractalpus board` · `fractalpus bon-mav` · `fractalpus bus` · `fractalpus capabilities`
  `fractalpus capsule` · `fractalpus cartridge` · `fractalpus causal-replay` · `fractalpus ci` · `fractalpus ci-local` · `fractalpus ci-triage` · `fractalpus ci-watcher` · `fractalpus compose` · `fractalpus config`
  `fractalpus consent-onboarding` · `fractalpus contradiction-scan` · `fractalpus contribute` · `fractalpus crosscheck` · `fractalpus crucible-gen4` · `fractalpus crucible-gen4-live` · `fractalpus crystallize`
  `fractalpus cul` · `fractalpus cul-backends` · `fractalpus daemon-watchdog` · `fractalpus deliverable-qa` · `fractalpus discover` · `fractalpus distill-mind` · `fractalpus doctor` · `fractalpus dogfood`
  `fractalpus epistemic` · `fractalpus epistemic-cal` · `fractalpus eval` · `fractalpus evo-daemon` · `fractalpus exorcise` · `fractalpus experiment-scientist` · `fractalpus fault-taxonomy` · `fractalpus feature-bench`
  `fractalpus fleet` · `fractalpus gear` · `fractalpus genius-capsule` · `fractalpus gh-browser-farm` · `fractalpus gh-cerebellum` · `fractalpus gh-gauntlet` · `fractalpus gh-portal` · `fractalpus gh-screenspot`
  `fractalpus gh-som-zoom` · `fractalpus graveyard` · `fractalpus gravity-well` · `fractalpus handoff-capsule` · `fractalpus handoff-compress` · `fractalpus hands` · `fractalpus hardware-probe`
  `fractalpus headless-audit` · `fractalpus hemorrhage-audit` · `fractalpus humanizer` · `fractalpus hunt-smartscripts` · `fractalpus init` · `fractalpus install` · `fractalpus intel` · `fractalpus intervention-credit`
  `fractalpus jev` · `fractalpus jev-craft` · `fractalpus jit` · `fractalpus keys` · `fractalpus leaderboard` · `fractalpus lifecycle-audit` · `fractalpus live-probes` · `fractalpus mcp` · `fractalpus meld-sync`
  `fractalpus memory` · `fractalpus merkle` · `fractalpus metrics` · `fractalpus models` · `fractalpus native-cutover` · `fractalpus neuro-pbt` · `fractalpus octopus-census` · `fractalpus onboard`
  `fractalpus oss-shield` · `fractalpus peer-review` · `fractalpus persona-race` · `fractalpus perturbation` · `fractalpus pheromones` · `fractalpus plan-council` · `fractalpus playbook` · `fractalpus podcast`
  `fractalpus podcast-bench` · `fractalpus preset` · `fractalpus prior-art-gate` · `fractalpus profile` · `fractalpus prompt-audit` · `fractalpus proof-verify` · `fractalpus quorum` · `fractalpus race`
  `fractalpus recover-intent` · `fractalpus release-train` · `fractalpus reopen-ideas` · `fractalpus reopen-radar` · `fractalpus route` · `fractalpus rsi` · `fractalpus rubric-antibodies` · `fractalpus sale-dala`
  `fractalpus scar` · `fractalpus screenspot-bench` · `fractalpus script` · `fractalpus shadow-rsi` · `fractalpus shatter` · `fractalpus ship` · `fractalpus ship-sharded` · `fractalpus skills-mesh`
  `fractalpus smartscript-bench` · `fractalpus smartscript-compile` · `fractalpus smartscripts` · `fractalpus specialization` · `fractalpus stack-profile` · `fractalpus status` · `fractalpus stigmergic-board`
  `fractalpus stigmergy` · `fractalpus supervisor-daemon` · `fractalpus tablets` · `fractalpus team` · `fractalpus top` · `fractalpus topology` · `fractalpus train` · `fractalpus truth-check` · `fractalpus upgrade`
  `fractalpus v3-doctor` · `fractalpus v3-status` · `fractalpus verify-falsify` · `fractalpus vitals` · `fractalpus voi-plan` · `fractalpus wal-motif` · `fractalpus watch` · `fractalpus wire` · `fractalpus wire-mesh`
  `fractalpus witness-audit` · `fractalpus work-market` · `fractalpus worktree`

</details>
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

Before opening a PR, run the local checks:

```bash
python -B -m pytest -q
python -B scripts/anti_theater_guard.py --repo-root . --strict
python -B scripts/check_public_hygiene.py
python -B scripts/check_release_parity.py
```

---

## License

MIT + NO CLAUDE License (**MITNC-1.0**, `SPDX-License-Identifier: LicenseRef-MITNC-1.0`) — see [`LICENSE`](LICENSE). The [upstream license](https://github.com/the-shop/mitnc) grants MIT-style permissions while excluding Anthropic, PBC and specified affiliates, crawlers, training pipelines, and automated systems from all license rights.

<p align="center">
  <img src="assets/logo.svg" alt="Fractalpus Emblem" width="28" height="28" /><br/>
  <sub><strong>Fractalpus</strong> &middot; <em>Octopus fractalis agenticus</em> &middot; Distributed intelligence, one config file.</sub>
</p>
