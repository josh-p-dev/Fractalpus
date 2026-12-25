# Fractalpus Capabilities & Roadmap (v3.8.2)

> **Single Source of Truth** for what is **Live Today in v3.8.2** versus what is **Planned on the Roadmap**. Deterministically synced via `python -B scripts/sync_living_docs.py --write` (zero network calls in CI).

---

<!-- FRACTALPUS:AUTOGEN:START -->
## Live Today (v3.8.2)

| Capability | What It Does & Why It's Powerful | Just Tell Your Agent... | Exact Command |
| :--- | :--- | :--- | :--- |
| **Cellular Kernel, Procedural Cerebellum & Live Organ Audit (`v3.6.0+`)** | Self-registering cellular CLI/bus/organ-probe architecture (`10` registered organ probes), Procedural Cerebellum Auto-Compiler, `fractalpus architect` Amdahl Contention Radar, and `fractalpus exorcise` brownfield repo cleanup. | *"Run the cellular Amdahl scan, organ wiring audit, or exorcise stale drift."* | `fractalpus architect` / `fractalpus exorcise` |
| **SmartScripts v2 Hybrid DAG & Frontier Eval Arena (`v3.5.0+`)** | Deterministic-first SmartScript v2 Hybrid DAG executor, Layer-4 Sleep Autophagy & Entropy Reaper, and 3-Axis Non-Ceiling Frontier Eval Arena with Honesty Ladder receipts. | *"Run the cellular architecture audit or SmartScripts v2 DAG pipeline."* | `fractalpus architect` / `fractalpus script list` |
| **Project Ghost Hands (MAX CUL v4, `v3.4.0+`)** | 3-tier Windows HDESK + Watchable Virtual Desktops + Dual-Mode Real Chrome/Edge Swarm Bridge + zero-Rust Windows binaries + Autonomic Tier A/B policy + **Hard Privacy Rail** (private local captures only; public repo contains approved synthetic artwork/SVGs only). | *"Drive desktop apps or parallel browsers with Ghost Hands under Tier A/B safety rails."* | `fractalpus hands status` / `fractalpus cul status` |
| **Rev 40 QualityMaxx Model Routing (`fractalpus.config.json`)** | Config-driven default tiers: L0 `gemini-4-neon-xhigh`, L1 `gemini-4-neon-high`, L2 `gemini-4-neon-medium`, L3 `gemini-helium-high`, Worker `gemini-helium-medium` with auto-transmission gears (`eco` / `cruise` / `high` / `overdrive`). | *"Inspect active model tiers and auto-transmission gear routing."* | `fractalpus models show` / `fractalpus gear show` |
| **Sleep Consolidation & Living Brain Engine (`v3.0–v3.3`)** | Auto-graveyard antibody injection, cognitive-trace to `$0` local SmartScript mining, GEPA evolving specialization overlays, watch/shift compaction, and post-release sleep consolidation. | *"Run sleep consolidation and inspect recent graveyard antibodies."* | `fractalpus rsi cycle` / `fractalpus script list` |
| **RepoGraph Co-Change Disjoint Wave Planner & Box-A/Box-Z Tournament** | Incremental AST + co-change wave planner (`0` file overlaps) paired with Box-A/Box-Z speculative patch tournaments for safe parallel execution. | *"Plan disjoint parallel waves from the RepoGraph co-change index."* | `fractalpus status` / `fractalpus capabilities --json` |
| **Auto-CUL Visual PR Gate & MAX CUL v4 Offline Replay Lab** | Deterministic-first UI automation (`fractalpus/cul/`), zero-Rust Windows binaries, Playwright visual QA, and offline static `docs/cul/Fractalpus-CUL-Lab.html`. | *"Run the CUL visual QA gate or offline replay validator."* | `fractalpus cul visual-qa` / `node docs/cul/check.mjs --self-test` |
| **Hosted `jev-1.16.0` Auto-Transmission (default-ON) + `$0` Local Deterministic Tiers** | Hosted HTTPS API (`https://api.typesafe.ai`, model `jev-1.16.0`, `gear_state.auto_transmission` default-ON, with deterministic offline parity) for sub-200ms triage and vision; only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local. See [JEV-SETUP.md](./guide/JEV-SETUP.md). | *"Check hosted Jev API configuration or run deterministic offline parity."* | `fractalpus jev calibrate` / `fractalpus doctor --json` |
| **Unlimited Parallelism (`#unlimited` / `null` Default)** | Zero arbitrary slot caps across all orchestration tiers (`max_parallel_l1: null`, `max_parallel_l2_per_l1: null`, `max_workers_per_l2: null`, `max_parallel_l3_per_l2: null`, `max_subagents_per_l3: null`). Bounded only by disjoint file ownership and host resources. | *"Fan out all disjoint specialist slices without artificial slot caps."* | `fractalpus capabilities --json` |
| **Strict 4-Tier Parallel Specialists & `<=20`-File Sniper Fast Path** | Hierarchical **L0 -> L1 -> L2 -> Mode A L3 -> Native `/swarm`** orchestration with strictly disjoint file ownership and isolated git worktrees, plus a 1-hop sniper fast path for focused fixes (`topology.sniper_max_files: 20`). | *"Spin up specialist workers on disjoint files, or use a 1-hop sniper for `<=20` files."* | `fractalpus dispatch --help` / `fractalpus bus launch-sniper` |
| **Automatic Context & Shift Rotation (`5x9` DRY PCP)** | Tracks token/turn budgets (`15/20` turns sub-L0, `50/60` turns L0), rotates stale shifts losslessly via `SHIFT_HANDOFF.md`/`.json`, and renders canonical Post-Compaction Prompts (**PCP `5x9`** matrix: 5 levels x 9 roles). | *"Check shift budgets and rotate to a fresh shift with a lossless handoff."* | `fractalpus pcp render` |
| **Living RSI & Hash-Sealed Receipts** | Closed-loop self-improvement (`fractalpus/rsi/`) with SHA-256 / HMAC-sealed holdout receipts (`fractalpus/holdout_gate.py`) and `SingularityArena` regression gating. | *"Check RSI status and verify hash-sealed holdout receipts."* | `fractalpus rsi status` / `fractalpus doctor --json` |
| **GitHub Issues & Project v2 Coordination** | Syncs Epics, native Sub-Issues, `level:L0..L3` labels, PR-closing links, and GitHub Project v2 status columns directly from the CLI. | *"Sync this epic and its sub-issues with the GitHub Project board."* | `fractalpus board sync` / `fractalpus project-sync` |
| **Cross-Family Peer Review (Strictly Opt-In)** | External `peer_sniper`, **Codex**, and **Claude Code** reviewers are disabled by default (`models.peer_sniper_enabled: false`, `peer_reviewers.codex.enabled: false`, `peer_reviewers.claude_code.enabled: false`) — zero silent external API calls. See [PEER-REVIEWERS.md](./reference/PEER-REVIEWERS.md). | *"Only if explicitly opted in, run a cross-family peer review on this PR diff."* | `fractalpus review --cross-family` |
| **Dad-Mode CLI & Live Probes (`84` Commands, Honesty Ladder)** | Single-command health, repair, and `LIVE_VERIFIED` capability probes across `84` top-level CLI commands, `18` bundled skills, `69` scripts, and `10` registered organ probes (`fractalpus status`, `doctor --fix`, `capabilities --verify-live`). | *"Check repo status, auto-fix safe drift, and run live capability probes."* | `fractalpus status` / `fractalpus doctor --fix` / `fractalpus capabilities --verify-live` |

