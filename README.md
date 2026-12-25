**Paste `https://github.com/josh-p-dev/Fractalpus` into your agent and tell it what you want to build (or 'Set this up for me').**

<p align="center">
  <img src="assets/fractalpus-v3-banner.svg" alt="Fractalpus v3 — Living Agentic Org OS obsidian bioluminescent hero banner featuring the Octopus fractalis agenticus emblem and five core capabilities" width="100%" />
</p>

<h2 align="center">One Chat Becomes a Self-Verifying, Parallel Engineering Org</h2>

<p align="center">
  <strong>Disjoint parallel arms. Lossless <code>/pcp</code> shift relays. 32/32 immutable safety rails. $0-first visual QA.</strong><br/>
  Pure Python 3.10+ stdlib &middot; Zero runtime dependencies &middot; One config file &middot; Live in 60 seconds.
</p>

<p align="center">
  <a href="#license"><img alt="License: MITNC-1.0" src="https://img.shields.io/badge/license-MITNC--1.0-6d28d9?style=flat-square&amp;labelColor=0f172a" /></a>
  <img alt="Version: 3.8.2" src="https://img.shields.io/badge/version-3.8.2-7e22ce?style=flat-square&amp;labelColor=0f172a" />
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-0e7490?style=flat-square&amp;labelColor=0f172a" />
  <img alt="Dependencies: zero" src="https://img.shields.io/badge/dependencies-zero-047857?style=flat-square&amp;labelColor=0f172a" />
  <a href="llms.txt"><img alt="Agent-Native: llms.txt" src="https://img.shields.io/badge/agent--native-llms.txt-6b21a8?style=flat-square&amp;labelColor=0f172a" /></a>
</p>

<p align="center">
  <a href="#what-fractalpus-is"><strong>What It Is</strong></a> &middot;
  <a href="#60-second-install--quickstart"><strong>Quickstart</strong></a> &middot;
  <a href="#the-living-organism-architecture"><strong>Architecture</strong></a> &middot;
  <a href="#honest-live_verified-receipts"><strong>Receipts</strong></a> &middot;
  <a href="#ghost-hands-universal-actuation--north-star--honesty-ladder"><strong>Ghost Hands</strong></a> &middot;
  <a href="#documentation-hub--contributing"><strong>Docs</strong></a>
</p>

> [!TIP]
> **For Agents Reading This Repo:** Read [`llms.txt`](llms.txt) for the compact machine contract, or [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) for cross-OS setup and config schemas.

---

## What Fractalpus Is

Single-thread AI chat feels fast for twenty minutes — then context rots, parallel edits collide, and frontier quota burns down on routine diffs. **Fractalpus** is a zero-dependency Python 3.10+ control plane that turns a single chat into a self-verifying, parallel engineering org inside any repository. It coordinates strictly disjoint workers behind `owned_globs` locks, rotates long sessions losslessly via compiled `/pcp` shift handoffs, and enforces AST-backed immutable safety rails on every change.

---

## 60-Second Install & Quickstart

```bash
pip install \
  https://github.com/josh-p-dev/Fractalpus/releases/download/v3.8.2/fractalpus-3.8.2-py3-none-any.whl
fractalpus install --mode copy
fractalpus init --auto
fractalpus doctor --fix
fractalpus status
```

- `fractalpus install --mode copy` installs plugin hooks, skills, and rules cleanly into your environment.
- `fractalpus init --auto` profiles your repo toolchain, writes `.ops/fractalpus.lock.json`, and detects `github.repo` from `origin`.
- `fractalpus doctor --fix` verifies runtime health and applies safe repairs.
- `fractalpus status` reports live org state, active shifts, and configuration health.

> **Track `main` or upgrade an existing install:** `fractalpus upgrade --from-github --ref main --auto-upgrade` (or `--latest` for the newest release wheel). Local editable contributors can run `pip install -e . && fractalpus install`.

---

## The Living Organism Architecture

Fractalpus splits execution across bounded, fail-closed tiers wired through SHA-256-synced hooks, a pure-stdlib Python control plane, and an optional native Rust DXGI desktop/browser runtime.

```text
L0 (strategy & ground-truth)
 └── L1 (domain lead; direct chief_of_staff ops)
      └── L2 (feature coordinator; strict delegation)
           └── Mode A L3 (branch/shift execution lead)
                └── /swarm atomic workers (disjoint owned_globs)
```

