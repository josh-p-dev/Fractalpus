# Fractalpus Capabilities & Roadmap (v2.15.0)

> **Single Source of Truth** for what is **Live Today in v2.15.0** versus what is **Planned on the Roadmap**.

---

## Live Today (v2.15.0)

| Capability | What It Does & Why It's Powerful | Just Tell Your Agent... | Exact Command |
| :--- | :--- | :--- | :--- |
| **Parallel Specialist Agents** | Dispatches hierarchical **L0 -> L1 -> L2 -> L3 -> `/swarm`** atomic workers with strictly disjoint file ownership and isolated git worktrees. Prevents merge conflicts and context pollution while scaling throughput. | *"Spin up a swarm of specialist workers on disjoint files to implement and verify this feature."* | `fractalpus dispatch --help` (or `/swarm` in ChatGPT Desktop) |
| **Automatic Context & Shift Rotation** | Tracks token/turn budgets (`shift_budgets`), rotates stale shifts losslessly via `SHIFT_HANDOFF.md`/`.json`, and renders canonical Post-Compaction Prompts (**PCP 5x9**) so long-running missions never lose state. | *"Check shift budgets and rotate to a fresh shift with a lossless handoff."* | `fractalpus pcp render` |
| **GitHub Issues & Project v2 Coordination** | Syncs Epics, native Sub-Issues, `level:L0..L3` labels, and GitHub Project v2 status columns directly from the CLI. Keeps the board as the live source of truth. | *"Sync this epic and its sub-issues with the GitHub Project board."* | `fractalpus board sync` / `fractalpus project-sync` |
| **Cross-Family Peer Review** | Runs independent challenger/reviewer passes using **Claude Code** and **Codex** alongside Gemini models (see [PEER-REVIEWERS.md](./PEER-REVIEWERS.md), `#1480` parity). Catches blind spots before merge. | *"Run a cross-family peer review on this PR diff before we merge."* | `fractalpus review --cross-family` |
| **Jev System-1 Reflex Engine** | Sub-second Gemini-powered reflex layer (`jev_gates.py`, `jev_watch.py`) for fast-path triage, deliverable auditing, effort routing, and PostToolUse tile filtering. See [JEV-SETUP.md](./JEV-SETUP.md). | *"Enable Jev System-1 gates and verify my Gemini API key."* | `fractalpus doctor --json` |
| **SmartScripts & 8-State Capability Discovery** | Discovers, validates, and runs compiled operational workflows (`fractalpus script`) and reports exact 8-state capability readiness across your environment. | *"Show which capabilities and SmartScripts are live in this repo."* | `fractalpus capabilities --json` / `fractalpus discover` / `fractalpus script list` |
| **Durable Inbox & Watch Recovery** | Provides `org_bus` terminal-state semantics, durable message inbox persistence, and automatic watch recovery so no agent handoff or background task notification is ever dropped. | *"Check the durable org bus inbox and recover any stalled watches."* | `fractalpus bus status` |
| **Clean-Room Acceptance** | Verifies installation health, hook wiring, and dual-mode behavioral clean-room acceptance tests before shipping. | *"Run clean-room doctor checks to verify everything is wired."* | `fractalpus doctor --json` |

---

## Planned Roadmap

Items below are tracked in [ROADMAP.md](./ROADMAP.md) and open GitHub milestones—they are **not** yet shipped as default-on v2.15.0 capabilities:

- **Autonomous Release Train & Merge Radar (`W23A` / `cul_merge_radar_verifier`)**: Fully automated multi-PR merge-train orchestration with counterfactual regression gating.
- **Multi-Human Co-Swarm (`W23E`)**: Zero-trust multi-operator coordination across shared swarm boards.
- **Polyglot Cockpit v2 (`W23B`)**: Real-time web/desktop telemetry cockpit for cross-repo fleet observability.
- **Closed-Loop Org Benchmark (`W25A`)**: Automated end-to-end organizational benchmarking across model tiers.

For full milestone details and issue links, see [ROADMAP.md](./ROADMAP.md).
