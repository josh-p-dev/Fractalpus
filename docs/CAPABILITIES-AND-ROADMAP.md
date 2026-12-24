# Fractalpus Capabilities & Roadmap (v3.0.0)

> **Single Source of Truth** for what is **Live Today in v3.0.0** versus what is **Planned on the Roadmap**.

---

## Live Today (v3.0.0)

| Capability | What It Does & Why It's Powerful | Just Tell Your Agent... | Exact Command |
| :--- | :--- | :--- | :--- |
| **Dad-Mode CLI & Clean-Room Acceptance** | Single-command health, repair, and capability checks across plugin versions, hooks, config, git, and live/offline probes (`status`, `doctor --fix`, `capabilities`). | *"Check repo status, auto-fix safe drift, and verify capabilities."* | `fractalpus status` / `fractalpus doctor --fix` / `fractalpus capabilities` (`fractalpus capabilities --verify-live` via `fractalpus/live_probes.py`) |
| **Strict 4-Tier Parallel Specialists** | Dispatches hierarchical **L0 -> L1 -> L2 -> L3 -> atomic subagents / `/swarm`** workers with strictly disjoint file ownership and isolated git worktrees. | *"Spin up specialist workers on disjoint files to implement and verify this feature."* | `fractalpus dispatch --help` (or `/swarm` at L3) |
| **Automatic Context & Shift Rotation** | Tracks token/turn budgets (`shift_budgets`), rotates stale shifts losslessly via `SHIFT_HANDOFF.md`/`.json`, and renders canonical Post-Compaction Prompts (**PCP 5x9**). | *"Check shift budgets and rotate to a fresh shift with a lossless handoff."* | `fractalpus pcp render` |
| **Living RSI & Hash-Sealed Receipts** | Closed-loop self-improvement (`fractalpus/rsi/`: `daemon.py`, `loop.py`, `autopr.py`, `immutable_rails.py`, `anomaly_and_synthesis.py`) with SHA-256 / HMAC-sealed holdout receipts (`fractalpus/holdout_gate.py`). | *"Check RSI status and verify holdout receipt hashes."* | `fractalpus doctor --json` |
| **MAX CUL v3 Visual QA & Offline Replay Lab** | Deterministic-first UI automation (`fractalpus/cul/`: `jev_vision_pyramid.py`, `visual_pr_gate.py`, `ab_diff_runner.py`, `counterfactual_harness.py`, `cdp_channel.py`), Web RAG scout/parser, and offline static `docs/cul/Fractalpus-CUL-Lab.html`. | *"Run the CUL visual QA / offline trace validator."* | `node docs/cul/check.mjs --self-test` |
| **GitHub Issues & Project v2 Coordination** | Syncs Epics, native Sub-Issues, `level:L0..L3` labels, and GitHub Project v2 status columns directly from the CLI. | *"Sync this epic and its sub-issues with the GitHub Project board."* | `fractalpus board sync` / `fractalpus project-sync` |
| **Cross-Family Peer Review (Strictly Opt-In)** | External `peer_sniper`, **Codex**, and **Claude Code** reviewers are disabled by default (`models.peer_sniper_enabled: false`, `peer_reviewers.codex.enabled: false`, `peer_reviewers.claude_code.enabled: false`) — zero silent external API calls. See [PEER-REVIEWERS.md](./PEER-REVIEWERS.md). | *"Only if explicitly opted in, run a cross-family peer review on this PR diff."* | `fractalpus review --cross-family` |
| **Jev System-1 Reflex Engine (Offline-Safe)** | Sub-second reflex layer (`jev_gates.py`, `jev_watch.py`) for fast-path triage, deliverable auditing, and effort routing. `JEV_API_KEY` is strictly optional with deterministic offline parity. See [JEV-SETUP.md](./JEV-SETUP.md). | *"Check if Jev System-1 is configured or running in offline mode."* | `fractalpus doctor --json` |
| **SmartScripts & Durable Inbox** | Discovers, validates, and runs compiled operational workflows (`fractalpus script`) and provides `org_bus` durable inbox persistence and watch recovery. | *"Show which capabilities and SmartScripts are live in this repo."* | `fractalpus capabilities --json` / `fractalpus script list` / `fractalpus bus status` |

---

## Planned Roadmap

Items below are tracked in [ROADMAP.md](./ROADMAP.md) and open GitHub milestones—they are **not** yet shipped as default-on v3.0.0 capabilities:

- **Autonomous Release Train & Merge Radar (`W23A` / `cul_merge_radar_verifier`)**: Fully automated multi-PR merge-train orchestration with counterfactual regression gating.
- **Multi-Human Co-Swarm (`W23E`)**: Zero-trust multi-operator coordination across shared swarm boards.
- **Closed-Loop Org Benchmark (`W25A`)**: Automated end-to-end organizational benchmarking across model tiers.

For full milestone details and issue links, see [ROADMAP.md](./ROADMAP.md).