- **`#unlimited` disjoint parallelism:** Default topology caps are `null` across all tiers in `fractalpus.config.json`, bounded only by strict non-overlapping file ownership (`one writer per file`) and real task coupling.
- **1-hop sniper fast path (`sniper_max_files: 20`):** Focused fixes up to `20` files route directly via `fractalpus bus launch-sniper`; multi-subsystem waves keep strict 4-tier `L0 -> L1 -> L2 -> Mode A L3 -> /swarm` isolation.
- **Lossless `/pcp` shift relay:** Compiled `5 × 9` Post-Compaction Prompts (`levels × roles`) and shift budgets rotate sessions cleanly before context compaction degrades execution.
- **QualityMaxx gearing (Rev 40 defaults):** `auto_transmission: true` (`cruise` default) routes L0/L1/L2 coordinators and leaf workers across configured model tiers with zero banned models.
- **Safety & verification rails:** `32/32` AST-backed `immutable_rails` (`exit 3`), independent read-only verifiers, and real GitHub PRs gate merges to `main`.

Deep dives: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) and [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md).

---

## Honest `LIVE_VERIFIED` Receipts

Every claim in Fractalpus follows the **Honesty Ladder** (*Intended* != *Implemented* != *Tested* != *Merged* != *Verified Live*). Live inventory metrics below are synced directly from the repository:

