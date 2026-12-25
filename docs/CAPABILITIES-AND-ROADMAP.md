# Fractalpus Capabilities & Roadmap (v3.8.2)

> **Single Source of Truth** for what is **Live Today in v3.8.2** versus what is **Planned on the Roadmap**. Deterministically synced via `python -B scripts/sync_living_docs.py --write` (zero network calls in CI).

---

<!-- FRACTALPUS:AUTOGEN:START -->
## Live Today (v3.8.2)

| Capability | What It Does & Why It's Powerful | Just Tell Your Agent... | Exact Command |
| :--- | :--- | :--- | :--- |
| **Cellular Monolith Surgery, Procedural Cerebellum Auto-Compiler & Live Emergent Cracked Squads (`v3.6.0+`)** | Self-dogfooded Cellular Monolith Surgery (`-12,089+` LOC across `specialization_selector.py`, `fractalpus_cli.py`, `org_bus.py`), Procedural Cerebellum Auto-Compiler, Live Emergent Cracked Squads + Hosted Jev Scorer, `fractalpus architect` CLI + `init` Amdahl Scan, `fractalpus exorcise`, and `v3.5.0` Crucible/Arena/Public-Audit Cures. | *"Run the cellular Amdahl scan or exorcise stale workspace drift."* | `fractalpus architect` / `fractalpus exorcise` |
| **Cellular Kernel, Anti-Fossilization, SmartScripts v2 & 3-Axis Frontier Eval Arena (`v3.5.0+`)** | Self-registering cellular CLI/bus/organ-probe kernel, Polyglot `fractalpus architect` Amdahl Contention Radar, SmartScript v2 Hybrid DAG Executor, Layer-4 Sleep Autophagy & Entropy Reaper, and 3-Axis Non-Ceiling Frontier Eval Arena. | *"Run the cellular architecture audit or SmartScripts v2 DAG pipeline."* | `fractalpus architect` / `fractalpus script list` |
| **Project Ghost Hands (MAX CUL v4, `v3.4.0+`)** | 3-tier Windows HDESK + Watchable Virtual Desktops + Dual-Mode Real Chrome/Edge Swarm Bridge + zero-Rust Windows binaries + Autonomic Tier A/B policy + **Hard Privacy Rail** (private local captures only; public repo contains approved synthetic artwork/SVGs only). | *"Drive desktop apps or parallel browsers with Ghost Hands under Tier A/B safety rails."* | `fractalpus hands status` / `fractalpus cul status` |
| **Sleep Consolidation & Living Brain Engine (`v3.0–v3.3`)** | Auto-graveyard antibody injection, cognitive-trace to `$0` local SmartScript mining, GEPA evolving specialization overlays, watch/shift compaction, and post-release sleep consolidation. | *"Run sleep consolidation and inspect recent graveyard antibodies."* | `fractalpus rsi cycle` / `fractalpus script list` |
| **RepoGraph Co-Change Disjoint Wave Planner & Box-A/Box-Z Tournament** | Incremental AST + co-change wave planner (`464ms`, `0` file overlaps) paired with Box-A/Box-Z speculative patch tournaments (`6.43x` speedup) for safe parallel execution. | *"Plan disjoint parallel waves from the RepoGraph co-change index."* | `fractalpus status` / `fractalpus capabilities --json` |
| **Auto-CUL Visual PR Gate & MAX CUL v4 Offline Replay Lab** | Deterministic-first UI automation (`fractalpus/cul/`: `jev_vision_pyramid.py`, `visual_pr_gate.py`, `ab_diff_runner.py`, `counterfactual_harness.py`, `cdp_channel.py`), zero-Rust Windows binaries, Playwright visual QA, and offline static `docs/cul/Fractalpus-CUL-Lab.html`. | *"Run the CUL visual QA gate or offline replay validator."* | `fractalpus cul visual-qa` / `node docs/cul/check.mjs --self-test` |
| **Hosted `jev-1.16.0` Auto-Transmission (default-ON) + `$0` Local Deterministic Tiers** | Hosted HTTPS API (`https://api.typesafe.ai`, model `jev-1.16.0`, `gear_state.auto_transmission` default-ON, with deterministic offline parity) for sub-200ms triage and vision; only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local. See [JEV-SETUP.md](./JEV-SETUP.md). | *"Check hosted Jev API configuration or run deterministic offline parity."* | `fractalpus jev calibrate` / `fractalpus doctor --json` |
| **Unlimited Parallelism (`#unlimited` / `null` Default)** | Zero arbitrary slot caps across all orchestration tiers (`max_parallel_l1: null`, `max_parallel_l2_per_l1: null`, `max_workers_per_l2: null`, `max_parallel_l3_per_l2: null`, `max_subagents_per_l3: null`). Bounded only by disjoint file ownership and host resources. | *"Fan out all disjoint specialist slices without artificial slot caps."* | `fractalpus capabilities --json` |
| **Strict 4-Tier Parallel Specialists & `<=10`-File Sniper Fast Path** | Hierarchical **L0 -> L1 -> L2 -> Mode A L3 -> Native `/swarm`** orchestration with strictly disjoint file ownership and isolated git worktrees, plus a 1-hop sniper fast path for focused fixes (`adaptive_topology.sniper_max_files: 10`). | *"Spin up specialist workers on disjoint files, or use a 1-hop sniper for `<=10` files."* | `fractalpus dispatch --help` / `fractalpus bus launch-sniper` |
| **Automatic Context & Rev-32 Shift Rotation (`5x9` DRY PCP)** | Tracks token/turn budgets (`15/20` turns sub-L0, `50/60` turns L0), rotates stale shifts losslessly via `SHIFT_HANDOFF.md`/`.json`, and renders canonical Post-Compaction Prompts (**PCP `5x9`** matrix: 5 levels x 9 roles). | *"Check shift budgets and rotate to a fresh shift with a lossless handoff."* | `fractalpus pcp render` |
| **Living RSI & Hash-Sealed Receipts** | Closed-loop self-improvement (`fractalpus/rsi/`: `daemon.py`, `loop.py`, `autopr.py`, `immutable_rails.py`, `anomaly_and_synthesis.py`) with SHA-256 / HMAC-sealed holdout receipts (`fractalpus/holdout_gate.py`) and `SingularityArena` regression gating. | *"Check RSI status and verify hash-sealed holdout receipts."* | `fractalpus rsi status` / `fractalpus doctor --json` |
| **GitHub Issues & Project v2 Coordination** | Syncs Epics, native Sub-Issues, `level:L0..L3` labels, PR-closing links, and GitHub Project v2 status columns directly from the CLI. | *"Sync this epic and its sub-issues with the GitHub Project board."* | `fractalpus board sync` / `fractalpus project-sync` |
| **Cross-Family Peer Review (Strictly Opt-In)** | External `peer_sniper`, **Codex**, and **Claude Code** reviewers are disabled by default (`models.peer_sniper_enabled: false`, `peer_reviewers.codex.enabled: false`, `peer_reviewers.claude_code.enabled: false`) — zero silent external API calls. See [PEER-REVIEWERS.md](./PEER-REVIEWERS.md). | *"Only if explicitly opted in, run a cross-family peer review on this PR diff."* | `fractalpus review --cross-family` |
| **Dad-Mode CLI & Live Probes (`83` Commands)** | Single-command health, repair, and capability verification across `83` top-level CLI commands, `18` bundled skills, `68` scripts, plugin versions, hooks, config, git, and live/offline probes (`fractalpus status`, `doctor --fix`, `capabilities --verify-live` via `fractalpus/live_probes.py`). | *"Check repo status, auto-fix safe drift, and run live capability probes."* | `fractalpus status` / `fractalpus doctor --fix` / `fractalpus capabilities --verify-live` |

---

## Planned Roadmap

Items below are tracked in [ROADMAP.md](./ROADMAP.md) and open GitHub milestones — they are **not** yet shipped as default-on `v3.8.2` capabilities:

- Upcoming milestones are tracked in [ROADMAP.md](./ROADMAP.md) and open GitHub milestones.

For full milestone details, Mermaid roadmap graph, and architectural invariants, see [ROADMAP.md](./ROADMAP.md).
<!-- FRACTALPUS:AUTOGEN:END -->
