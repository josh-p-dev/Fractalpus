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
  <img alt="Version: 3.8.1" src="https://img.shields.io/badge/version-3.8.1-7e22ce?style=flat-square&amp;labelColor=0f172a" />
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-0e7490?style=flat-square&amp;labelColor=0f172a" />
  <img alt="Dependencies: zero" src="https://img.shields.io/badge/dependencies-zero-047857?style=flat-square&amp;labelColor=0f172a" />
  <a href="llms.txt"><img alt="Agent-Native: llms.txt" src="https://img.shields.io/badge/agent--native-llms.txt-6b21a8?style=flat-square&amp;labelColor=0f172a" /></a>
</p>

<p align="center">
  <a href="#why-fractalpus"><strong>Why</strong></a> &middot; <a href="#built--verified-by-fractalpus-itself"><strong>Meta-Proof</strong></a> &middot; <a href="#60-second-quickstart"><strong>Quickstart</strong></a> &middot; <a href="#whats-new-in-v3x"><strong>What's New</strong></a> &middot; <a href="#the-living-organism-architecture"><strong>Architecture</strong></a> &middot; <a href="#brutal-scientific-honesty--prior-art-pyramid"><strong>Honesty</strong></a> &middot; <a href="#defaults-peer-reviewers--upgrading"><strong>Defaults</strong></a> &middot; <a href="#reference-vault"><strong>CLI &amp; Skills</strong></a> &middot; <a href="#contributing--join-the-builders"><strong>Contribute</strong></a>
</p>

```bash
pip install \
  https://github.com/josh-p-dev/Fractalpus/releases/download/v3.8.1/fractalpus-3.8.1-py3-none-any.whl
fractalpus install --mode copy
fractalpus init --auto
fractalpus v3-status
```

> [!TIP]
> **For Agents Reading This Repo:** Start with [`docs/AGENT-ONBOARDING-INTERVIEW.md`](docs/AGENT-ONBOARDING-INTERVIEW.md) for the interactive setup and capability interview — ending with a **Session Zero** handoff to the user's first official pinned `[L0]`. Read [`llms.txt`](llms.txt) for the compact machine contract, or [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md) for config schemas and cross-OS setup.

---

## Why Fractalpus

Single-thread AI chat feels fast for twenty minutes — then context rots, edits collide on the same files, and frontier quota burns down on boilerplate. **Fractalpus turns one chat into a self-verifying, parallel engineering org inside your repository.**