<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->
| Metric | Live Value | Source |
| :--- | :--- | :--- |
| **Version** | `v3.8.2` | `pyproject.toml` |
| **Top-Level CLI Commands** | `84` | AST (`fractalpus_cli.py` + `fractalpus/commands/`) |
| **Bundled Skills** | `18` | `skills/*/SKILL.md` |
| **PCP Matrix** | `5 × 9` (`5` levels × `9` core roles) | `pcp/levels/` × `pcp/roles/` |
| **Live Scripts** | `69` | `scripts/*.py` |
| **Core Python Modules** | `431` | `fractalpus/**/*.py` |
| **Registered Organ Probes** | `10` (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`) | `fractalpus/organ_probes/` |
| **Model Defaults (Rev 40)** | L0 `gemini-4-neon-xhigh` · L1 `gemini-4-neon-high` · L2 `gemini-4-neon-medium` · L3 `gemini-helium-high` · Worker `gemini-helium-medium` | `fractalpus.config.json` (`models`) |
| **Shift Budgets (Turns)** | L0 `50/60` · L1–L3 `15/20` | `fractalpus.config.json` (`shift_budgets`) |
| **Gear & Auto-Transmission** | `cruise` (`auto_transmission: true`) | `fractalpus.config.json` (`gear_state`) |
| **Topology & Sniper Fast Path** | `#unlimited` (`null` caps) · `sniper_max_files: 20` | `fractalpus.config.json` (`topology`) |

<details>
<summary>Live Inventory (84 CLI commands · 9 PCP roles · 18 skills)</summary>

- **PCP Roles (9):** `architect` · `builder` · `chief_of_staff` · `coordinator` · `integrator` · `mutation_verifier` · `researcher` · `skeptic` · `verifier`
- **Skills (18):** `/astra-sniper` · `/borax-party` · `/chief-of-staff` · `/cul` · `/exorcise` · `/gh-board` · `/init-org` · `/l0` · `/l1` · `/l2` · `/l3` · `/ops-delegate` · `/pcp` · `/peer-reviewer` · `/research-plan`
  `/rsi-loop` · `/shift-handoff` · `/upgrade`
- **CLI Commands (84):** `fractalpus architect` · `fractalpus auction` · `fractalpus autocurriculum` · `fractalpus autophagy-bot` · `fractalpus autopilot` · `fractalpus benchmark` · `fractalpus blackboard`
  `fractalpus board` · `fractalpus bon-mav` · `fractalpus bus` · `fractalpus capabilities` · `fractalpus capsule` · `fractalpus cartridge` · `fractalpus causal-replay` · `fractalpus ci` · `fractalpus ci-local`
  `fractalpus ci-triage` · `fractalpus config` · `fractalpus contribute` · `fractalpus crosscheck` · `fractalpus cul` · `fractalpus discover` · `fractalpus doctor` · `fractalpus dogfood` · `fractalpus eval`
  `fractalpus evo-daemon` · `fractalpus exorcise` · `fractalpus experiment-scientist` · `fractalpus fleet` · `fractalpus gear` · `fractalpus gh-browser-farm` · `fractalpus gh-cerebellum` · `fractalpus gh-gauntlet`
  `fractalpus gh-screenspot` · `fractalpus gh-som-zoom` · `fractalpus graveyard` · `fractalpus hands` · `fractalpus init` · `fractalpus install` · `fractalpus jev` · `fractalpus jit` · `fractalpus leaderboard`
  `fractalpus live-probes` · `fractalpus mcp` · `fractalpus memory` · `fractalpus merkle` · `fractalpus metrics` · `fractalpus models` · `fractalpus neuro-pbt` · `fractalpus onboard` · `fractalpus oss-shield`
  `fractalpus peer-review` · `fractalpus pheromones` · `fractalpus preset` · `fractalpus profile` · `fractalpus proof-verify` · `fractalpus quorum` · `fractalpus race` · `fractalpus route` · `fractalpus rsi`
  `fractalpus scar` · `fractalpus script` · `fractalpus shadow-rsi` · `fractalpus ship` · `fractalpus smartscripts` · `fractalpus specialization` · `fractalpus stack-profile` · `fractalpus status`
  `fractalpus stigmergic-board` · `fractalpus stigmergy` · `fractalpus supervisor-daemon` · `fractalpus tablets` · `fractalpus team` · `fractalpus top` · `fractalpus topology` · `fractalpus train` · `fractalpus upgrade`
  `fractalpus v3-doctor` · `fractalpus v3-status` · `fractalpus vitals` · `fractalpus voi-plan` · `fractalpus watch` · `fractalpus wire` · `fractalpus worktree`

</details>
<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->

Release-by-release history lives in [`CHANGELOG.md`](CHANGELOG.md). Benchmark receipts, negative results, inconclusive trials, and historical wave logs live in [`docs/EXPERIMENTS.md`](docs/EXPERIMENTS.md).

---

## Ghost Hands (Universal Actuation) — North Star & Honesty Ladder

**North Star:** Project Ghost Hands (`MAX CUL v4`) aims to give agents safe, non-intrusive keyboard-and-mouse actuation across **any** desktop app (IDEs, CAD/3D, Office, Win32/Electron/Qt, DirectX/canvas) plus parallel real Chrome/Edge browser tabs without stealing human focus (`before_hwnd == after_hwnd`).

**Current Honesty Ladder Status:**

| Surface | Cost Model | Current Status |
| :--- | :--- | :---: |
| **`TierPolicy`, `.ops/cul_kill_switch`, `[UNTRUSTED_WEB_CONTENT]` fencing, per-tab isolation & receipt logging** | `$0.00` local pure Python | `UNIT_VERIFIED` |
| **Local UIA / DXGI / `PrintWindow` / DOM / SmartScripts deterministic perception & replay** | `$0.00` local (host-dependent) | `UNIT_VERIFIED` *(runtime requires host binary/CDP)* |
| **Tier 3 visual grounding via optional hosted `jev-1.16.0` Vision API (`https://api.typesafe.ai`)** | Paid hosted API (optional via `JEV_API_KEY`) | `LIVE_VERIFIED` *(optional external API; deterministic offline parity)* |
| **End-to-end zero-AXTree multi-app autonomous actuation across arbitrary desktop software** | Hybrid local `$0` + optional hosted Jev | **North Star** *(active roadmap)* |

Hard safety invariants stay fail-closed: **Strict Anti-CAPTCHA-Bypass Law**, `[UNTRUSTED_WEB_CONTENT]` data fencing, atomic `.ops/cul_kill_switch` (`exit 2`, `"abstained": true`), loopback-only CDP (`127.0.0.1`), and the **Hard Privacy Rail** (real captures stay strictly outside git).

Full specification and setup: [`docs/GHOST-HANDS-CUL.md`](docs/GHOST-HANDS-CUL.md).

---

## Documentation Hub & Contributing

| Document | Purpose |
| :--- | :--- |
| [`docs/README.md`](docs/README.md) | Complete documentation hub (core guides, reference, archive) |
| [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) | Cross-OS install, config schemas, and onboarding contract |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Control-plane, topology, hook, and organ architecture |
| [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md) | Verified capability matrix and rollout status |
| [`docs/ROADMAP.md`](docs/ROADMAP.md) | Active milestones and next-version plans |
| [`docs/GHOST-HANDS-CUL.md`](docs/GHOST-HANDS-CUL.md) | Ghost Hands (`MAX CUL v4`) desktop & browser actuation |
| [`docs/OSS-SECURITY-SHIELD.md`](docs/OSS-SECURITY-SHIELD.md) | Security shield, privacy rails, and threat model |
| [`docs/EXPERIMENTS.md`](docs/EXPERIMENTS.md) | Benchmark index, Honesty Ladder framing, and research archive |
| [`CHANGELOG.md`](CHANGELOG.md) | Full SemVer release ledger |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Contributor workflow, PR rules, and verification commands |
| [`llms.txt`](llms.txt) | Compact agent-native machine contract |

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