---

## Planned Roadmap

Items below are tracked in [ROADMAP.md](./ROADMAP.md) and open GitHub milestones — they are **not** yet shipped as default-on `v3.8.2` capabilities:

- **`v3.9.0` — The Awakened & Exorcised Organism**: Full repository exorcism & truth-sync, E3 CLI domain consolidation, Living-Docs v2 config/slash-command SSOT generation, fail-closed doc drift guards, and Honesty Ladder `LIVE_VERIFIED` organ-wiring receipts.
- **`v4.0.0` — Autonomous Multi-Repo Federation**: Autonomous multi-repo fleet federation, opt-in federated knowledge tablets, cross-repo merge-train orchestration, and self-verifying release pipelines.

For full milestone details, Mermaid roadmap graph, and architectural invariants, see [ROADMAP.md](./ROADMAP.md).
<!-- FRACTALPUS:AUTOGEN:END -->

---

## Ground-Truth Runtime Defaults (`v3.8.2` — Rev 40 QualityMaxx)

Runtime defaults live in [`fractalpus.config.json`](../fractalpus.config.json) (release wheel: `releases/download/v3.8.2/fractalpus-3.8.2-py3-none-any.whl`). Where generated text above lags behind config, `fractalpus.config.json` is authoritative:

- **Sniper Fast-Path Threshold:** `topology.sniper_max_files: 20` and `adaptive_topology.sniper_max_files: 20` (note: the autogen block above still displays `10` pending a `scripts/sync_living_docs.py` update).
- **Rev 40 QualityMaxx Model Defaults:**
  - `l0`: `gemini-4-neon-xhigh`
  - `l1`: `gemini-4-neon-high`
  - `l2`: `gemini-4-neon-medium`
  - `l3`: `gemini-helium-high`
  - `l3_subagent` / `worker` / `subagent`: `gemini-helium-medium`
  - `peer_sniper`: `gemini-4-neon-medium` (disabled by default; opt-in only)
- **Universal Banned Model Substrings:** `flash_lite`, `flash-lite`, `claude`, `anthropic`, `opus`, `sonnet`, `haiku`, `hydrogen`.
- **Evidence Standard:** Verify capabilities with live or offline command receipts (`fractalpus status`, `fractalpus doctor --json`, `fractalpus capabilities --json`) rather than unverified multipliers or stale static counts.

## Roadmap Horizons Beyond `v3.8.2`

- **`v3.9.0` — Exorcism, Distilled Docs & Stability (Planned):** Repository-wide Exorcism cleanup, distilled documentation hierarchy (`docs/README.md`, `guide/README.md`, `reference/README.md`, `archive/research/README.md`), drift purge across core living docs, and stability hardening.
- **`v4.0.0` — Next-Generation Horizon (Planned):** Frontier evolution building on the clean, stable `v3.9.0` foundation.

See [ROADMAP.md](./ROADMAP.md) for milestone tracking.

## Documentation Navigation

- **Docs Hub:** [README.md](./README.md)
- **Guides:** [guide/README.md](./guide/README.md)
- **Reference:** [reference/README.md](./reference/README.md)
- **Research Archive:** [archive/research/README.md](./archive/research/README.md)
- **Canonical Docs:** [ARCHITECTURE.md](./ARCHITECTURE.md) · [AGENT-SETUP.md](./AGENT-SETUP.md) · [ROADMAP.md](./ROADMAP.md) · [CHANGELOG.md](../CHANGELOG.md) · [llms.txt](../llms.txt)