| Normal AI Chat | Fractalpus `v3.7.0` |
| :--- | :--- |
| **Context rot degrades long runs** — requirements fade as the window fills. | **Lossless `/pcp` shift relay** — auto-rotates before compaction using a compiled `5×9` DRY PCP matrix and digest-verified `ShiftCapsuleV1` handoffs. |
| **One slow sequential loop** editing one file at a time. | **Strictly disjoint parallel arms** — `L0 → L1 → L2 → L3 → /swarm` fans out behind mechanical `owned_globs` locks, while `<=10`-file fixes take the 1-hop sniper fast path. |
| **Frontier quota wasted on typos** and routine diffs. | **Adaptive model gearing & unlimited fan-out** — shift across `eco`, `cruise`, `high`, and `overdrive` gears with physics-bounded concurrency (CoDel + AIMD + USL). |
| **Hallucinated symbols & silent regressions** slip onto `main`. | **32/32 immutable rails & real GitHub PRs** — AST-backed `exit 3` rails, `scripts/symbol_guard.py`, `borax_stub_audit.py --strict`, and independent read-only verifiers gate every merge. |
| **Blind to UI bugs or burning vision tokens** on every frame. | **$0-first MAX CUL visual QA** — native Rust DXGI `cul_cli.exe` (`8` Windows backends) plus Playwright/CDP browser QA run local Tier `0 → 1 → 2` perception before paid fallback, behind a fail-closed kill-switch. |
| **Repeats the same mistakes** across every fresh session. | **Bi-temporal Causal Graveyard v2 & SmartScripts JIT** — receipt-verified scars (<code>NC&#8209;RSI&#8209;1</code>) block repeat failures while $0-token compiled SmartScripts heal on drift (<code>NC&#8209;RSI&#8209;2</code>). |
| **Heavy LLM calls for trivial routing** and triage. | **Live Jev System-1 acceleration** — sub-200ms `jev-1.16.0` text and `512×512` vision pyramid with hash-chained SHA-256 inference receipts (`matches_raw_bytes=true`). |

### How It Works in 30 Seconds

1. **Give `L0` a goal** — state the outcome once; `L0` decomposes work across domains instead of babysitting individual diffs.
2. **Mechanical fan-out onto disjoint files** — strict 4-tier routing (`L0 → L1 → L2 → L3 → /swarm`) locks non-overlapping file slices per writer; focused `<=10`-file fixes take the 1-hop sniper fast path.
3. **Independent verification & real GitHub PRs** — read-only verifiers, `32/32` AST-backed immutable rails (`exit 3`), and zero-stub audits gate every branch before it merges to `main`.
4. **Lossless `/pcp` relay & compounding memory** — verified handoffs rotate long sessions into fresh context while Causal Graveyard v2 scars and compiled SmartScripts carry every lesson forward.

---

## Built & Verified by Fractalpus Itself

<p align="center">
  <img src="assets/fractalpus-hero.jpg" alt="FRACTALPUS — Octopus fractalis agenticus hero illustration" width="420" /><br/>
  <sub><em>Octopus fractalis agenticus</em> — two-thirds of the neurons live in the arms.</sub>
</p>

The medium is the message. Fractalpus builds, audits, releases, and self-upgrades itself through its own disjoint multi-tier swarms. Every claim below maps to a concrete `v3.7.0` command receipt and an explicit Honesty Ladder tier.

| Proof Surface | Verified Evidence | Honesty Tier |
| :--- | :--- | :---: |
| **Self-Built `v3.7.0` Release** | **`v3.7.0` LIVE on `main`**, **`90+` PRs merged**, **`24/24` live probes** (`capabilities --verify-live`), and **`9/9` active-default organs** (`organ_activation_audit --strict`). | `LIVE_VERIFIED` |
| **Cellular Monolith Surgery** | **`-24,000+` net monolith LOC eliminated** via self-dogfooded cellular surgery (`-12,089+` LOC in `v3.6.0` across `specialization_selector.py`, `fractalpus_cli.py`, and `org_bus.py` + `-12,197` LOC in Wave 11 across `org_bus_supervisor.py` & `org_vitals.py`). | `LIVE_VERIFIED` |
| **Nuclear Test Diet & 1-Shard CI** | Down to **~29 lean behavioral/security/packaging invariant suites** (`<60s` 1-shard CI) with zero wave-snapshot slop. | `LIVE_VERIFIED` |
| **Signed Release & Zero-Rust Binaries** | **`2m13s` GitHub Release** with **7 SHA-256 + SLSA v1 provenance assets**, including prebuilt zero-Rust Windows `cul_cli.exe` / `culd.exe` binaries. | `LIVE_VERIFIED` |
| **Auto-Transmission, Healing & Autonomy** | Hosted **`jev-1.16.0` HTTPS API** (`https://api.typesafe.ai`, strictly optional via `JEV_API_KEY` with deterministic offline parity) powering Auto-Transmission default-ON (`cruise`), `fractalpus architect` + `init` Amdahl Contention Scan, `fractalpus exorcise`, Procedural Cerebellum Auto-Compiler, Live Emergent Cracked Squads, Layer-4 Sleep Autophagy, and 3-Axis Non-Ceiling Frontier Eval Arena (`SingularityArena`). | `LIVE_VERIFIED` |
| **Immutable Safety Rails & Anti-Slop** | **`32/32` AST-backed `immutable_rails`** (`python -B -m fractalpus.rsi.immutable_rails --self-check`, `exit 3`), `borax_stub_audit.py --strict`, and `anti_theater_guard.py --strict`. | `LIVE_VERIFIED` *(rails: `UNIT_VERIFIED`)* |

<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->
| Metric | Live Value | Source |
| :--- | :--- | :--- |
| **Version** | `v3.8.1` | `pyproject.toml` |
| **Top-Level CLI Commands** | `82` | AST (`fractalpus_cli.py` + `fractalpus/commands/`) |
| **Bundled Skills** | `18` | `skills/*/SKILL.md` |
| **PCP Matrix** | `5 × 9` (`5` levels × `9` core roles) | `pcp/levels/` × `pcp/roles/` |
| **Live Scripts** | `68` | `scripts/*.py` |
| **Core Python Modules** | `376` | `fractalpus/**/*.py` |
| **Shift Budgets (Turns)** | L0 `50/60` · L1–L3 `15/20` | `fractalpus.config.json` (`shift_budgets`) |
| **Gear & Auto-Transmission** | `cruise` (`auto_transmission: true`) | `fractalpus.config.json` (`gear_state`) |
| **Parallelism Default** | `#unlimited` (`null` caps across all tiers) | `fractalpus.config.json` (`topology`) |
<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->

> [!IMPORTANT]
> **Honesty Ladder Discipline:** `UNIT_VERIFIED` != `LIVE_VERIFIED`, and unverified claims never ship. Inconclusive trials, ceiling effects, and negative live runs are published openly in [Brutal Scientific Honesty & Prior-Art Pyramid](#brutal-scientific-honesty--prior-art-pyramid).

---

## 60-Second Quickstart

Zero runtime dependencies. Python `3.10+`. Works inside any existing repository in four steps.

### Step 1 — Install & Initialize

```bash
pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v3.8.1/fractalpus-3.8.1-py3-none-any.whl
# Or track main: pip install "fractalpus @ git+https://github.com/josh-p-dev/Fractalpus.git@main"
fractalpus install --mode copy
fractalpus init --auto
```

`init --auto` profiles polyglot toolchains (Python, TypeScript, Rust, Go), writes `.ops/fractalpus.lock.json`, and auto-detects `github.repo` from `origin`. Pass `--airgap` for zero-leakage mode or `--bootstrap-main` on repositories with an unborn `HEAD`.

### Step 2 — Verify Live Health

```bash
fractalpus v3-status
fractalpus v3-doctor --fix
fractalpus capabilities --verify-live
fractalpus discover
fractalpus vitals --assert-live
```

Confirms installed runtime health, applies safe auto-fixes, probes live capabilities, discovers available tools and gaps, and asserts org vitals are live.

### Step 3 — Coordinate & Inspect

```bash
fractalpus board board
fractalpus bus status --tree
fractalpus bus launch-one --level L1 --role chief_of_staff \
  --slot l1_cos --title "L1 Chief of Staff" \
  --brief-file <brief.md> --output-dir <run_dir>
fractalpus metrics
```

Inspects the live GitHub Epic/Sub-Issue board, renders the active multi-tier bus tree, dispatches a scoped `L1` lead from its brief, and reports live operational metrics.

### Step 4 — Stay Current

```bash
# Single repo tracking main:
fractalpus upgrade --from-github --ref main --auto-upgrade
# Upgrade every registered repo in your fleet:
fractalpus upgrade --all-repos
```

Prefer pinned releases? Run `fractalpus upgrade --from-github --latest` to pull the newest verified GitHub Release wheel.

> **Local editable contributors:**
>
> ```bash
> git clone https://github.com/josh-p-dev/Fractalpus.git && cd Fractalpus
> pip install -e .
> fractalpus install
> ```

---

## What's New in v3.x

### `v3.8.1` — Latest, Live on `main`

Minor release shipping **Box A+Z Frontier Singularity** (`research_swarm` Main-Content Extractor & Bi-Temporal Prior-Art Pyramid, Ghost Hands 3-Tier Visual Grounding Cascade & Live Procedural Cerebellum Compilation, Non-Ceiling Self-Evolving Pareto Archive Loop), **Wave 11 Monolith Surgery (`-12,197` Net LOC)**, **Crucible & Arena Cures**, and the **Fail-Closed Living-Docs Parity Gate**:

- **Box A-1+Z-2 `research_swarm` & Bi-Temporal Prior-Art Pyramid (`#2065`/`#2055`):** Stdlib Main-Content Extractor and Stigmergic Bi-Temporal Prior-Art Pyramid with hosted `jev-1.16.0` claim supersession.
- **Box A-2+A-3 Ghost Hands 3-Tier Grounding & Live Procedural Cerebellum (`#2128`/`#2057`):** 3-tier universal visual grounding cascade (`1.00` vs `0.40` synthetic ScreenSpot hit rate) and live Procedural Cerebellum compilation (`39.52x` replay speedup).
- **Box Z-1 Self-Evolving Pareto Archive Loop (`#2136`/`#2056`):** GEPA + Darwin Gödel Machine + AlphaEvolve Pareto archive loop with live hosted `jev-1.16.0` reflection, `AUTO_REVERT`, and immutable rail firewall.
- **Wave 11 Monolith Surgery (`-12,197` Net LOC) & 4 RSI Cures (`#2072`/`#2058`, `#2025`):** Split `org_bus_supervisor` and `org_vitals` into 19 acyclic cells alongside Jev SSOT drift, `rebind.py`, `reap_orphans.py`, and `architect scan .` cures.
- **Crucible Polish, Frontier Arena & Living-Docs Parity (`#2073`, `#2134`, `#2135`, `#2161`):** `<1s` `doctor --fix --dry-run` (`717ms`) with warn-only exit `0`, `exorcise --live-jev` JSON receipts, `singularity_arena --frontier` Axis 3 (`PROMOTE`), fresh-clone `organ_activation_audit --strict` (`9/9`) & `capabilities --verify-live` (`24/24`), and fail-closed Living-Docs Parity Gate (`cli=62`, `skills=18`, `roles=9`).

> [!NOTE]
> **Next Horizon:** `v3.8.0+` milestones are tracked on [`docs/ROADMAP.md`](docs/ROADMAP.md).

### `v3.6.0` — Self-Dogfooded Cellular Monolith Surgery & Procedural Cerebellum

Minor release shipping **Self-Dogfooded Cellular Monolith Surgery (`-12,089+` Net LOC across 3 God-Files)**, the **Procedural Cerebellum Auto-Compiler & Layer-4 Sleep Autophagy**, and **100% Cure of `v3.5.0` Crucible, Arena & Public-Surface Audit Defects**:

- **Self-Dogfooded Cellular Monolith Surgery (`-12,089+` Net LOC across 3 God-Files):** Split `fractalpus/specialization_selector.py` (`5,861 -> 140 LOC`, `-5,721` LOC across 18 cells + live emergent squads + hosted `jev-1.16.0` candidate scorer + zero-config polyglot domain synthesis, `#2003`/`#2048`), split `scripts/fractalpus_cli.py` (`10,278 -> 7,234 LOC`, `-3,044` LOC via self-dogfooded `fractalpus architect` + live `fractalpus architect` CLI `#2027` + single-class method-group splits `#2031` + AST command discovery in `sync_living_docs.py`, `#1997`/`#2049`), and split `scripts/org_bus.py` (`-3,324` LOC into 24 dynamic bus cells + unified `org_bus`/`scripts.org_bus` module alias eliminating dual-import xdist CI hangs, `#2036`/`#2046`/`#2051`/`#2052`).
- **Procedural Cerebellum, Ghost Hands Choreography & Layer-4 Autophagy:** Shipped the `v3.6.0` Procedural Cerebellum Auto-Compiler (`#1996`/`#2039`), verified `v3.5.0` Ghost Hands Multi-App Choreographer + private `GhostTraceV2` + 28-tab SOTA Prior-Art Research Swarm with hosted `jev-1.16.0` receipts (`#1995`/`#2035`), cured Layer-4 Sleep Autophagy precision/latency & `<5s` Ops Autopilot hosted `jev-1.16.0` receipts (`#1993`/`#2037`), and converted `fractalpus/smartscripts/__init__.py` to PEP 562 lazy `__getattr__` (`#2024`/`#2047`).
- **100% of `v3.5.0` Crucible, Arena & Public-Surface Audit Defects Cured:** Fixed all public-surface audit drifts + permanent `README.md` link gate + dynamic `llms.txt` counts (`#2015`, `#2016`, `#2017`/`#2043`), cured standalone plugin install issues (`#2018`/`#2034`, `#2038`/`#2041`), added `fractalpus init` fail-open `<5s` Amdahl Contention Scan stdout (`#2028`/`#2050`), hardened Arena `d1_capabilities_live` clean git-archive tarball probes (`24/24 PASS`) & `3.26×` faster deduplicated parallel `doctor` (`45 -> 22` checks, `#2029`, `#2032`/`#2045`), and cured `exorcise` README/VISION Bucket B exclusion + `CLAUDE.md` H1 preservation + daemon-threaded `<5s` contention radar guard (`#2030`/`#2042`).
- **Core `v3.6.0` Platform Highlights:** `fractalpus architect` (Polyglot Amdahl Contention Radar + Strangler-Fig Cellular Splitter + `<5s` scan in `init`), `fractalpus exorcise` (5-phase brownfield healing & rule-slop composting), **Hosted `jev-1.16.0` Auto-Transmission** (`https://api.typesafe.ai`, strictly optional via `JEV_API_KEY` with deterministic offline parity; `cruise` default-ON), **Project Ghost Hands (`MAX CUL v4`)** with zero-Rust prebuilt SHA-256 `cul_cli.exe`/`culd.exe`, **Live Emergent Cracked Squads**, **Procedural Cerebellum Auto-Compiler & SmartScripts v2 Hybrid DAG**, **Layer-4 Sleep Autophagy & 4-Layer Anti-Fossilization Reflex**, and the **3-Axis Non-Ceiling Frontier Eval Arena (`SingularityArena`)**.

### `v3.5.0` — 2027 Swarm-Native Cellular Architecture & Living Organism

Minor release shipping the **2027 Swarm-Native Cellular Architecture**, **Rev 37/38 Autonomic Anti-Fossilization & Zero-Drag CI**, **Unified Living Organism & SmartScripts v2**, and **Downstream Crucible Fixes (`3.19×` `doctor` speedup)**:

- **2027 Swarm-Native Cellular Architecture (Epic `#1917`):** Self-registering cellular CLI/bus/organ-probe kernel, CoS allowlist, fail-closed Pre-PR gate (`#1947`), Polyglot `fractalpus architect` Amdahl Contention Radar + Strangler Planner + `/exorcise --modularize` (`#1955`), and Embedded 2027 Cellular Taste with the hosted `jev-1.16.0` Anti-Fossilization Judge (`#1985`).
- **Rev 37/38 Autonomic Anti-Fossilization & Zero-Drag CI:** Nuclear test diet (`341 -> 26` pure invariant tests, `-182,342 LOC`, ~1 min 1-shard CI), dynamic `ci_router.py`, AST Cement-Test & SSOT-Shadow Killer (`#1982`), Layer-4 Sleep Autophagy & Entropy Reaper (`#1981`), and RED-staleness bus/rotation unmute (`#1978`).
- **Unified Living Organism & SmartScripts v2:** SmartScript v2 Hybrid DAG Executor & Recursive `SubPlaybookAnchor` (`#1984`), `<5s` Self-Dogfooding Ops Autopilot Pack (`#1979`), `outcome_labels` store (`#1932`), Multi-App Ghost Hands Choreographer + `GhostTraceV2` (`#1977`), `16–32` Tab Ghost Hands SOTA Research Swarm (`#1980`), Uncheatable 3-Axis Non-Ceiling Frontier Eval Arena + monotonic `AUTO_REVERT` gate (`#1983`), and Ghost Hands Privacy Redactor (`#1987`).
- **Downstream Crucible Fixes & `3.19×` Speedup:** Accelerated `doctor` by `3.19×` (`-68.6%`) and `organ.runtime_activation` by `5.28×` (`-81.1%`) alongside installed-wheel `organ_activation_audit` & `downstream_transfer_gate` fixes (`#1991`), auto-refreshed Windows `cul_cli.exe`/`culd.exe` on `fractalpus upgrade --from-github` (`#1988`), hardened `.gitignore` capture patterns (`#1989`), and `profile` live ledger reporting (`#1976`).

### `v3.4.1` — Zero-Drag Release & CI Patch

Patch release (`#1835`) shipping the `<3-Min` Zero-Drag Release & CI pipeline without force-retagging `v3.4.0` (`069122b`):

- **`<3-Min` Zero-Drag Release & CI Pipeline:** Diff-scoped `--tdd-slop-guard` on `push: main`, fast 1-shard main invariants, Python `3.12`/`3.13` matrix, and direct hygiene/parity/organ-activation/isolated-venv/downstream-transfer release verification with prebuilt Windows Ghost Hands binaries (`cul_cli.exe`/`culd.exe`).
- **Full `v3.4.0` Batteries-Included Living Organism Payload:** Project Ghost Hands (`MAX CUL v4`), hosted `jev-1.16.0` Auto-Transmission default-ON, Runtime Organ-Wiring Audit, Self-Exorcism (`/exorcise`), Anti-TDD-Slop overhaul, Emergent Cracked Squads, and Downstream Transferability Gate.
- **Pytest CI Env-Isolation & Clean-Checkout Parity:** `tests/conftest.py` CI env-isolation and clean-checkout organ audit parity.

### `v3.4.0` — Ghost Hands, Hosted Jev & Anti-TDD-Slop

`36` commits since `v3.3.0` (`440ee40..032616e`, `444` files changed, `+139,110 / -50,745` lines) — Project Ghost Hands (MAX CUL v4), hosted `jev-1.16.0` automatic transmission default-ON, runtime organ-activation audit (`--strict`), `fractalpus exorcise`, emergent cracked squads & portals, and the anti-TDD-slop CI overhaul.

| Area | PRs / Commits | What Shipped |
| :--- | :---: | :--- |
| **Project Ghost Hands (MAX CUL v4)** | `#1746`, `#1747`, `#1760`, `#1861`, `#1838`, `#1894` | 3-tier Win32 Desktop Matrix (`cul_cli.exe`/`culd.exe` prebuilt Windows release binaries, zero-Rust installer), Dual-Mode Real Chrome/Edge Swarm Bridge, Autonomic Tier A/B policy, and `fractalpus hands` universal CLI. |
| **Hosted `jev-1.16.0` Auto-Transmission & Budgets** | `#1877`/`#1900`, `#1858`/`#1890` | Default-ON downstream live gearing (`eco\|cruise\|high\|overdrive`), zero invented hard caps (`rev 28`), Helium routing (`rev 29`), fail-closed `BudgetLedger.reserve()`, PII scrubber, and TypeSafe Std 2027 pricing transparency. |
| **Organ-Wiring Audit & Rev-32 Shift Budgets** | `#1888`/`#1893`, `#1877`/`#1900` | `python -B -m fractalpus.organ_activation_audit --strict` fail-closed proof that every organ fires live default-ON, plus Rev-32 halved sub-L0 shift budgets. |
| **`/exorcise` & Anti-Sandbagging** | `#1823`/`#1866`, `#1903`/`#1913`, `#1808`/`#1899` | Brownfield repo healing (`fractalpus exorcise` / `/exorcise`), dogfood fixes, and anti-sandbagging / anti-meta-substitution semantic council & `fractalpus/anti_sandbag_auditor.py`. |
| **Emergent Cracked Squads & Portal Composer** | `#1873`, `#1896`, `#1902`, `#1907`/`#1914` | Evolving specialization & collective IQ engine, live organ recombination portals, dormancy detector, and `<15ms` `[PORTAL-REFLEX]` hook wiring. |
| **Anti-TDD-Slop Overhaul & Fast 1-Shard CI** | `#1901`/`#1915`/`#1916`, `#1875`/`#1898`, `#1910` | AST `TDD_SLOP_GUARD`, nuked 4-shard PR swamp in favor of fast 1-shard CI, purged 136 dead wave-snapshot slop test files (`-44,190` LOC), and de-brittled 79 test files. |

### `v3.3.0` — Wave 6 Sleep Consolidation & RepoGraph

Wave 6 (`7` merged PRs, `0080b11..4988358`, `65` files changed, `+29,611 / -962` lines) — verified **`14/14` Fast Delta Gate PASS in `74.38s`** (`113/113 WIRED_LIVE`, `0` anti-theater, `1,072` hygiene files `0` findings, `immutable_rails` `32/32`, `status` `237.86ms`) and **`SingularityArena` `13/13 = 100%` PASS** (`Domain 1` `0.800 → 1.000`, `d2_memory_rollup_rps` `1742.56 → 2160.27 rec/s` `+24%`, `0` Visual FP/FN).

| PR | Commit | What Changed |
| :---: | :---: | :--- |
| **`#1696`** | `41fe18e` | **Sleep Consolidation & Living Brain Engine (`#1668/#1670-#1673`):** Auto-graveyard antibody injection, cognitive-trace to `$0` SmartScript mining, GEPA evolving specialization overlays, watch/shift compaction, and post-release sleep consolidation. |
| **`#1716`** | `7a5ae82` | **Always-On CI Invariants & Bus/Hook Hardening (`#1682/#1663/#1679/#1685/#1686`):** Pinned invariants in `fast-gate-static`, `<9s` parallel `$0` `pre-pr-verify` SmartScript, `#1663` bus watch leak cure, `#1679` Mode A L3 sync, and CoS / RED rotation guard ergonomics. |
| **`#1713`** | `e629398` | **Auto-CUL Visual PR Gate & Light-Mode SVGs (`#1683/#1689-#1691`):** Auto-CUL Visual PR Gate, sub-200ms hosted Jev API (`jev-1.16.0`) pre-PR triage, and Light-Mode SVG polish across `assets/`. |
| **`#1717`** | `b2df265` | **Frontier RepoGraph Wave Planner & Patch Tournament (`#1692/#1694/#1695`):** Co-change Disjoint Wave Planner (`464ms`, `0` overlaps) and Box-A/Box-Z Speculative Patch Tournament (`6.43×` speedup). |
| **`#1719`** | `8571a1f` | **Wave 6-4 Crucible Bug Eradication & Telemetry (`#1684/#1675-#1678/#1680`):** Linked-worktree `.ops/` inheritance, CRLF SmartScripts integrity, `memory_rollup` tiny-cap & proxy, nested polyglot detection & wheel-safe `worktree_gc`, `gh_board` polish, and truthful hosted Jev API `cost_usd_est` + `$0` SmartScripts telemetry in `fractalpus/status_reader.py`. |
| **`#1744`** | `b5ca362` | **Bare-Import Static Gate & Jev Wording Hygiene (`#1739`):** Pinned `tests/test_no_bare_scripts_import.py` into `fast-gate-static` & `pre-pr-verify` SmartScript and scrubbed legacy wording across `scripts/org_vitals.py`, `docs/JEV-*.md`, and `assets/fractalpus-cul-animated.svg`. |
| **`#1752`** | `4988358` | **Thread-Safe Sibling Loader (`#1748`):** Process-wide per-key `threading.RLock` registry in `scripts/_sibling_loader.py` eliminating the parallel `sys.modules` race in `capabilities --verify-live` (`SingularityArena` Domain 1 `0.800 → 1.000`). |

### `v3.2.0` — Wave 5 & README Mega Overhaul

Wave 5 + README Mega Overhaul (`8` merged PRs, `917d9c4..572799f`, `90` files changed, `+29,652 / -3,233` lines) — verified **`14/14` Fast Delta Gate PASS in `65.71s`** (`104/104 WIRED_LIVE`, `0` anti-theater, `1,040` hygiene files `0` findings, `status` `184.26ms`) and **`SingularityArena` `13/13 = 100%` PASS** (`29.77s → 28.35s`, `d1_status_median_ms` `381.09 → 289.31ms`).

| PR | Commit | What Changed |
| :---: | :---: | :--- |
| **`#1646`** | `65f86d2` | **v3.x Visual Studio (`#1610`):** 11 modernized dark/light animated & hero SVGs (`assets/**`), `11/11` `VisualPrGate` PASS at `$0.00`. |
| **`#1664` + `#1674`** | `55fd972` / `536d095` | **Frontier Singularity Triad:** Uncheatable `v3.N` vs `v3.N+1` Multi-Domain Holdout Arena (`scripts/singularity_arena.py`) & Autonomous Friction-to-PR Immune System (`scripts/friction_to_pr.py`, `docs/SINGULARITY-ARENA.md`), zero `sys.path` mutations. |
| **`#1669`** | `540e44d` | **`<45s` AST-Incremental & `<30s` Docs/Release PR CI:** `RepoGraph.fast_impact_tests` (`0.13s` cold), parallel static gate, dynamic shard matrix, and fast-path docs/release routing. |
| **`#1660`** | `4489c77` | **Living RSI & SmartScripts Mastery:** `rsi cycle` wheel packaging, `rsi consult` disk fallbacks & index sync, `TelemetryMiner` Wave 1–4 alignment, positive `rsi propose` audit events, and live Jev motif labeling. |
| **`#1667`** | `edda717` | **Bulletproof Bus Supervisor:** `>180s` subtree stall detector, background-task awareness, `cmd_launch` default `resolved_cwd`, repeatable `--manifest` status, non-editable wheel aliasing, and unified `1–10`-file sniper pulse. |
| **`#1666`** | `570b2bf` | **Downstream UX, CUL Visual QA & Jev Facades:** `v3-doctor` 0-WARN day-1 onboarding, human Dad-Mode `v3-status`, real `cul visual-qa` Playwright pipeline + `95×+` `VisualPrGate` speedup, public `fractalpus.jev_adapter` / `fractalpus.jev_receipts` facades, and conformal `jev calibrate`. |
| **`#1681`** | `572799f` | **Flagship `README.md` & Lean `llms.txt` Overhaul:** Dark/Light hero, `0/28` table overflows, 10 collapsed reference vaults, and `-58.5%` byte `llms.txt`. |

### `v3.1.0` — Wave 4 Dogfooding & Hardening

Wave 4 dogfooding & hardening release (`5` merged PRs, `cf9d928..917d9c4`, `45` files changed, `+6,637 / -243` lines) — verified **`14/14` Fast Delta Gate PASS in `64.57s`**.

| PR | Commit | What Changed |
| :---: | :---: | :--- |
| **`#1596`** | `8cec55e` | **Adaptive Topology:** Direct `L1 chief_of_staff` merge/tag/release/upgrade/hook-sync ops + widened `<=10`-file 1-hop snipers (`adaptive_topology.sniper_max_files`) while keeping strict 4-tier for `>10`-file waves. |
| **`#1592`** | `936572e` | **Worktree Hygiene & CLI Ergonomics:** Pure-Python linked-worktree `.ops/` inheritance (`resolve_primary_repo_root`), `ci_router` test isolation, harmonized `fractalpus bus` flags (`--registry-out`, `--repo-root`), and `fractalpus board pr-closes`. |
| **`#1594`** | `627caa5` | **Fast CI & `<3m` Release Pipeline:** `120×` `memory_rollup` speedup, `.ops/fractalpus.json` test override isolation guard, and `release.yml` CI Fast-gate SHA reuse. |
| **`#1599`** | `a2bf0e8` | **Live RSI, SmartScripts & `AGENTS.md` Lockstep:** Live dogfood fixes across `reflective_mutator`, `retire`, `telemetry_miner`, and `smartscripts` miner/recorder/compiler, plus byte-exact `templates/AGENTS.project.md.tmpl` / `scripts/migrations.py` lockstep. |
| **`#1636`** | `917d9c4` | **`status` Fast-Path Perf Fix (closes `#1625`):** Rejected dunder lookups (`__path__`) in `fractalpus/cli.py:__getattr__` and raised `THREADPOOL_MIN_FILES` (`4 → 64`) in `fractalpus/status_reader.py` — cutting `python -B -m fractalpus status` from **`641.73ms` → `192.23ms` (`~3.3×` faster)**. |

### `v3.0.0` — The Living Organism Singularity

SemVer-major foundation (`17` merged PRs `#1513`–`#1563`, `540` files, `+112,837 / -58,941` lines; `14/14` Delta Gate PASS in `60.65s` on `fbcf34e`).

| Organ / Shift | What Shipped in `v3.0.0` |
| :--- | :--- |
| **Living RSI Organism** | Bi-temporal Causal Graveyard v2 (`scripts/graveyard_graph.py`, `NC-RSI-1` fail-closed SHA verification `exit 2`), $0-token SmartScripts JIT v3.0 (`fractalpus/smartscripts/`, commit-point OSR deopt & `NC-RSI-2`), GEPA / AutoPR reflection, and `32/32` AST-backed `fractalpus/rsi/immutable_rails.py` (`exit 3`). |
| **MAX CUL + Full Jeverage** | Native Rust DXGI `cul_cli.exe` (`crates/fractalpus-cul/`, `windows_live=true`), 5-stage `VisualPrGate` + Playwright/CDP browser QA with SSRF `exit 2`, hash-chained `.ops/jev_receipts.jsonl` (`matches_raw_bytes=true`), `512×512` vision auto-padding (`fractalpus/cul/jev_vision_pyramid.py`), conformal calibration, and streaming `TrainGraph`. |
| **Collective IQ Singularity** | `RoleBoundaryFirewall`, `SelectionReceiptV1`, CoDel + AIMD + USL adaptive gears (`scripts/gear_shifting.py`), digest-verified `ShiftCapsuleV1`, unified `S*` speculative races, δ-CRDT blackboard, and single-writer `org_bus` + `<2s` parallel `bus status`. |
| **SemVer-Major Borax Purge** | Deleted the unused localhost UI (`-5,458 LOC`), purged `20` legacy shims and `13` `test_only` scripts, cut prod Python modules **`205 → 178` (`-27`)** while growing tests **`386 → 413` (`+27`)**, restoring **`99/99 WIRED_LIVE`** and **`0` anti-theater findings**. |
| **Clean-Room UX & Unified CLI** | `59` AST-verified top-level commands, pure-stdlib zero-dep wheel (`dependencies = []`, Python `>= 3.10`), `12` SHA-256-synced hooks (`hooks.json`), ReDoS-hardened spooling (`53.4s → 15.2ms`), and strict `--live` clean-room acceptance. |

> Full release-by-release ledger (`v1.0.0` – `v3.6.0`): [`CHANGELOG.md`](CHANGELOG.md).

---

## The Living Organism Architecture

*Single-thread coding agents collapse under context rot, silent regression drift, and unverified self-edits. Fractalpus decomposes autonomous engineering into five bounded, fail-closed organs wired across **12 SHA-256-synced hook modules** (9 `hooks.json` event entrypoints + 3 shared helpers/filters), a **zero-dependency Python control plane** (`fractalpus/`, `scripts/`), and a **native Rust DXGI desktop/browser runtime** (`crates/fractalpus-cul/`).*

<p align="center">
  <img src="assets/fractalpus-v3-living-organism.svg" alt="Fractalpus v3 — 5-Organ Living Organism Architecture connecting the Central Mantle hub to RSI, MAX CUL, Full Jeverage, Collective IQ, and Honesty Shield" width="100%" />
</p>

| Organ | Biological Analogue | Mechanical Guarantee | Jump |
| :--- | :--- | :--- | :--- |
| **1. Nervous System** | Distributed arm ganglia | Depth-capped `L0 → L1 → L2 → Mode A L3 → /swarm` fan-out, hard `L4+` ceiling, `5×9` DRY `/pcp` matrix, lossless `CHECKPOINT #1 → #2+` relay | [Organ&nbsp;1](#1-adaptive-4-tier-fractal-topology--lossless-pcp-shift-relay) |
| **2. Immune & Evolutionary Core** | Adaptive memory + hard reflexes | Bi-temporal Causal Graveyard v2 (`NC-RSI-1`), $0-token SmartScripts JIT v3.0 (`NC-RSI-2`), GEPA reflection, `32/32` AST-backed `immutable_rails` (`exit 3`) | [Organ&nbsp;2](#2-living-rsi-organism--3232-immutable-safety-rails) |
| **3. Eyes & Hands (`MAX CUL`)** | Chromatic sight + dexterous suckers | Rust DXGI `cul_cli.exe` (`windows_live=true`), 4-tier `VisualPrGate` + Playwright/CDP QA, `fractalpus cul web-rag`, SSRF `exit 2`, atomic kill-switch | [Organ&nbsp;3](#3-max-cul-computer-use-layer) |
| **4. System-1 Reflex Arc (`Full Jeverage`)** | Sub-200ms visual/tactile interneurons | `jev-1.16.0` text + `512×512` vision pyramid, hash-chained raw-byte SHA-256 receipts (`matches_raw_bytes=true`), online ACI/CRC, `jev_watch`, streaming `TrainGraph` | [Organ&nbsp;4](#4-full-jeverage-system-1--system-2-cognitive-routing) |
| **5. Collective Cortex** | Swarm homeostasis | CoDel + AIMD + USL adaptive gearing, δ-CRDT blackboard & pheromones, `RoleBoundaryFirewall`, unified `S*` races, SQLite-WAL `BudgetLedger`, opt-in 1-pass peer review | [Organ&nbsp;5](#5-collective-iq-model-gearing--cross-family-peer-review) |

---

### 1. Adaptive 4-Tier Fractal Topology & Lossless `/pcp` Shift Relay

Two-thirds of a biological octopus's compute lives in its arms, not its head. `hooks/fractal_topology_guard.py` (using shared `hooks/_hook_envelope.py` and quote-aware `hooks/_shell_split.py`) keeps coordinators razor-thin, pushes edits into disjoint leaf arms, and hard-blocks recursive fan-out past `L3`.

<p align="center">
  <img src="assets/fractal-topology-animated.svg" alt="Fractalpus v3 Adaptive 4-Tier Fractal Topology (L0 to L1 to L2 to Mode A L3 to /swarm workers) with 1-Hop Sniper Fast Path" width="100%" />
</p>

| Tier | GitHub Label | Fan-Out Law (`topology.fanout_law`) | Direct Code Edits | Role & Execution Scope |
| :--- | :--- | :--- | :---: | :--- |
| **`L0`** | `level:L0` | `org_bus:L1` | Forbidden | Central mantle: portfolio strategy, ground-truth checks, wave sign-off, and cross-shift coordination. |
| **`L1`** | `level:L1` | `org_bus:L2` | Forbidden | Domain lead owning a coherent workstream; supports direct `chief_of_staff` merge/tag/release/upgrade/hook-sync ops (`direct_l1_cos_ops: true`). |
| **`L2`** | `level:L2` | `org_bus:L3` | **Blocked (`0`)** | Feature coordinator: under strict mode (`l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`), **L2 ONLY** delegates execution to Top-Level Mode A **L3** leads. |
| **`L3`** | `level:L3` | `swarm:subagent` | Delegated | Mode A execution lead owning a scoped branch/shift, dispatching atomic `/swarm` workers on disjoint `owned_globs`, and commissioning read-only verification. |
| **`L4+`** | *(blocked)* | **Hard-blocked** | **Blocked** | Rejected by `MAX_ORG_DEPTH = 3` (`fractalpus/bus_contract.py`) and `_detect_forbidden_depth_launch()` (`hooks/fractal_topology_guard.py`). |

- **Adaptive Fast Paths (`v3.1.0`):** Focused fixes up to `adaptive_topology.sniper_max_files: 10` files route via 1-hop `fractalpus bus launch-sniper`, while multi-subsystem waves (`>10` files) keep strict 4-tier isolation. High-risk governance files (`hooks/**`, `scripts/org_bus.py`, `scripts/pcp_engine.py`, `scripts/config_loader.py`, `fractalpus.config.json`) stay gated behind full review.
- **Direct `L1` Ops (`direct_l1_cos_ops: true`):** Allows `L1` `chief_of_staff` lanes to execute PR merges, tags, releases, upgrades, and hook syncs directly without hollow middle-management hops.
- **Single-Writer Bus & Lossless `/pcp` Recovery:** `fractalpus/bus_io.py` (`file_lock`, `atomic_write_json`) prevents registry corruption and `fractalpus/bus_parallel.py` runs parallel status probes in `<2s`. On `CHECKPOINT #1`, `hooks/pcp_recovery_hook.py` restores the compiled Post-Compaction Prompt (`max_pcp_chars: 8192`) from `scripts/pcp_engine.py` (`scan_transcript_checkpoints()`). At `CHECKPOINT #2+` or `shift_budgets` YELLOW/RED thresholds (`15/20` turns default; `50/60` at `L0`), `hooks/shift_staleness_guard.py` drains non-handoff calls so Shift `N` seals `SHIFT_HANDOFF.{md,json}` cleanly for Shift `N+1`.

<details>
<summary><strong>Diagram Drawer:</strong> Lossless Shift Relay &amp; <code>/pcp</code> Compaction Recovery</summary>

<p align="center">
  <img src="assets/shift-relay-animated.svg" alt="Fractalpus v3 Lossless Shift Relay &amp; 5x9 DRY /pcp handoff pipeline with ShiftCapsuleV1 gates and archive hygiene" width="100%" />
</p>

</details>

---

### 2. Living RSI Organism & 32/32 Immutable Safety Rails

Self-improvement is theater unless memory is falsifiable, compiled shortcuts bail out safely past side effects, and safety rails sit outside the mutation surface. Every improvement climbs the 6-stage causal flywheel (`docs/META_RSI_VITALS.md`) with preregistered rollback:

```text
DETECTED -> DECIDED -> ENFORCED -> TRANSFERRED -> REPLICATED -> ACCELERATED
```

<p align="center">
  <img src="assets/rsi-flywheel-animated.svg" alt="Fractalpus v3 Living RSI Organism 7-stage closed-loop flywheel governed by the 6-stage causal ladder" width="100%" />
</p>

| Subsystem | Verified Entry Points | Mechanical Guarantee |
| :--- | :--- | :--- |
| **Bi-Temporal Causal Graveyard v2** | [`scripts/graveyard_graph.py`](scripts/graveyard_graph.py), [`fractalpus/blackboard_g1.py`](fractalpus/blackboard_g1.py) | Tracks `valid_from`, `invalid_at`, and `superseded_by` on every scar. Fail-closed **`NC-RSI-1`** rejects `receipt_verified` scars lacking a verifiable SHA-256 `falsifying_receipt` (`exit 2`). |
| **Self-Healing $0-Token SmartScripts JIT v3.0** | `fractalpus/smartscripts/` (`_primitives.py`, `compiler.py`, `runtime.py`, `healer.py`, `graduation.py`) | Compiles recurring verified trajectories into $0-token deterministic scripts. **Commit-point OSR deopt** refuses unsafe replay past side effects; **`NC-RSI-2`** rejects `synthetic_test` provenance at compilation and graduation. |
| **GEPA Reflective Evolution & AutoPR** | [`fractalpus/rsi/reflective_mutator.py`](fractalpus/rsi/reflective_mutator.py), [`fractalpus/rsi/autopr.py`](fractalpus/rsi/autopr.py), [`fractalpus/rsi/experiment.py`](fractalpus/rsi/experiment.py) | Evolves PCP/policy diffs on a budget-feasible Pareto frontier (`gepa_reflect`, `gepa_merge`) under anytime-valid e-process gating (`BettingEProcess`, `StoppedEBHController`). |
| **AST-Backed Immutable Safety Rails (`exit 3`)** | [`fractalpus/rsi/immutable_rails.py`](fractalpus/rsi/immutable_rails.py) | Hard-blocks (`exit 3`) guard/rail edits (`NC-RAIL-01`), AST monkeypatch/`setattr`/`sys.modules` bypasses (`NC-RAIL-02`), kill-flag env vars (`NC-RAIL-03`), overlay weakening (`NC-RAIL-04`), and test skips/`xfail`/stubs (`NC-RAIL-05`). |

Three deterministic anti-slop gates run `--strict` on every release:
- `python -B -m fractalpus.rsi.immutable_rails --self-check` → **`32/32` PASS** (`exit 3` hard block on violation)
- `python -B scripts/borax_stub_audit.py --strict` → **`99/99 WIRED_LIVE`**, `0` stubs, `0` dead shelfware, `0` alarms
- `python -B scripts/anti_theater_guard.py --strict` → **`0` findings** across `219` scanned files

<details>
<summary><strong>Diagram Drawer:</strong> Agent-Native Control Plane &amp; Verification Architecture</summary>

<p align="center">
  <img src="assets/control-plane-architecture-animated.svg" alt="Fractalpus v3.x 5-layer Agent-Native Control Plane &amp; Living Organism closed by a Live Self-Hosting Dogfood Loop" width="100%" />
</p>

SQLite-WAL `BudgetLedger`, 3-class `CircuitRegistry`, AST `symbol_guard.py`, `32/32` `immutable_rails` (`exit 3`), `/pcp` context restoration, and `borax_stub_audit.py --strict` — zero unverified dashboard clutter.

</details>

---

### 3. MAX CUL (Computer Use Layer)

MAX CUL pairs a native **Rust DXGI Windows runtime** (`crates/fractalpus-cul/`) with a pure-stdlib Python control plane (`fractalpus/cul/`, `scripts/cul_*.py`; guide in [`docs/cul/README.md`](docs/cul/README.md)). It never steals cursor focus and never burns vision tokens on unchanged pixels.

<p align="center">
  <img src="assets/fractalpus-cul-animated.svg" alt="Fractalpus v3 MAX CUL (fractalpus-cul) architecture: Rust DXGI capture, SQLite-WAL ElementStore, framed stdio NativeBridge, and hardware kill-switch" width="100%" />
</p>

- **Native Rust DXGI `cul_cli.exe`:** Reports `windows_live=true` across `8` backends (`16.68 ms` live status on `v3.1.0` `917d9c4`; `10.74 ms` on `v3.0.0`), paired with the persistent `culd` loopback daemon and non-intrusive `PostMessageW` delivery (`cursor_stolen: false`, `foreground_stolen: false`). Missing binaries fail closed.
- **`$0` Local-First `Tier 0 → 1 → 2` Cascade Before Tier 3 Vision:** `CulModalityRouter` (`fractalpus/cul/modality_router.py`) and 4-tier `VisualPrGate` (`fractalpus/cul/visual_pr_gate.py`) exhaust three zero-cost tiers before any paid VLM call:
  - **Tier 0 (`$0.00`):** Kill-switch check, XML/`viewBox`/link invariants, blank-frame check, and `ElementStore` cached locators.
  - **Tier 1 (`$0.00`):** Accessibility tree queries or coarse-to-fine tile pruning via NCC, SSIM-proxy, and 64-bit dHash.
  - **Tier 2 (`$0.00`):** Structured DOM/CDP inspection and shifted-ROI tolerance checks.
  - **Tier 3 (budget-gated):** Escalates changed ROIs to `JevVisualPyramid` only when confidence falls below threshold and `paid_budget_usd > 0.0`.
- **Playwright/CDP Multi-Tab Browser QA & `fractalpus cul web-rag`:** `scripts/cul_multitab_cli.py` and `fractalpus/cul/cdp_channel.py` run parallel isolated browser lanes with XSS-escaped static reports and `.proof.json` receipts. `fractalpus cul web-rag` (`scripts/cul_web_rag.py`) chains `cul_url_guard.py` → `cul_http_fetcher.py` → `cul_web_rag_router.py` → `cul_jev_parser.py` inside `[UNTRUSTED_WEB_CONTENT]` data fences.
- **SSRF `exit 2` & Atomic Kill-Switch:** `scripts/cul_url_guard.py` hard-blocks private, loopback, and cloud-metadata IPs (`BLOCKED_SSRF`, `exit 2`), honors `robots.txt`, and halts immediately on `BLOCKED_BY_CAPTCHA` (never bypassing anti-bot gates). `fractalpus cul kill-switch engage` writes `.ops/cul_kill_switch` (`exit 2`, `"abstained": true`).

#### Project Ghost Hands (`MAX CUL v4`) — 40,000x Universal Computer Use (ANY App via Keyboard & Mouse)

Project Ghost Hands is **not just for browsers** — it operates **ANY program that can run on a computer and be driven with a keyboard or mouse**: IDEs, CAD/3D suites (Blender, Unity), audio/video/creative apps, Excel/Office, games/canvas/DirectX apps (even with zero accessibility tree, via `$0` local `<15ms` DXGI/PrintWindow → `<200ms` hosted `jev-1.16.0` System-1 Vision API), native Win32/Electron/Qt tools, and OS dialogs. Core universal primitives (`computer_do`, `desktop_do`, `act_universal`, and `browse_swarm`) drive real OS desktops and apps with zero focus steal, with hyper-parallel `8–32` tab real Chrome/Edge swarms as one powerful surface among all computer software.

<p align="center">
  <img src="assets/ghost-in-the-shell-swarm-hands.jpg" alt="Project Ghost Hands — Cybernetic multi-fingered swarm hands inspired by Ghost in the Shell operating ANY app a human can run via real keyboard and mouse at 40,000x parallel speed with zero focus steal" width="560" /><br />
  <sub><em>Inspired by Ghost in the Shell — true full-computer actuation across ANY app a human can run via real keyboard &amp; mouse, with zero focus steal.</em></sub>
</p>

<p align="center">
  <img src="assets/ghost-hands-40000x-animated.svg" alt="Project Ghost Hands (MAX CUL v4) 40,000x architecture: universal full-computer actuation across ANY app (IDEs, CAD/3D, Creative, Office, DirectX/Games, Win32/Electron/Qt), 3-Tier Desktop Matrix, Autonomic Tier A/B Safety Gate, and Dual-Mode 8-32 Tab Real Chrome/Edge Swarm" width="100%" />
</p>

| Pillar | Runtime Surface & Primitives | Safety & Autonomy |
| :--- | :--- | :--- |
| **Universal Full-Computer Actuation (ANY App)** | `computer_do` / `act_universal` across IDEs, CAD/3D (Blender, Unity), A/V creative, Excel/Office, DirectX/games, Win32/Electron/Qt, and OS dialogs via real mouse, drag, scroll, chords, key-holds & Unicode. | Works even with zero accessibility tree (`$0` local `UIA` / `<15ms` DXGI → `<200ms` hosted `jev-1.16.0` System-1 Vision API). |
| **3-Tier Desktop Matrix** | `desktop_do` across `isolated_hdesk` silent Win32 desktops, `watchable_vd` (`Desktop 2..N`, `Win+Ctrl+Right`), and preemptible `foreground_copilot`. | `focus_stolen = 0` on silent/virtual lanes; foreground yields immediately on human input. |
| **Autonomic Tier A/B Safety Gate** | `TIER_A_AUTONOMOUS` ON by default across any desktop app, local/staging E2E, and research. | Fail-closed per-lane `TIER_B_HUMAN_CONFIRM` pause (payments, posts, prod deletes, login/CAPTCHA; sibling lanes keep flying) + `.ops/cul_kill_switch`. |
| **Dual-Mode Real Chrome/Edge Swarm** | `browse_swarm` (one surface among all apps): live signed-in `Fractalpus Swarm` tab groups over local CDP + persistent headed profile (`8–32` tabs). | `focus_stolen = 0`, `[UNTRUSTED_WEB_CONTENT]` data fence, strict anti-bypass. |

> Full architecture, CLI, and Tier A/B policy guide: [docs/GHOST-HANDS-CUL.md](docs/GHOST-HANDS-CUL.md).

---

### 4. Full Jeverage (System-1 / System-2 Cognitive Routing)

Frontier coding models are **System-2** reasoners — vital for multi-file design, wasteful for binary gates, log triage, and pixel screening. Full Jeverage routes fast checks to **`jev-1.16.0`**, a sub-200ms **System-1** engine with pure-stdlib fallbacks and cryptographic HTTP receipts ([`docs/JEV_LIVE_INTEGRATION.md`](docs/JEV_LIVE_INTEGRATION.md), [`docs/JEV-SETUP.md`](docs/JEV-SETUP.md)).

| Subsystem | Verified Entry Points | Contract & Guarantee | Live Baseline |
| :--- | :--- | :--- | :--- |
| **System-1 Text Router** | [`jev_adapter.py`](scripts/jev_adapter.py), [`jev_gates.py`](scripts/jev_gates.py), [`spooled_filter.py`](hooks/tool_output_spooled_filter.py) | `noul`/`choice`/`score` packs with rotation checks and explicit truncation cues (zero silent needle drops). | **`152.44 ms`** (`v3.1.0`) / `157.21 ms` (`v3.0.0`) |
| **`512×512` Vision Pyramid** | [`jev_vision_pyramid.py`](fractalpus/cul/jev_vision_pyramid.py) | Pure-stdlib PNG engine; auto-pads crops to `512×512` with inverse coordinate projection, IoU NMS (`0.50`), absent-target abstention, and Tier-0 `ElementStore` write-back. | **`156.28 ms`** (`v3.1.0`) / `144.42 ms` (`v3.0.0`); `0.9241` IoU, `542×` cache speedup |
| **Hash-Chained Raw-Byte Receipts** | [`jev_receipts.py`](scripts/jev_receipts.py) | Append-only `.ops/jev_receipts.jsonl` (`SCHEMA_VERSION = "3.0.0"`, UUIDv7); blocks raw prompts/images/secrets and hashes exact raw HTTP bytes into `response_sha256`. | **`matches_raw_bytes=true`** |
| **Online ACI/CRC Calibration** | [`conformal_gate.py`](fractalpus/conformal_gate.py), [`evolve_calibration.py`](fractalpus/evolve_calibration.py) | Per-risk-tier Adaptive Conformal Inference & Conformal Risk Control (`alpha_target=0.10`, `window_size=200`); fails closed on `cold_start` or degraded `jev_status`. | Fail-closed cold start + 10-bin ECE/Brier |
| **Zero-Token `jev_watch`** | [`jev_watch.py`](scripts/jev_watch.py) | *"`epoll` for meaning"* — polls evidence sources under strict budgets and wakes sleeping coordinators over `org_bus` with ACK telemetry. | `0` LLM tokens while idle |
| **Streaming `TrainGraph`** | [`train_autopilot.py`](fractalpus/train_autopilot.py), [`merge_train.py`](scripts/merge_train.py) | Union-Find PR overlap graph with CAS auto-rebase, automatic pairwise `gate_p0` behavioral crosschecks, and allowlisted fallback codes. | Streaming state machine |

<details>
<summary><strong>Diagram Drawer:</strong> Cross-Harness Triad &amp; 1-Pass Peer Sniper Cap</summary>

<p align="center">
  <img src="assets/cross-harness-triad-animated.svg" alt="Fractalpus v3 Verification &amp; Cross-Harness Triad connecting Gemini 4 Swarm, Jev-1.16.0 System-1 Reflex Engine, and Opt-In Peer Sniper &amp; Codex Parity" width="100%" />
</p>

</details>

---

### 5. Collective IQ, Model Gearing & Cross-Family Peer Review

Unconstrained parallelism degrades into queue blowup, sycophantic debate, and runaway spend. Organ 5 replaces heuristic fan-out with control theory, stigmergic memory, atomic budgets, and opt-in cross-family peer review:

- **CoDel RFC 8289 + AIMD + Gunther USL (`scripts/gear_shifting.py` → `scripts/org_bus.py`):** `CoDelQueueDetector` (`180 s` target / `600 s` interval), `aimd_concurrency_step`, and `usl_n_peak = floor(sqrt((1 - alpha) / beta))` regulate live dispatch concurrency across four mutable gears (`eco`, `cruise`, `high`, `overdrive`) with hysteresis cooldowns.
- **Stigmergic δ-CRDT Blackboard & Pheromones:** `fractalpus/blackboard_g1.py` (`LWWRegister`, `ORSet`, `PNCounter`, `<800`-char `StigmergicBlackboard` budget, e-process quarantine at `20.0`, 1-round `PlanCrossoverEngine`) and `fractalpus/pheromones.py` coordinate workers through decaying shared traces instead of `O(N²)` message chatter.
- **Firewalled Specialization, `S*` Races & SQLite-WAL `BudgetLedger`:** `scripts/role_overlay.py` (`RoleBoundaryFirewall`), `fractalpus/specialization_selector.py` (`SelectionReceiptV1`, DyLAN importance scoring), `fractalpus/shift_capsule.py` (`ShiftCapsuleV1` digest verification), unified `S*` speculative races (`scripts/speculative_race.py`, `--cancel-on-first-pass`), and atomic SQLite-WAL spend accounting (`fractalpus/budget/ledger.py`).
- **Optional 1-Pass Cross-Family Peer Review:** Disabled by default (`enabled: false`), kept separate from local orchestration `banned_models`. When opted in (`fractalpus peer-review enable claude-code|codex`), `scripts/peer_reviewer.py` caps reviews at `max_passes_per_pr = 1` and skips diffs under `4` files.

<details>
<summary><strong>Diagram Drawer:</strong> Adaptive Model Gearing Engine (<code>eco</code> &rarr; <code>cruise</code> &rarr; <code>high</code> &rarr; <code>overdrive</code>)</summary>

<p align="center">
  <img src="assets/model-gearing-engine-animated.svg" alt="Fractalpus v3 Model Gearing Engine showing tier routing defaults, hard L4 ceiling, eco-default mutable gearing rack, and fail-closed banned-model blocking" width="100%" />
</p>

</details>

<details>
<summary><strong>Diagram Drawer:</strong> FractalWire 4-Generation Protocol &amp; Honest 5-Arm Accounting</summary>

<p align="center">
  <img src="assets/fractalwire-4gen-animated.svg" alt="4-Generation FractalWire Protocol evolution (B0, B1, C1, C2, C3) with honest 5-arm end-to-end token accounting" width="100%" />
</p>

</details>

---

## Brutal Scientific Honesty & Prior-Art Pyramid

### Live-Verified `v3.6.0` Engineering Scoreboard

Every figure below maps to a concrete `v3.6.0` receipt on `main` (with historical `v3.1.0` / `v3.0.0` baselines preserved for comparison). Script commands run with `python -B` from repo root. Full ledger: [`CHANGELOG.md`](CHANGELOG.md).

| Gate / Telemetry Metric | `v3.6.0` Live Receipt | Tier | Verification Command |
| :--- | :--- | :---: | :--- |
| **Release & Merged PR Velocity** | **`v3.6.0` LIVE on `main`**, **`82+` PRs merged**, **`2m13s` GitHub Release** with **7 SHA-256 + SLSA v1 provenance assets** | `LIVE_VERIFIED` | `fractalpus upgrade --from-github --latest` |
| **Live Capability Probes** | **`24/24` PASS** (`capabilities --verify-live`) | `LIVE_VERIFIED` | `fractalpus capabilities --verify-live` |
| **Active-Default Organ Wiring** | **`9/9` active-default organs PASS** (`organ_activation_audit --strict`) | `LIVE_VERIFIED` | `python -B -m fractalpus.organ_activation_audit --strict` |
| **Cellular Monolith Surgery** | **`-24,000+` net monolith LOC eliminated** (`-12,089+` LOC in `v3.6.0` + `-12,197` LOC in Wave 11 across `org_bus_supervisor.py` & `org_vitals.py`) | `LIVE_VERIFIED` | `git diff --stat` |
| **Nuclear Test Diet & 1-Shard CI** | **~29 lean behavioral/security/packaging invariant suites** (`<60s` 1-shard CI) | `LIVE_VERIFIED` | `python -B -m pytest -q` |
| **Hosted Jev (`jev-1.16.0`)** | **Hosted HTTPS API** (`https://api.typesafe.ai`, strictly optional via `JEV_API_KEY` with deterministic offline parity); hash-chained SHA-256 receipts (`matches_raw_bytes=true`) | `LIVE_VERIFIED` | `fractalpus jev receipts verify` |
| **Zero-Rust Ghost Hands Binaries** | Prebuilt SHA-256 Windows **`cul_cli.exe` / `culd.exe`** (`windows_live=true`, `8` backends) | `LIVE_VERIFIED` | `cul_cli.exe status --json` |
| **Immutable Safety Rails (`exit 3`)** | **`32/32` PASS** | `UNIT_VERIFIED` | [`immutable_rails.py`](fractalpus/rsi/immutable_rails.py) `--self-check` |
| **Public Hygiene & Doc Sync** | `0` findings, `doc_sync_ok=true`, dynamic `llms.txt` counts | `LIVE_VERIFIED` | [`check_public_hygiene.py`](scripts/check_public_hygiene.py) `--json` |
| **Parallel `doctor` Speedup** | **`3.26×` faster** deduplicated parallel checks (`45 -> 22` checks) | `LIVE_VERIFIED` | `fractalpus doctor --json` |

---

### Grand Experiment Honesty Ladder

Most agent repos cherry-pick one lucky prompt demo and declare SOTA. **Fractalpus publishes negative controls, ceiling effects, p-values, and reversals right beside its live wins** on a 7-stage Honesty Ladder:

```text
PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> INTEGRATION_VERIFIED -> LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT
```

<p align="center">
  <img src="assets/grand-experiment-honesty-ladder-animated.svg" alt="The 14 Persistent Mega-Epics (A-N) and Brutal Honesty Ladder branching into Causal Graveyard v2 and negative_ledger.jsonl" width="100%" />
  <br/><sub><em>Visual overview of the 14 Mega-Epics (A–N) and falsification ledger; exact per-trial statistical tiers at <code>HEAD</code> (including <code>K-3</code> 1st-order lift, <code>J-4</code> ceiling effect, and <code>UNIT_VERIFIED</code> vs. <code>LIVE_VERIFIED</code> bounds) govern in the table below and the <a href="#reference-vault">32-Trial Ledger</a>.</em></sub>
</p>

| Track | Experiment | Receipt & Exact Statistical Outcome | Honest Verdict |
| :--- | :--- | :--- | :---: |
| **`J-3`<br/>&rarr; `J-4`<br/>&rarr; `J-5`** | Active Executable Tablets | **`J-3`** failed live at **`1/24 (4.17%)`**, exposing `6/12` auto-probe budget cannibalization. **`J-4`** (`72/72` blind trials) **verified the mechanism cure** (`6/12 → 2/12` C6, `0/12` C7; mean agent probes `2.0 → 4.13..5.46`), **but accuracy was `INCONCLUSIVE`** due to a ceiling effect (`B0` control also hit `24/24`, McNemar `p=1.0`). Follow-up **`J-5`** stayed flat (`18/24` vs `17/24`, `p=1.0`). | `J-3`: **`NEGATIVE`** · `J-4`: cure verified, lift **`INCONCLUSIVE`** · `J-5`: **`INCONCLUSIVE`** |
| **`C-3`<br/>vs `C-5R`** | FractalWire 4-Gen Protocol | Offline deterministic **`C-3`** (`live_llm_mode=false`) measured **`+90.4%`** primed (`+76.42%` post-hoc), while Gen-2 `C1`/`C2` went negative under retry tax (`-4.49%` / `-12.9%`). After fixing 7 Astra Pass-1 findings, live 3-arm **`C-5R`** (`60` blinded trials) dropped to **`+13.28%`** (`0/300` zero-token eliminated, `p=1.0`). | `C-3`: **`UNIT_VERIFIED`** (`C1`/`C2` **`NEGATIVE`**) · `C-5R`: **`INCONCLUSIVE`** |
| **`L-3`<br/>vs `L-4`** | Calibrated Topology Arena | Small-`n` directional **`L-3`** (`n=8`, `8/8`, `0.84×` tokens, `p=0.1250`) was **contradicted by powered `L-4`** (`n=24/arm`), where `fractalpus_4tier` fell to **`9/24 (37.5%)`** at **`1.506×` tokens** (`coordination_tax_dominated`) — directly motivating `v3.1.0` Adaptive Topology (`<=10`-file 1-hop snipers). | `L-3`: **Directional** · `L-4`: **`NEGATIVE`** *(drove `v3.1.0` redesign)* |
| **`K-3` (1st vs 2nd)** | Recursive Solver Synthesis | Held-out (`n=20`): **1st-order** lift **`+22.20%`** (`gen_1`) / **`+22.35%`** (`gen_2`, BH **`q=3.18e-6`**, `20/20` beating oracle). **2nd-order** (`gen_2 − gen_1`) was **`+0.15%`** (**`q=0.946`**) at **`1.92×`** char-estimated tokens (`341k` vs `178k`). | 1st-order: **`MEASURED_BENEFIT`** · 2nd-order: **`INCONCLUSIVE`** |
| **`W22-D`** | `CoevolutionForge` Dual-Pop | **`17/30` (`56.7%`) vs `26/30` (`86.7%`)** static baseline (wins `0`, losses `9`, exact McNemar **`p=0.0039`**, halted for `killed_verifier_collapse` — verifier collapse detected across 4 generations). | **`REJECTED`** |
| **`W22-A`** | Hierarchical CEGIS | **`36.11%` vs `16.67%`** Flat CEGIS (`n=36`, wins/losses/ties `8/1/27`, exact McNemar **`p=0.0391`**, deterministic bench, zero overlap/tamper). | **`UNIT_VERIFIED`** *(confirmed bench)* |
| **`W18-J/L/O`** | Jev `512×512` Visual Pyramid | Live `jev-1.16.0` on synthetic `1280×720` UI PNG: Deploy **`IoU 0.924`** (`83.33%` tiles pruned), Diagnostics `0.920`, absent target **`100%` abstained**, Tier-3 → Tier-0 cache repeat **`542×` faster** (`414.88 ms → 0.76 ms`). | **`LIVE_VERIFIED`** |

---

### Prior-Art Research Pyramid

Every mechanism traces to published systems, statistics, or multi-agent research — and maps to verified code at `HEAD`. Full 27-mechanism bibliography: [`docs/FRONTIER-RESEARCH.md`](docs/FRONTIER-RESEARCH.md).

| # | Research Foundation | Primary Citation & Year | Verified Code Module(s) |
| :-: | :--- | :--- | :--- |
| **1** | **CoDel Active Queue Management** | Nichols & Jacobson (ACM Queue 2012 / IETF RFC 8289, 2018) | [`scripts/gear_shifting.py`](scripts/gear_shifting.py) → [`scripts/org_bus.py`](scripts/org_bus.py) |
| **2** | **AIMD Congestion Control** | Chiu & Jain (1989) | [`scripts/gear_shifting.py`](scripts/gear_shifting.py) → [`scripts/org_bus.py`](scripts/org_bus.py) |
| **3** | **Universal Scalability Law (USL)** | Neil J. Gunther (1993 / 2007) | [`scripts/gear_shifting.py`](scripts/gear_shifting.py) → [`scripts/org_bus.py`](scripts/org_bus.py) |
| **4** | **Stigmergy & Pheromone Decay** | Pierre-Paul Grassé (1959) | [`fractalpus/pheromones.py`](fractalpus/pheromones.py), [`fractalpus/blackboard_g1.py`](fractalpus/blackboard_g1.py), [`fractalpus/wire_protocol.py`](fractalpus/wire_protocol.py) |
| **5** | **Brooks's Law & Disjoint Scaling** | Brooks (1975); `arXiv:2512.08296` (2025) | [`scripts/org_bus.py`](scripts/org_bus.py) (`find_owned_glob_overlaps`, `evaluate_manifest_topology`) |
| **6** | **MAST Failure Taxonomy** | Cemri et al. (`arXiv:2503.13657`, 2025) | [`scripts/rsi_propose.py`](scripts/rsi_propose.py), [`fractalpus/rsi/telemetry_miner.py`](fractalpus/rsi/telemetry_miner.py) |
| **7** | **GEPA Reflective Prompt Evolution** | Agrawal et al. (2025) | [`fractalpus/rsi/reflective_mutator.py`](fractalpus/rsi/reflective_mutator.py), [`fractalpus/rsi/loop.py`](fractalpus/rsi/loop.py) |
| **8** | **CEGIS / SyGuS Synthesis** | Solar-Lezama (2008); Alur et al. (2013) | [`fractalpus/invention_synthesizer.py`](fractalpus/invention_synthesizer.py), [`fractalpus/hierarchical_cegis.py`](fractalpus/hierarchical_cegis.py) |
| **9** | **Anytime-Valid E-Processes & e-BH** | Shafer (2021); Ramdas et al. (2023) | [`fractalpus/rsi/experiment.py`](fractalpus/rsi/experiment.py), [`fractalpus/eval_firewall.py`](fractalpus/eval_firewall.py) |
| **10** | **ColMAD 1-Pass Debate** | `arXiv:2510.20963` & `arXiv:2508.17536` (2025) | [`fractalpus/blackboard_g1.py`](fractalpus/blackboard_g1.py), [`fractalpus/rsi/autopr.py`](fractalpus/rsi/autopr.py) |
| **11** | **Bi-Temporal Episodic Memory** | Zep (`arXiv:2501.13956`, 2025); ReasoningBank (2025) | [`scripts/graveyard_graph.py`](scripts/graveyard_graph.py), [`fractalpus/blackboard_g1.py`](fractalpus/blackboard_g1.py) |
| **12** | **Adaptive Conformal Inference & DR-OPE** | Gibbs & Candès (2021); Angelopoulos et al. (2024); Dudík et al. (2011) | [`fractalpus/conformal_gate.py`](fractalpus/conformal_gate.py), [`fractalpus/causal_replay.py`](fractalpus/causal_replay.py) |

---

## Defaults, Peer Reviewers & Upgrading

### Shipped `fractalpus.config.json` Defaults

Override any field per repo in `.ops/fractalpus.json`, machine-locally in `.ops/fractalpus.local.json` (gitignored), or globally in `~/.config/fractalpus/config.json`:

| Tier / Key | Shipped Default | Default Fan-Out | Default Yellow / Red Turns |
| :--- | :--- | :---: | :---: |
| **`L0` (Central Mantle)** | `gemini-4-neon-high` | `null` (**`#unlimited`**) | **`50` / `60`** (`shift_budgets.by_level.L0`) |
| **`L1` (Primary Arms)** | `gemini-helium-high` | `null` (**`#unlimited`**) | **`15` / `20`** |
| **`L2` / `L3` (Branches & Mode A Leads)** | `gemini-helium-medium` | `null` (**`#unlimited`**) | **`15` / `20`** |
| **`l3_subagent` / `worker` / `subagent`** | `gemini-helium-low` | `null` (**`#unlimited`**) | **`15` / `20`** |
| **`shift_budgets`** | `yellow_steps: 75`, `red_steps: 100`, `yellow_context_pct: 0.25`, `red_context_pct: 0.40`, `yellow_age_hours: 1.0`, `red_age_hours: 2.0`, `yellow_transcript_mb: 1.0`, `red_transcript_mb: 2.5`, `pcp_rotation_compactions: 1`, `red_compactions: 2` | — | — |
| **`models.role_overrides`** | `{}` *(empty default in shipped config; roles such as `chief_of_staff`, `researcher`, `skeptic`, `verifier` can be overridden)* | — | — |
| **`gear_state`** | `auto_transmission: true`, `default: "cruise"`, `min_gear: "eco"`, `max_gear: "overdrive"` | — | — |
| **`adaptive_topology`** | `sniper_max_files: 10`, `direct_l1_cos_ops: true` | — | — |
| **`banned_models`** | Universal: `flash_lite`, `flash-lite`, `claude`, `anthropic`, `opus`, `sonnet`, `haiku`, `hydrogen` · Child-only: `carbon`, `neon-xhigh` | — | — |

### Gears & Shipped Presets

| Gear | `fanout_cap` | `max_escalation_pct` | `intelligence_range` | Model Buckets (`l0` / `l1` / `l2` / `l3` / `worker` / `native_verifier`) |
| :--- | :---: | ---: | :--- | :--- |
| **`eco`** | `null` (`#unlimited`) | `5%` | `["low", "medium"]` | <code>neon&#8209;high</code> / <code>helium&#8209;medium</code> / <code>helium&#8209;low</code> / <code>helium&#8209;low</code> / <code>helium&#8209;low</code> / <code>helium&#8209;medium</code> |
| **`cruise`** *(default)* | `null` (`#unlimited`) | `15%` | `["low", "medium"]` | <code>neon&#8209;high</code> / <code>helium&#8209;high / helium&#8209;medium</code> / <code>helium&#8209;medium / helium&#8209;low</code> / <code>helium&#8209;low / helium&#8209;medium</code> / <code>helium&#8209;low</code> / <code>helium&#8209;high</code> |
| **`high`** | `null` (`#unlimited`) | `35%` | `["medium", "high"]` | <code>neon&#8209;high</code> / <code>neon&#8209;high / helium&#8209;high</code> / <code>neon&#8209;low / helium&#8209;medium</code> / <code>helium&#8209;medium</code> / <code>helium&#8209;low</code> / <code>neon&#8209;high</code> |
| **`overdrive`** *(opt-in)* | `null` (`#unlimited`) | `100%` | `["high", "high"]` | <code>neon&#8209;high</code> / <code>neon&#8209;high</code> / <code>neon&#8209;low</code> / <code>helium&#8209;medium</code> / <code>helium&#8209;low</code> / <code>neon&#8209;high</code> |

*(Short IDs expand to `gemini-4-neon-*` and `gemini-helium-*`; `auto_transmission: true` is enabled by default via the hosted `jev-1.16.0` API with deterministic offline parity; escalation targets `peer_sniper: ["gpt-6.3-astra"]`, `peer_sniper_enabled: false` by default.)*

Shipped config presets: [`examples/preset-balanced.json`](examples/preset-balanced.json) (`balanced`), [`examples/preset-budget-fast.json`](examples/preset-budget-fast.json) (`budget-fast`), and [`examples/preset-frontier-heavy.json`](examples/preset-frontier-heavy.json) (`frontier-heavy`).

```bash
# Update model tiers atomically (preserving --l3 and --l3-subagent flags)
fractalpus models set --l0 gemini-4-neon-high --l1 gemini-helium-high \
  --l2 gemini-helium-medium --l3 gemini-helium-medium --l3-subagent gemini-helium-low

# Inspect or shift gears org-wide or by scope
fractalpus gear show
fractalpus gear set cruise --scope org --min-gear eco --max-gear high
fractalpus gear set high --scope epic:1608
fractalpus preset balanced
```

### Cross-Family Peer Reviewers

Run fast, low-cost swarms for throughput while optionally consulting an independent second model family (Claude Code or Codex CLI) on non-trivial PRs:

```bash
fractalpus peer-review enable claude-code   # or: codex
fractalpus peer-review status
fractalpus peer-review run --scope pr
fractalpus peer-review disable claude-code  # or: codex
```

- **Shipped defaults (`peer_reviewers`):** Both `claude_code` (`claude-opus-4-6`) and `codex` (`gpt-5.3-codex`) ship with `enabled: false` and live **strictly separate from `banned_models`**.
- **Anti-loop guardrails:** `max_passes_per_pr = 1`, `skip_trivial_under_files = 4`, `auto_leverage_when_enabled = true`. When unavailable or disabled, Fractalpus falls back gracefully to same-harness verification. Full guide: [`docs/PEER-REVIEWERS.md`](docs/PEER-REVIEWERS.md).

### Upgrading & Auto-Upgrading

```bash
fractalpus upgrade --from-github --ref main --auto-upgrade
fractalpus upgrade --all-repos
fractalpus upgrade --check
fractalpus upgrade --latest
```

- **All 14 `upgrade` flags:** `--repo`, `--all-repos`, `--dry-run`, `--migrate-legacy`, `--plugins-dir`, `--from-github`, `--auto-upgrade`, `--ref`, `--mode`, `--force`, `--check`, `--latest`, `--allow-downgrade`, `--json`.
- **`SessionStart` auto-sync (`hooks/session_start.py`):** `auto_sync_plugin_if_needed()` keeps installed wheel plugins in sync automatically when SemVer advances (or same-version SHA-256 differs), skips git checkouts, and respects `FRACTALPUS_NO_AUTO_PLUGIN_SYNC=1`.
- **Preserved automatically on every upgrade:** `.ops/MISSION.json`, `.ops/fractalpus.json`, and `.ops/fractalpus.local.json`.
- Guides: [`docs/UPGRADING.md`](docs/UPGRADING.md) & [`docs/UPGRADE-AND-MIGRATION.md`](docs/UPGRADE-AND-MIGRATION.md).

---

## Origin, Philosophy & Core Laws

Fractalpus grew from two `@joshpdev` founder insights — **¿Por Qué No Los Dos?** (May 22) and **Octopus fractalis agenticus** (Aug 28). Read the full origin story in [`docs/ORIGIN_AND_PHILOSOPHY.md`](docs/ORIGIN_AND_PHILOSOPHY.md).

<p align="center">
  <img src="assets/lore/por-que-no-los-dos-may22.jpg" alt="May 22 origin lore post — ¿Por Qué No Los Dos? comparing one 150 IQ coder vs 10x 130 IQ coders" width="46.3%" />
  &nbsp;&nbsp;
  <img src="assets/lore/fractalpus-octopus-fractalis-agenticus-aug28.jpg" alt="Aug 28 origin lore post — FRACTALPUS (Octopus fractalis agenticus) noting 2/3 of bio-octopus compute lives in their arms" width="45.7%" />
</p>

### Core Engineering Laws & RSI Ethos

> **Friction is a gift.** **Hone autonomic reflex.** **Improve through the work.** **Channel the water.** **Up hill is the only way.** **Physics, not wishes.** **Signal-to-noisemaxx.** **Snoop does not roll his own joints.** **There's a guy for that.** **Go deep, go wide. Do.** **Reduce, Reuse, Recycle.** **Take the wheel and drive.**

- **Honesty Ladder:** Separate observed receipts, deductions, and hypotheses (`unit_verified` ≠ `live_verified`).
- **Anti-Monkey-Paw:** Optimize for real human outcomes, never hollow `EXIT=0` theater — enforced by `immutable_rails` (`exit 3`), `borax_stub_audit.py --strict`, and `anti_theater_guard.py --strict`.
- **Zero LLM Polling:** Park reactively via `fractalpus bus watch` or `swarm_wait`.
- **Clean Git Hygiene:** Feature branch → real PR → independent review → squash-merge → `git pull --ff-only origin main`; disjoint file ownership, zero secrets, numeric PID kills only.

---

## Reference Vault

Exhaustive CLI, skill, PCP matrix, configuration, experiment ledger, and verification tables live in collapsed vaults below so the main scroll stays tight while 100% of machine-checked documentation remains intact and searchable.

<details>
<summary><strong>62-Command Unified CLI Reference (<code>v3.6.0</code>)</strong> — grouped by workflow (AST-verified against <code>scripts/fractalpus_cli.py</code>)</summary>

Common high-signal invocations: `fractalpus init --auto` · `fractalpus upgrade --all-repos` · `fractalpus board pr-closes` · `fractalpus bus status --tree` · `fractalpus models set --l3 <model> --l3-subagent <model>` · `fractalpus fleet list` · `fractalpus metrics`.

#### Core & Repo Lifecycle (9 commands)

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus init` | `[repo_dir]`, `--auto`, `--interactive`, `--project`, `--mission`, `--github-repo`, `--worktree-root`, `--ops-runtime-dir`, `--preset`, `--codex-hooks`, `--airgap`, `--bootstrap-main`, `--force` *(alias: `fractalpus init-org`)* | Stamp `.ops/` (incl. `.ops/fractalpus.lock.json`), `AGENTS.md`, and optional `.codex/` hooks (`init --auto` auto-detects repo defaults and runs a fail-open `<5s` Amdahl Contention Scan) |
| `fractalpus architect` | `[repo_dir]`, `--json`, `[options]` | Polyglot Amdahl Contention Radar + Strangler-Fig Cellular Splitter recommendations |
| `fractalpus exorcise` | `[repo_dir]`, `--modularize`, `--json`, `[options]` | 5-phase brownfield repo healing, rule-slop composting, and invariant protection |
| `fractalpus onboard` | `[repo_dir]`, `--auto`, `--json` | Guided repository onboarding and readiness checks |
| `fractalpus install` | `--target <dir>`, `--mode symlink\|junction\|copy`, `--force` | Link or copy Fractalpus into the Antigravity plugins directory |
| `fractalpus status` | `--repo <dir>`, `--json` | Inspect plugin version (`3.6.0`), install mode/target, repo schema, and legacy conflicts |
| `fractalpus v3-status` | `[--json]` | Fast `v3.6.0` status summary via `fractalpus.status_reader` |
| `fractalpus preset` | `[name]`, `--list`, `--repo <dir>`, `--config <path>` | List or apply `balanced`, `budget-fast`, or `frontier-heavy` presets from `examples/` |
| `fractalpus top` | `--ops-dir <dir>`, `--json` | Live ASCII tree of active agent conversations (`org_bus_supervisor.py`) |

#### Bus, Fleet & Topology (8 commands)

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus bus` | `launch`, `launch-one`, `launch-sniper`, `status --tree`, `watch`, `retire`, `rebind`, `validate`, `board-post`, `board-read`, `board-clear`, `audit-worktrees`, `close-wave`, `rotate-shift` | Forward to `org_bus` (conversation lifecycle, blackboard, zero-token OS watcher, `--registry-out`, `--repo-root`) |
| `fractalpus topology` | `[--task-json <json>]`, `--use-jev`, `--state-path <path>`, `--self-test` | Forward to `fractalpus.topology_router` (`AdaptOrch` + `AgentConductor` + `LinUCBBandit`) |
| `fractalpus fleet` | `add`, `list`, `remove` | Manage the multi-repo fleet registry |
| `fractalpus team` | `join`, `lease`, `renew`, `release`, `status`, `branch` | Multi-human co-swarm coordination with GitHub-native TTL leases and fencing tokens ([`docs/W23E_MULTI_HUMAN_COSWARM.md`](docs/W23E_MULTI_HUMAN_COSWARM.md)) |
| `fractalpus wire` | `protocol`, `bridge` | Run wire protocol (`wire_protocol`) or shadow fleet bridge (`wire_fleet_bridge`) commands |
| `fractalpus worktree` | `gc`, `[subcmd]`, `[options]` *(alias: `fractalpus worktrees`)* | Manage isolated agent git worktrees (`gc` prunes stale worktrees) |
| `fractalpus capsule` | `[args...]` | Shift capsule build/verify APIs via `fractalpus.shift_capsule` |
| `fractalpus route` | `recommend`, `ledger`, `budget` | Adaptive routing economy, budget ledger, and feature extraction |

#### Board, Shipping, CI & Peer Review (8 commands)

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus board` | `bootstrap`, `create`, `link`, `transition`, `comment`, `close`, `board`, `audit`, `apply-plan`, `pr-closes` | Forward to `gh_board` (GitHub Epics, native Sub-Issues, status labels, PR-close verification, and audit) |
| `fractalpus ship` | `[--repo <dir>]`, `--json`, `[options]` | Idempotently ship a PR: pre-check, verify checks, squash merge, and clean up |
| `fractalpus train` | `run --branches ...`, `autopilot`, `release`, `--crosscheck`, `--crosscheck-policy`, `--astra-audit` | Forward to `merge_train` ([`docs/wave11_cli.md`](docs/wave11_cli.md)) |
| `fractalpus ci` | `affected`, `local`, `graph` | Incremental CI, local CI runner, and repo dependency graph |
| `fractalpus ci-local` | `[--repo <dir>]`, `--changed`, `--run-tests`, `--test-timeout <sec>`, `--elegance`, `--baseline <ref>`, `--github-summary`, `--json` | Run local CI checks (lint, affected tests, hygiene, AST elegance delta) |
| `fractalpus oss-shield` | `[--repo <dir>]`, `--json`, `[options]` | Run OSS leakage shield check (`scripts/oss_shield_check.py`) |
| `fractalpus contribute` | `[subcmd]`, `[options]` | Contributor economy: claim issues, check status, verify PRs, reputation, and gates |
| `fractalpus peer-review` | `enable\|disable\|status\|run` (`claude-code\|codex`, `--model`, `--effort`, `--repo`, `--pr`, `--json`) | Configure and run external cross-family peer reviewers ([`docs/PEER-REVIEWERS.md`](docs/PEER-REVIEWERS.md)) |

#### Living RSI & SmartScripts (12 commands)

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus rsi` | `[args...]` | Forward commands to `fractalpus.rsi.cli` |
| `fractalpus shadow-rsi` | `[--json]` | Run offline Shadow RSI Daemon on telemetry runs |
| `fractalpus experiment-scientist` | `--baseline <path> --candidate <path> --output <path>` | Forward to `fractalpus.rsi.experiment` (`SymmetricEProcess` paired blind trials) |
| `fractalpus script` | `record`, `compile`, `run`, `list`, `inspect`, `heal`, `rollback`, `stats` | Record, compile, run, list, inspect, heal, rollback, and stat SmartScripts |
| `fractalpus smartscripts` | `[args...]` | Forward commands to `fractalpus.smartscripts.__main__` |
| `fractalpus jit` | `[--trials <n>]`, `--json` | Run Trace JIT stack-descent ablation and guard checks |
| `fractalpus graveyard` | `[args...]` | Forward to `scripts/graveyard_graph.py` (bi-temporal causal graveyard & scar recall) |
| `fractalpus scar` | `triage`, `draft-repro` | CI failure triage and scar harvester commands |
| `fractalpus dogfood` | `run` (`--ops-dir`, `--repo-root`, `--unit-only`, `--json`, `--json-out`) | Self-host 6-engine dogfood cycle runner |
| `fractalpus causal-replay` | `[args...]` | Forward commands to `fractalpus.causal_replay` |
| `fractalpus proof-verify` | `[args...]` | Forward commands to `fractalpus.proof_verifier` |
| `fractalpus autocurriculum` | `[args...]` | Forward commands to `benchmarks.azr_autocurriculum_w21c` |

#### MAX CUL & Jev System-1 Hot-Loop (3 commands)

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus cul` | `status`, `topology`, `operator`, `capture`, `probe`, `find`, `replay`, `auth`, `kill-switch`, `web-rag`, `scout`, `multitab`, `defect`, `visual-gate`, `cdp`, `modality`, `validate-trace` | Desktop/window CUL operator, capture, probe, topology, replay, auth, kill-switch, and v3 QA ([`skills/cul/SKILL.md`](skills/cul/SKILL.md)) |
| `fractalpus hands` | `status`, `desktop`, `act`, `windows`, `capture`, `browse`, `attach`, `policy` | Universal OS Desktop Apps/GUIs (Isolated HDESKs, Virtual Desktops 2..N, Co-Pilot — FIRST/EQUAL) + Parallel Real Browsers; Tier-A auto / Tier-B human-gated |
| `fractalpus jev` | `receipts`, `calibrate` | Jev calibration, hash-chained receipts, and conformal gate commands ([`docs/JEV_HOT_LOOP.md`](docs/JEV_HOT_LOOP.md)) |
| `fractalpus watch` | `<subcmd>` | Forward to `jev_watch` (standing evidence watch & idempotent wake) |

#### Collective IQ & Evaluation (10 commands)

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus blackboard` | `[--state-dir <dir>]`, `--json` | Inspect `StigmergicBlackboard` and `CausalGraveyard` state |
| `fractalpus tablets` | `[--registry-dir <dir>]`, `--json` | Inspect `FederatedRegistry` tablets and bundle hygiene |
| `fractalpus quorum` | `[--json]` | Run `quorum_policy` freshness, ballot, policy, and integrity checks |
| `fractalpus stigmergy` | `[args...]` | Forward to `fractalpus.pheromones` (stigmergic coordination compiler) |
| `fractalpus pheromones` | `[args...]` | Forward to `fractalpus.pheromones` (stigmergic pheromone ledger & decay) |
| `fractalpus specialization` | `select`, `propose`, `eval`, `scorecard` | Specialization selector, emergent overlays, and topology ledger |
| `fractalpus race` | `[args...]` | Forward to `scripts/speculative_race.py` (unified `S*` speculative races) |
| `fractalpus eval` | `[args...]` | Run Frontier Arena v2 evaluation suite |
| `fractalpus benchmark` | `[--json]`, `[options]` | Run closed-loop org benchmark or fault-injection suite |
| `fractalpus crosscheck` | `--base <sha> --a <sha> --b <sha>` | Forward to `behavioral_crosscheck` (4-variant behavioral crosscheck) |

#### Diagnostics, Models & Upgrades (11 commands)

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus models` | `set` (`--l0`, `--l1`, `--l2`, `--l3`, `--l3-subagent`, `--worker`, `--ban`), `show` | Inspect or atomically update model tiers, overrides, and bans |
| `fractalpus gear` | `show\|set <eco\|cruise\|high\|overdrive>`, `--scope`, `--min-gear`, `--max-gear`, `--override` | Inspect or set automatic transmission gears ([`docs/GEAR_SHIFTING.md`](docs/GEAR_SHIFTING.md)) |
| `fractalpus doctor` | `--repo <dir>`, `--json`, `--fix` | Validate config, `git`, `gh` CLI, hooks, repo state, and advisory vitals (`--fix` repairs drift) |
| `fractalpus v3-doctor` | `--fix`, `--json` | `v3.6.0` health and readiness diagnostics via `fractalpus.doctor` |
| `fractalpus capabilities` | `[--repo <dir>]`, `--verify-live`, `--json`, `--out <path>` | Machine-readable CLI & runtime capability manifest (`--out` writes UTF-8 without BOM) |
| `fractalpus live-probes` | `[--json]` | Run live capability probes via `fractalpus.live_probes` |
| `fractalpus metrics` | `--ops-dir <dir>`, `--json`, `--markdown`, `--out <path>` | Aggregate empirical cross-wave RSI telemetry from ops artifacts |
| `fractalpus vitals` | `--assert-live`, `--strict-advisory`, `--json`, `--repo-root <path>`, `--config <path>` | Forward to `org_vitals` (anti-dormancy & `borax_stub_audit`, [`docs/META_RSI_VITALS.md`](docs/META_RSI_VITALS.md)) |
| `fractalpus profile` | `[--ledger <path>]`, `--json` | Inspect cognitive trace profiler ledger and spend summaries |
| `fractalpus discover` | `[--repo <dir>]`, `--export-bridges`, `--harnesses <list>`, `--dry-run`, `--check`, `--json`, `--out <path>` | Probe installed harnesses, analyze primitive gaps, or export/drift-check cross-harness bridges |
| `fractalpus upgrade` | `--repo`, `--all-repos`, `--dry-run`, `--migrate-legacy`, `--plugins-dir`, `--from-github`, `--auto-upgrade`, `--ref`, `--mode`, `--force`, `--check`, `--latest`, `--allow-downgrade`, `--json` | Refresh plugin install, check/pull GitHub Releases, update `.ops/fractalpus.lock.json`, and run idempotent migrations (`upgrade --all-repos` updates every fleet repo) |

#### v3.8.0 Cellular Organ Suite (20 commands)

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus auction` | `[args...]` | Conflict-Cone Auction Scheduler for disjoint wave/PR allocation |
| `fractalpus autophagy-bot` | `[args...]` | Sleep Autophagy PR Bot for automated cruft and monolith pruning |
| `fractalpus autopilot` | `[args...]` | Autonomous wave and workflow autopilot runner |
| `fractalpus bon-mav` | `[args...]` | Best-of-N Multi-Agent Verification (BoN-MAV) tournament runner |
| `fractalpus cartridge` | `[args...]` | Portable Domain Cartridges and squad speciation manager |
| `fractalpus ci-triage` | `[args...]` | Auto-CI-Triage v2 failure classifier and cure synthesizer |
| `fractalpus evo-daemon` | `[args...]` | Live GEPA+DGM and 4D MAP-Elites self-evolving archive daemon |
| `fractalpus gh-browser-farm` | `[args...]` | Ghost Hands v2 32+ tab real Chrome/Edge browser farm |
| `fractalpus gh-cerebellum` | `[args...]` | Ghost Hands v2 live procedural cerebellum compiler & replay |
| `fractalpus gh-gauntlet` | `[args...]` | Ghost Hands v2 zero-AXTree dogfood gauntlet |
| `fractalpus gh-screenspot` | `[args...]` | ScreenSpot-Pro / OSWorld visual grounding benchmark harness |
| `fractalpus gh-som-zoom` | `[args...]` | Set-of-Mark (SoM) + crop-zoom visual grounding CLI |
| `fractalpus leaderboard` | `[args...]` | Cryptographically signed release-over-release Pareto leaderboard |
| `fractalpus mcp` | `[args...]` | Zero-dependency Living-Organism MCP server and bridge |
| `fractalpus memory` | `[args...]` | HippoRAG-2 bi-temporal provenance hypergraph and PPR recall |
| `fractalpus merkle` | `[args...]` | SLSA-for-Agents Merkle provenance ledger and receipt verifier |
| `fractalpus neuro-pbt` | `[args...]` | Neuro-PBT population-based training and evolution runner |
| `fractalpus stigmergic-board` | `[args...]` | Stigmergic Blackboard coordination and pheromone board |
| `fractalpus supervisor-daemon` | `[args...]` | `120s/240s` Heartbeat Supervisor daemon for non-freezing swarms |
| `fractalpus voi-plan` | `[args...]` | Value-of-Information (VoI) Scout Allocator and wave planner |

> **Namespace note:** `fractalpus init-org` aliases `fractalpus init`; `fractalpus worktrees` aliases `fractalpus worktree`. The installed console script (`fractalpus/cli.py`) additionally mounts `evolve` (`propose`, `shadow-run`, `prune`, `status`) and `elegance` outside the 82 AST commands in [`scripts/fractalpus_cli.py`](scripts/fractalpus_cli.py).

</details>

<details>
<summary><strong>18 Bundled Skills &amp; 5&times;9 DRY PCP Matrix</strong> — 5 levels &times; 9 composable roles (45 pairs)</summary>

*Evolved from `v2.8.0`'s `5×8` (`40`-pair) PCP matrix to `5×9` (`45`-pair) with `mutation_verifier`.*

#### 18 Bundled Skills (`skills/*/SKILL.md`)

| Skill | Purpose | Spec |
| :--- | :--- | :--- |
| `/astra-sniper` | Scoped 1-pass cross-family read-only peer red-team & multimodal judge (`models.peer_sniper`, opt-in) | [`SKILL.md`](skills/astra-sniper/SKILL.md) |
| `/borax-party` | Anti-slop Borax hunts, Prior-Art Pyramid ascension, honest falsification rituals, and Swarm Cup culture | [`SKILL.md`](skills/borax-party/SKILL.md) |
| `/exorcise` | AI-native 5-phase brownfield repo exorcism council: harvest facts, protect real invariants, challenge AI dogma, losslessly compost cruft & unleash rescue lanes | [`SKILL.md`](skills/exorcise/SKILL.md) |
| `/chief-of-staff` | Standing DRY ops charter reusable across `L0`–`L3` (board sync, verbatim dumps, worktrees, PR prep) | [`SKILL.md`](skills/chief-of-staff/SKILL.md) |
| `/cul` | Safe Computer Use Layer (`fractalpus cul`) owned-window workflow, kill-switch, and telemetry | [`SKILL.md`](skills/cul/SKILL.md) |
| `/gh-board` | GitHub Epics, native Sub-Issues, `level:L0`..`level:L3` labels, `apply-plan`, and ticket transitions | [`SKILL.md`](skills/gh-board/SKILL.md) |
| `/init-org` | Stamp the Layer-2 project cartridge (`AGENTS.md`, `.ops/`, optional `.codex/`) into any repo | [`SKILL.md`](skills/init-org/SKILL.md) |
| `/l0` | Executive orchestrator & maintainer interface (`models.l0`, Central Mantle) | [`SKILL.md`](skills/l0/SKILL.md) |
| `/l1` | Domain coordinator / shift lead (`models.l1`, fans out via `org_bus:L2` or `<=10`-file 1-hop snipers) | [`SKILL.md`](skills/l1/SKILL.md) |
| `/l2` | Focused coordination branch (`models.l2`, strict delegation via `org_bus:L3`) | [`SKILL.md`](skills/l2/SKILL.md) |
| `/l3` | Scoped Mode A execution lead (`models.l3`, native `/swarm` atomic workers, verifier split) | [`SKILL.md`](skills/l3/SKILL.md) |
| `/ops-delegate` | Delegate bounded ops bookkeeping to `chief_of_staff` via `fractalpus bus launch-one` | [`SKILL.md`](skills/ops-delegate/SKILL.md) |
| `/pcp` | DRY **5&times;9** (45-pair) Post-Compaction Prompt engine (`init` / `pin` / `render` / `inspect`) | [`SKILL.md`](skills/pcp/SKILL.md) |
| `/peer-reviewer` | Cross-family peer review via Claude Code or Codex CLI (`fractalpus peer-review`, `max_passes_per_pr = 1`) | [`SKILL.md`](skills/peer-reviewer/SKILL.md) |
| `/research-plan` | 2-Phase cheap-scout to falsifiable disjoint `plan.md` protocol | [`SKILL.md`](skills/research-plan/SKILL.md) |
| `/rsi-loop` | Closed-loop operational RSI (`Observe -> Diagnose -> Patch -> Verify`) across waves | [`SKILL.md`](skills/rsi-loop/SKILL.md) |
| `/shift-handoff` | Green/Yellow/Red staleness rubric + lossless `SHIFT_HANDOFF.{md,json}` handshake | [`SKILL.md`](skills/shift-handoff/SKILL.md) |
| `/upgrade` | Guided plugin, `.ops/`, `AGENTS.md`, and fleet upgrade workflow | [`SKILL.md`](skills/upgrade/SKILL.md) |

#### 5&times;9 DRY PCP Matrix (`scripts/pcp_engine.py` — 45 Composable Pairs)

Compiled deterministically by [`scripts/pcp_engine.py`](scripts/pcp_engine.py) as `Base + Level + Role + Project + RoleOverlay + Pins` (`max_pcp_chars = 8192`, `pcp_rotation_compactions = 1`). Topology ceilings are enforced by [`hooks/fractal_topology_guard.py`](hooks/fractal_topology_guard.py); post-compaction injection runs via [`hooks/pcp_recovery_hook.py`](hooks/pcp_recovery_hook.py). `models.role_overrides` ships empty (`{}`) by default and can override roles such as `chief_of_staff`, `researcher`, `skeptic`, and `verifier`.

| Level (5 — `pcp/levels/*.md`) | Scope |
| :--- | :--- |
| `l0` | Central Mantle — portfolio strategy & wave planning (L1 fan-out only) |
| `l1` | Primary Arms — domain/shift coordination (L2s or `<=10`-file 1-hop snipers) |
| `l2` | Sub-Branches — strict `org_bus:L3` delegation (`l2_enforce_mode: "strict"`) |
| `l3` | Mode A Leads (`level:L3`) — deepest top-level tier; only tier spawning native `/swarm` workers |
| `worker` | Disjoint atomic authors, investigators & verifiers (`workspace: "inherit"`) |

| Core Role (9 — `pcp/roles/*.md`) | Function |
| :--- | :--- |
| `architect` | Design invariants, interfaces, schemas, and structural plans |
| `builder` | Disjoint implementation author with real E2E verification |
| `chief_of_staff` | Scoped ops, board evidence, briefs, worktrees, and PR prep |
| `coordinator` | Cross-lane scheduling and lossless handoff orchestration |
| `integrator` | Merge convergence, conflict gates, and stale branch/worktree pruning |
| `mutation_verifier` | Adversarial mutation & negative-test verification with byte-exact restore |
| `researcher` | Read-only scouting, prior-art citation, and root-cause discovery |
| `skeptic` | Independent ColMAD falsification and assumption auditing |
| `verifier` | Read-only acceptance evidence & regression checks separating unit vs. live |

**Emergent Overlays & `RoleBoundaryFirewall`:** Tracked in [`pcp/roles/registry.json`](pcp/roles/registry.json) and fenced by `RoleBoundaryFirewall` in [`scripts/role_overlay.py`](scripts/role_overlay.py), validating `edit_globs`, `banned_models`, `safety_rails`, and `tier_authority` before emission (`boundary_firewall_receipt_sha256`).

</details>

<details>
<summary><strong>6-Layer Config Merge, Presets &amp; Self-Contained Packaging</strong></summary>

[`scripts/config_loader.py`](scripts/config_loader.py) resolves the **6-layer** configuration merge from lowest &rarr; highest priority (validated against [`fractalpus.config.schema.json`](fractalpus.config.schema.json)):

| Layer | Source (Lowest &rarr; Highest Priority) | Notes |
| :---: | :--- | :--- |
| **1** | `<PLUGIN_ROOT>/fractalpus.config.json` | Shipped plugin defaults |
| **2** | `~/.config/fractalpus/config.json`, then `~/.fractalpus/config.json` | Global user overrides (XDG, then home shorthand; `$FRACTALPUS_USER_CONFIG` overrides both) |
| **3** | `<repo>/.ops/ORG_CONFIG.json` (legacy compat), then `<repo>/.ops/fractalpus.json` | Committed portable repo config; linked worktrees inherit the primary repo's `.ops/` config |
| **4** | `<repo>/.ops/fractalpus.local.json` | Machine-local gitignored override (`paths.*`, `antigravity_project_id`, team identity) |
| **5** | `$FRACTALPUS_CONFIG` (or explicit `--config` / `explicit_config_path`) | Ad-hoc runtime JSON override file |
| **6** | Environment variables | `FRACTALPUS_MODEL_*`, `FRACTALPUS_BANNED_MODELS*`, `FRACTALPUS_UNBAN_MODELS`, `FRACTALPUS_WORKTREE_ROOT`, `FRACTALPUS_OPS_RUNTIME_DIR`, `FRACTALPUS_CURRENT_STATE_PATH`, `FRACTALPUS_SHIFTS_DIR`, `FRACTALPUS_GITHUB_REPO`, `ANTIGRAVITY_PROJECT_ID` |

Keep `.ops/fractalpus.json` portable for public repos (set `github.repo` or let `fractalpus init --auto` auto-detect it from `git remote`) and place drive-specific paths inside gitignored `fractalpus.local.json`:

```json
{
  "$schema": "https://github.com/josh-p-dev/Fractalpus/fractalpus.config.schema.json",
  "schema_version": "1.0",
  "org_name": "MyProject",
  "github": { "repo": "your-org/your-repo", "enforce_issue_binding": true, "require_sub_issues_per_wave": true },
  "models": { "l0": "gemini-4-neon-high", "l1": "gemini-helium-high", "l2": "gemini-helium-medium", "l3": "gemini-helium-medium", "worker": "gemini-helium-low" },
  "gear_state": { "auto_transmission": true, "default": "cruise" },
  "topology": { "max_parallel_l2_per_l1": null, "l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0 }
}
```

#### 3 Shipped Presets (`fractalpus preset <name>`)

| Preset | File | L0 / L1 / L2 / L3 / Worker | Best For |
| :--- | :--- | :--- | :--- |
| `balanced` | [`examples/preset-balanced.json`](examples/preset-balanced.json) | `neon-high` / `neon-medium` / `helium-high` / `helium-medium` / `helium-medium` | Day-to-day mixed multi-tier waves |
| `budget-fast` | [`examples/preset-budget-fast.json`](examples/preset-budget-fast.json) | `neon-medium` / `helium-high` / `helium-medium` / `helium-medium` / `helium-medium` | High-throughput refactors, sweeps, and migrations |
| `frontier-heavy` | [`examples/preset-frontier-heavy.json`](examples/preset-frontier-heavy.json) | `neon-high` / `neon-high` / `neon-medium` / `helium-high` / `helium-high` | Architecture redesigns, proofs, and root-cause forensics (`peer_sniper_effort: "xhigh"`) |

**Self-Contained Packaging:** `fractalpus-3.6.0-py3-none-any.whl` is a zero-dependency pure Python `>=3.10` stdlib wheel (`dependencies = []`) bundling plugin assets and hooks inside `_plugin_root/` (for `SessionStart` auto-sync) and shared data files under `share/fractalpus/` — including `assets/logo.svg` &rarr; `share/fractalpus/assets/logo.svg`.

</details>

<details>
<summary><strong>Full Grand Experiment Ledger (32 Trials) &amp; 14 Persistent Mega-Epics (A&ndash;N)</strong></summary>

> **Honesty Ladder:** Entries below strictly distinguish `LIVE_VERIFIED`, `UNIT_VERIFIED`, `NEGATIVE`, and `INCONCLUSIVE`. Mechanism fixes never get framed as accuracy lifts when controls hit ceilings.

#### Grand Experiment Ledger (Waves 15&ndash;22 + Addendum III)

| ID | Wave | Status | Scope & Receipt Summary | Report |
| :--- | :--- | :---: | :--- | :--- |
| **M-1** | Wave 15/16 | `UNIT_VERIFIED` | Cognitive profiler (`.ops/cognitive_traces.jsonl`) & Trace-JIT stack-descent (`min_count=5`, `min_pass_rate=0.95`). | [M-1](docs/cognitive_profiler_trace_jit.md) |
| **F-2** | Wave 16 | `UNIT_VERIFIED` | Shadow evolution & `SymmetricEProcess` firewall (`alpha=0.05`, `p1=0.75`, `threshold=40.0`, `MAX_PATCH_BYTES=8192`). | [F-2](docs/shadow_evolution_f2.md) |
| **E-2** | Wave 16 | `UNIT_VERIFIED` | Zero-trust Federated Swarm Protocol (SHA-256 content-addressed tablets, hygiene gates, trust tiers). | [E-2](docs/federated_swarm_protocol_e2.md) |
| **B-2** | Wave 16 | `UNIT_VERIFIED` | Multi-agent isolated CUL pool (`max_concurrency=256` CDP/vdisp, `1` desktop, atomic kill-switch; `SIM_ONLY`). | [B-2](docs/cul_multi_agent_pool_b2.md) |
| **G-1** | Wave 16 | `UNIT_VERIFIED` | `StigmergicBlackboard` (`799` char budget), bi-temporal `CausalGraveyard` (`quarantine_threshold=20.0`), `PeerReputationLedger`. | [G-1](docs/blackboard_collective_iq.md) |
| **G-2** | Wave 16 | `UNIT_VERIFIED` | Modality router & WAL skill compiler deterministic paired replay (`SIM_ONLY`, `n=20`): `28,000ms -> 30ms`, `s1_hit_rate=1.0`. | [G-2](docs/modality_router_skill_compiler_g2.md) |
| **L-1** | Wave 16 | `UNIT_VERIFIED` | Topology Arena (`5` topologies / `6` arms, matched `24000` tok / `120.0s` / `40` tools); synthetic suite only. | [L-1](docs/topology_arena_l1.md) |
| **I-1** | Wave 16 | `UNIT_VERIFIED` | BOED active-inference scientist (Lindley EIG / Box-Hill KL / Pearl `do()`), calibrator `sens>=0.90`, `spec>=0.90`. | [I-1](docs/boed_scientist_i1.md) |
| **H-1** | Wave 16 | `UNIT_VERIFIED` | Domain-agnostic Mechanism Index (`5` mechanisms, `BijectiveObfuscator` `lexical_overlap==0.0`, `StaticMethodCompiler`). | [H-1](docs/mechanism_index_h1.md) |
| **K-1** | Wave 16 | `UNIT_VERIFIED` | Second-order recursion 4-arm matrix (`-B -I` subprocess oracle, `5x5` MAP-Elites, `FDR q=0.05`). | [K-1](docs/second_order_recursion_k1.md) |
| **A-3** | Wave 17 | `LIVE_VERIFIED` | Live self-hosting dogfood loop (`6/6` stages ok, `1.093ms` fail-open hook, `2,800` modeled tokens saved, `mcnemar p=0.000488`). | [A-3](docs/self_host_dogfood_loop.md) |
| **J-3** | Wave 17 | `NEGATIVE` | Active Executable Tablets (`C5` + BOED EIG) live trial: `1/24` (`4.17%`); exposed Double Premature Closure & `6/12` auto-probe cannibalization. | [J-3](docs/active_executable_tablets_j3.md) |
| **C-3** | Wave 17 | `UNIT_VERIFIED` | 4-gen FractalWire deterministic offline benchmark (`live_llm_mode=false`, `16` msgs): Gen 3/4 `+90.4%` primed (`+76.42%` post-hoc w/ retry) vs JSON `+31.3%`; Gen-2 net-negative. | [C-3](docs/fractalwire_agent_comms.md) |
| **C-5** | Wave 18 | `UNIT_VERIFIED` | Astra-hardened Gen-3/4 FractalWire shadow fleet bridge (`7` P1s fixed, `96` tests passed); pre-fix live pilot superseded by `C-5R`. | [C-5](docs/fractalwire_live_eval.md) |
| **H-3** | Wave 18 | `INCONCLUSIVE` | Canonical tuple AST schema cured H-2 compiler/schema confounder (`0/20 -> 16/16`), but `0/16` live transfer due to compositional gap. | [H-3](docs/experiments/epic_h3_canonical_ast.md) |
| **J-4** | Wave 18 | `INCONCLUSIVE` | Surgical canary (`C6 <=2` probes) & procedural (`C7`) verified the mechanism cure (`6/12 -> 2/12` C6, `0/12` C7; agent probes `2.0 -> 4.13..5.46`), but accuracy was inconclusive due to a `24/24` ceiling across all arms (`B0` also `24/24`, `p=1.0`). | [J-4](docs/experiments/epic_j4_surgical_canary_procedural.md) |
| **K-3** | Wave 18 | `INCONCLUSIVE` | Blind-graded non-ceiling recursion: 1st-order lift confirmed (`+22.20%` `gen_1` / `+22.35%` `gen_2`, `q=3.18e-6`); 2nd-order lift inconclusive (`+0.15%`, `q=0.946`) at `1.92x` tokens. | [K-3](docs/experiments/epic_k3_non_ceiling_recursion.md) |
| **L-3** | Wave 18 | `INCONCLUSIVE` | Calibrated R3 (`n=8`, `40` trials): `fractalpus_4tier` `8/8` (`0.84x` tok, `13.88s`) vs single-agent `4/8` (`48.62s`); directional `p=0.1250` (underpowered). | [L-3](docs/experiments/epic_l3_calibrated_topology_arena.md) |
| **L-4** | Wave 19D | `NEGATIVE` | Powered R3 (`n=24/arm`, `120` trials): contradicted `L-3` — `fractalpus_4tier` fell to `9/24` (`37.5%`, `1.506x` tok, `coordination_tax_dominated`), directly motivating Wave 4 Adaptive Topology (`<=10`-file 1-hop snipers). | [L-4](docs/experiments/wave19_grand_experiment_power.md) |
| **J-5** | Wave 19D | `INCONCLUSIVE` | Tight-budget (`budget=5`, `n=24`) surgical canary: `C6` `18/24` (`75.0%`) vs `B0` `17/24` (`70.8%`, `p=1.0`) vs `C7` `16/24` (`66.7%`). | [J-5](docs/experiments/wave19_grand_experiment_power.md) |
| **C-5R** | Wave 19D | `INCONCLUSIVE` | Post-Astra live 3-arm FractalWire re-run (`n=20`, `60` blinded trials): `+13.28%` E2E token cut, `20/20` accuracy (`0/300` zero-token eliminated, `p=1.0`); below `+40.0%` gate. | [C-5R](docs/experiments/wave19_grand_experiment_power.md) |
| **H-4/J-6** | Wave 20D | `INCONCLUSIVE` | CEGIS/SyGuS invention synthesis & hash-pinned capsule transfer (`30` worlds): `14/30` (`0.467`) vs `13/30` (`0.433`) baselines. | [H-4/J-6](docs/experiments/wave20_h4_j6_cegis_capsules.md) |
| **L-5** | Wave 20A | `INCONCLUSIVE` | Heterogeneous tiering & adaptive router (`n=24`, `4` strata): `flat_peer_guild` `+0.2083` (`p=0.1797`), 4-tier `-0.0417` (`p=1.0`). | [L-5](docs/experiments/wave20_l5_heterogeneous_topology.md) |
| **W21-A** | Wave 21A | `UNIT_VERIFIED` | Causal OPE (SCM + DR-OPE, `250` synthetic + `154` mined traces): `do(adaptive_router)` `+0.396` DR CI `[0.318, 0.494]`; watchdog inconclusive. | [W21-A](docs/experiments/wave21_causal_ope.md) |
| **W21-B** | Wave 21B | `INCONCLUSIVE` | Proof-gated neuro-symbolic capsules (`30` worlds): `4/4` adversarial rejection; `13/30` gated vs `14/30` ungated vs `13/30` baseline. | [W21-B](docs/experiments/wave21_proof_gated_capsules.md) |
| **W21-C** | Wave 21C | `INCONCLUSIVE` | Absolute Zero (AZR) self-play autocurriculum (`n=30`): all `3` arms tied at `26/30` (`0.8667`, `p=1.0`). | [W21-C](docs/experiments/wave21_azr_autocurriculum.md) |
| **W21-D** | Wave 21D | `UNIT_VERIFIED` | Stigmergic zero-token workflow compiler (`SKILL-DISCO` + `F`-gate): routine `F=0.0` vs creative `F=0.9431` (simulated provenance). | [W21-D](docs/experiments/wave21_stigmergy_compiler.md) |
| **W22-A** | Wave 22A | `UNIT_VERIFIED` | Hierarchical CEGIS vs Flat CEGIS (`n=36` held-out, AST depths 5&ndash;8): `36.11%` vs `16.67%` (`McNemar p=0.0391`, deterministic bench). | [W22-A](docs/experiments/wave22_hierarchical_cegis.md) |
| **W22-B** | Wave 22B | `UNIT_VERIFIED` | `AnytimeScientist` sequential e-process & se-BH FDR (`1000` null streams): PASS (`e_value=23.4702`, `cs_low=0.01288`, offline). | [W22-B](docs/experiments/wave22_anytime_scientist.md) |
| **W22-C** | Wave 22C | `INCONCLUSIVE` | `StigmergicBusBridge` Pareto economics (`n=24`, `4` strata): `INCONCLUSIVE_CALIBRATION_OUT_OF_BAND` on live bridge. | [W22-C](docs/experiments/wave22_stigmergic_economics.md) |
| **W22-D** | Wave 22D | `NEGATIVE` | `CoevolutionForge` dual-population solver + verifier (`N=30`): **REJECTED** (`17/30` vs `26/30` baseline, `p=0.0039`, halted for `killed_verifier_collapse`). | [W22-D](docs/experiments/wave22_coevolution_forge.md) |
| **#1397** | Addendum III | `UNIT_VERIFIED` | Equal-budget structural capability comparison (`v2.12.0` vs HEAD): `+1.0` structural delta (`0/5 -> 5/5` Wave II modules in `159–262ms`, synthetic diagnostics). | [#1397](docs/RESEARCH_GRAND_EXPERIMENT_1397.md) |

#### The 14 Persistent Mega-Epics (`A–N`)

| ID | Mega-Epic | Status | Scope & Primary Docs |
| :-: | :--- | :--- | :--- |
| **A** | Control Plane & Dogfood (`#313`) | Active / `LIVE_VERIFIED` (A-3) | Self-hosting dogfood loop, live control-plane wiring, closed-loop org benchmark. [Dogfood](docs/self_host_dogfood_loop.md) &middot; [Wiring](docs/live_control_plane_wiring.md) &middot; [W25A](docs/W25A_CLOSED_LOOP_ORG_BENCHMARK.md) |
| **B** | Agent-Native CUL (`#314`) | Active / Windows live in `v3.x` | Multi-agent CUL pool, ElementStore/NativeBridge, Jev visual pyramid, VQA PR gate, Rust `cul_cli.exe`. [CUL](docs/cul/README.md) &middot; [Pool](docs/cul_multi_agent_pool_b2.md) &middot; [Visual Gate](docs/W23D_CUL_VISUAL_PR_GATE.md) |
| **C** | Repo Graph & FractalWire | Active / `UNIT_VERIFIED` (`C-5R` inc) | SQLite FTS5/BM25F AST repo graph, `<15ms` pre-edit symbol guard, 4-gen FractalWire & shadow bridge. [Repo Graph](docs/repo_graph_and_symbol_guard.md) &middot; [Symbol Guard](docs/symbol_guard_live_hook.md) &middot; [FractalWire](docs/fractalwire_agent_comms.md) |
| **D** | Consumer UX & Cognitive Profiler (`#317`) | Active / shipped in `v3.x` | Auto-upgrade & compounding `SessionStart`, Borax anti-stub enforcer, unified CLI hub. [Auto-Upgrade](docs/consumer_auto_upgrade_and_compounding.md) &middot; [Borax](docs/borax_anti_stub_enforcer.md) &middot; [CLI & Ship](docs/W26C_V2_CLI_AND_SHIP.md) |
| **E** | Federated Swarms | Active / `UNIT_VERIFIED` | Zero-trust content-addressed tablets & graveyard scars, signed proof-carrying capsules. [Federated Protocol](docs/federated_swarm_protocol_e2.md) &middot; [Capsules](docs/W24A_PROOF_CARRYING_CAPSULES.md) |
| **F** | Shadow Evolution & World Contracts (`#345`) | Active / `UNIT_VERIFIED` | Shadow-evolution RSI engine, immutable `OrgPhysicsContract` & `PivotController` FSM, Frontier Arena v2. [Shadow Evolution](docs/shadow_evolution_f2.md) &middot; [World Contract](docs/world_contract_pivot_quorum.md) &middot; [Arena v2](docs/W24C_FRONTIER_ARENA_V2.md) |
| **G** | Blackboard, Overlays & Rollups (`#346`) | Active / `UNIT_VERIFIED` | `StigmergicBlackboard`, bi-temporal `CausalGraveyard`, modality router, `RoleOverlay` + O(1) rollups, SmartScripts. [Blackboard](docs/blackboard_collective_iq.md) &middot; [Overlays](docs/overlays_rollups_and_blind_review.md) &middot; [SmartScripts](docs/smartscripts_engine.md) |
| **H** | Mechanism Index (`#355`) | Active / `H-3` inc | Domain-agnostic mechanism index, bijective obfuscation, canonical tuple AST retrieval, hierarchical CEGIS. [Mechanism Index](docs/mechanism_index_h1.md) &middot; [H-3](docs/experiments/epic_h3_canonical_ast.md) &middot; [W22-A](docs/experiments/wave22_hierarchical_cegis.md) |
| **I** | BOED Scientist (`#356`) | Active / `UNIT_VERIFIED` | Lindley EIG / Box-Hill KL / Pearl `do()` active-inference loop & `AnytimeScientist` sequential testing. [BOED](docs/boed_scientist_i1.md) &middot; [Anytime Scientist](docs/ANYTIME-SCIENTIST.md) |
| **J** | Active Executable Tablets (`#365`) | Active / `J-3` neg, `J-4/J-5` inc | Cumulative culture & intergenerational intelligence, surgical canary `C6` / procedural `C7`, web asset capsules. [J-3](docs/active_executable_tablets_j3.md) &middot; [J-4](docs/experiments/epic_j4_surgical_canary_procedural.md) &middot; [W26D](docs/W26D_WEB_ASSET_CONTRACT_CAPSULE.md) |
| **K** | Second-Order Recursion (`#368`) | Active / 1st-order confirmed | Frozen-generation recursion matrix, non-ceiling 2nd-order trials, judge mutation suite, compiled ops skills. [K-1](docs/second_order_recursion_k1.md) &middot; [K-3](docs/experiments/epic_k3_non_ceiling_recursion.md) &middot; [Judge Suite](docs/JUDGE_MUTATION_SUITE.md) |
| **L** | Topology Arena (`#359`) | Active / `L-4` neg, `L-3/L-5` inc | Matched-budget topology arena, R3 live evals, `n=24` power scaling, heterogeneous adaptive routing. [L-1](docs/topology_arena_l1.md) &middot; [L-3](docs/experiments/epic_l3_calibrated_topology_arena.md) &middot; [L-5](docs/experiments/wave20_l5_heterogeneous_topology.md) |
| **M** | Budget Ledger & Circuit Breakers (`#360`) | Active / `UNIT_VERIFIED` | Cognitive profiler & Trace-JIT, SQLite-WAL Reserve/Commit/Rollback `BudgetLedger`, Meta-RSI & routing economy. [Budget Ledger](docs/budget_ledger_and_resilience.md) &middot; [W23C](docs/W23C_META_RSI_AND_MEGA_M.md) &middot; [W24B](docs/W24B_ROUTING_ECONOMY.md) |
| **N** | Strategic Continuity & Fleet Scaling (`#361`) | Active / in-progress | Autonomous curriculum, synthetic worlds, cold-start/compaction Mega-Epic continuity hooks, Frontier Arena v2. [Continuity](docs/STRATEGIC_CONTINUITY.md) &middot; [Roadmap](docs/ROADMAP.md) |

> **Post-14 Expansion Epics (`O–R`):** Tracked in [`docs/ROADMAP.md`](docs/ROADMAP.md) and [`docs/POSSIBILITY_FRONTIER.md`](docs/POSSIBILITY_FRONTIER.md) — **O** (`#617` Multi-Human Co-Swarming & Contributor Protocol), **P** (`#1093` Multi-Agent CUL), **Q** (`#1226` CUL Dogfooding), and **R** (`#1227` Superhuman Foom Lab).

</details>

<details>
<summary><strong>Verification Gates &amp; Live Repository Scripts</strong> — 68 live modules in <code>scripts/*.py</code></summary>

#### Deterministic Local Verification Gates

```bash
# 1. Public hygiene, secret scanning, schema parity & CLI/role/skill doc-sync
python -B scripts/check_public_hygiene.py

# 2. Release version parity across pyproject.toml, plugin.json, README, llms.txt, AGENT-SETUP, CHANGELOG
python -B scripts/check_release_parity.py

# 3. Anti-theater AST guard (strict mode)
python -B scripts/anti_theater_guard.py --repo-root . --strict

# 4. Borax zero-shelfware & compounding-engine wiring audit
python -B scripts/borax_stub_audit.py --strict

# 5. Immutable RSI safety-rail self-check (32/32)
python -B -m fractalpus.rsi.immutable_rails --self-check

# 6. Incremental local CI & AST elegance delta
fractalpus ci-local --changed --elegance

# 7. Full Python test suite
python -B -m pytest -q

# 8. Live capability & environment probes
fractalpus capabilities --verify-live
```

#### Live Scripts Catalog (68 modules in `scripts/*.py`)

Every `.py` file live on disk under `scripts/` (benchmark runners live separately under `benchmarks/`; historical release notes live in [`CHANGELOG.md`](CHANGELOG.md)):

| Category | Live Scripts (`scripts/*.py`) |
| :--- | :--- |
| **CLI, Config, Setup & Migrations (`9`)** | [`_sibling_loader.py`](scripts/_sibling_loader.py), [`config_loader.py`](scripts/config_loader.py), [`fractalpus_cli.py`](scripts/fractalpus_cli.py), [`migrations.py`](scripts/migrations.py), [`quick_onboard.py`](scripts/quick_onboard.py), [`repo_profiler.py`](scripts/repo_profiler.py), [`summary_emitter.py`](scripts/summary_emitter.py), [`sync_living_docs.py`](scripts/sync_living_docs.py), [`upgrade_lock.py`](scripts/upgrade_lock.py) |
| **Orchestration, Bus, Board, PCP & Roles (`12`)** | [`gear_shifting.py`](scripts/gear_shifting.py), [`gh_board.py`](scripts/gh_board.py), [`memory_rollup.py`](scripts/memory_rollup.py), [`merge_train.py`](scripts/merge_train.py), [`ops_lease.py`](scripts/ops_lease.py), [`org_bus.py`](scripts/org_bus.py), [`org_bus_supervisor.py`](scripts/org_bus_supervisor.py), [`pcp_engine.py`](scripts/pcp_engine.py), [`role_overlay.py`](scripts/role_overlay.py), [`routing_bandit.py`](scripts/routing_bandit.py), [`shift_compactor.py`](scripts/shift_compactor.py), [`speculative_race.py`](scripts/speculative_race.py) |
| **Hygiene, Verification, CI & Security Gates (`17`)** | [`anti_theater_guard.py`](scripts/anti_theater_guard.py), [`auto_pr_visual_reflex.py`](scripts/auto_pr_visual_reflex.py), [`behavioral_crosscheck.py`](scripts/behavioral_crosscheck.py), [`blind_excerpt.py`](scripts/blind_excerpt.py), [`borax_stub_audit.py`](scripts/borax_stub_audit.py), [`check_public_hygiene.py`](scripts/check_public_hygiene.py), [`check_release_parity.py`](scripts/check_release_parity.py), [`ci_failure_triage.py`](scripts/ci_failure_triage.py), [`ci_router.py`](scripts/ci_router.py), [`clean_room_acceptance.py`](scripts/clean_room_acceptance.py), [`invoke_astra_portable.py`](scripts/invoke_astra_portable.py), [`live_activation_verify.py`](scripts/live_activation_verify.py), [`oss_shield_check.py`](scripts/oss_shield_check.py), [`peer_reviewer.py`](scripts/peer_reviewer.py), [`repo_graph.py`](scripts/repo_graph.py), [`symbol_guard.py`](scripts/symbol_guard.py), [`wheel_smoke_gate.py`](scripts/wheel_smoke_gate.py) |
| **Living RSI, Graveyard, Vitals & Eval (`11`)** | [`closed_loop_org_benchmark.py`](scripts/closed_loop_org_benchmark.py), [`friction_to_pr.py`](scripts/friction_to_pr.py), [`frontier_tournament.py`](scripts/frontier_tournament.py), [`graveyard_graph.py`](scripts/graveyard_graph.py), [`org_vitals.py`](scripts/org_vitals.py), [`rsi_metrics.py`](scripts/rsi_metrics.py), [`rsi_propose.py`](scripts/rsi_propose.py), [`scar_harvester.py`](scripts/scar_harvester.py), [`singularity_arena.py`](scripts/singularity_arena.py), [`sleep_consolidation.py`](scripts/sleep_consolidation.py), [`specialization_eval_arena.py`](scripts/specialization_eval_arena.py) |
| **Jev System-1 Reflex Engine (`6`)** | [`jev_adapter.py`](scripts/jev_adapter.py), [`jev_gates.py`](scripts/jev_gates.py), [`jev_receipts.py`](scripts/jev_receipts.py), [`jev_tile_search.py`](scripts/jev_tile_search.py), [`jev_triage_reflex.py`](scripts/jev_triage_reflex.py), [`jev_watch.py`](scripts/jev_watch.py) |
| **MAX CUL & Web RAG Pipeline (`13`)** | [`cul_dogfood_browser.py`](scripts/cul_dogfood_browser.py), [`cul_dogfood_native.py`](scripts/cul_dogfood_native.py), [`cul_dogfood_triage.py`](scripts/cul_dogfood_triage.py), [`cul_http_fetcher.py`](scripts/cul_http_fetcher.py), [`cul_jev_parser.py`](scripts/cul_jev_parser.py), [`cul_live_counterfactual_regression.py`](scripts/cul_live_counterfactual_regression.py), [`cul_multitab_cli.py`](scripts/cul_multitab_cli.py), [`cul_r7_reports.py`](scripts/cul_r7_reports.py), [`cul_research_scout.py`](scripts/cul_research_scout.py), [`cul_scout_cache.py`](scripts/cul_scout_cache.py), [`cul_url_guard.py`](scripts/cul_url_guard.py), [`cul_web_rag.py`](scripts/cul_web_rag.py), [`cul_web_rag_router.py`](scripts/cul_web_rag_router.py) |

</details>

---

## Contributing & Join the Builders

Fractalpus builds itself with `v3.6.0` — run it on real repositories, file honest friction reports, and help sharpen `v3.x`.

- **Real-repo dogfooding:** Install `v3.6.0`, run `fractalpus init --auto` on a real project, and [open an issue](https://github.com/josh-p-dev/Fractalpus/issues) for anything rough, confusing, or silently wrong.
- **Cross-OS hooks & ergonomics:** Windows PowerShell, macOS, and Linux edge cases across `hooks/`, `install`, `upgrade`, linked worktrees, and CLI output.
- **MAX CUL & Jev recipes:** Practical visual QA gates, `jev` System-1 tile/gate recipes, and deterministic replay fixtures.
- **Verification & anti-theater rigor:** Minimal repros, regression tests, and mutation checks that expose hollow passes.
- **Docs accuracy:** Tightening cold-repo onboarding, removing stale guidance, and keeping `README.md`, `llms.txt`, and `docs/AGENT-SETUP.md` in lockstep.

**Local pre-PR checks (run before opening a PR):**

```bash
python -B -m pytest -q
python -B scripts/anti_theater_guard.py --repo-root . --strict
python -B scripts/check_public_hygiene.py
python -B scripts/check_release_parity.py
```

Keep PRs small, focused, and tied to a feature branch (never force-push or bypass hooks). Separate *Intended*, *Implemented*, *Tested*, *Merged*, and *Verified Live* with command receipts — honest friction reports beat polished theater every time.

---

## License

MIT + NO CLAUDE License (**MITNC-1.0**, `SPDX-License-Identifier: LicenseRef-MITNC-1.0`) — see [`LICENSE`](LICENSE). The [upstream license](https://github.com/the-shop/mitnc) grants MIT-style permissions while excluding Anthropic, PBC and specified affiliates, crawlers, training pipelines, and automated systems from all license rights.

<p align="center">
  <img src="assets/logo.svg" alt="Fractalpus Emblem — cosmic obsidian medallion with cyan-violet-magenta fractal tentacles and golden-amber eyes" width="28" height="28" /><br/>
  <sub><strong>Fractalpus</strong> &middot; <em>Octopus fractalis agenticus</em> &middot; Distributed intelligence, one config file.</sub>
</p>
