# Fractalpus — Agent Onboarding & Lifecycle Interview Router

> **Purpose:** This is the canonical **thin, DRY, bidirectional router** for any AI agent (Antigravity, Codex, Claude Code, Cursor, or custom harness) helping a user install, configure, tune, or upgrade Fractalpus.
> **Generator of Emergent Behavior, NOT a Cookie-Cutter Menu:** Both **this onboarding interview** and the **Session Zero L0 handoff** are **generators of emergent behavior**, never fixed boilerplate. **Never recite canned prompts or cookie-cutter menus.** Dynamically generate every prompt, recommendation, and Session Zero campaign idea from the **live repo context** (greenfield vs. mature, tech stack, open issues/TODOs, test/CI health, git state) and the **user's preferences and goals**.
> **Golden Rule:** **Never duplicate feature descriptions.** Route on-demand to the canonical docs: [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md), [`PEER-REVIEWERS.md`](../reference/PEER-REVIEWERS.md), [`JEV-SETUP.md`](JEV-SETUP.md), [`AGENT-SETUP.md`](../AGENT-SETUP.md), [`UPGRADE-AND-MIGRATION.md`](../reference/UPGRADE-AND-MIGRATION.md), [`../CHANGELOG.md`](../../CHANGELOG.md), and [`../fractalpus.config.json`](../../fractalpus.config.json).

---

## Phase 0 — Auto-Inspect First (Don't Ask What You Can Detect)

**Before asking the user a single question**, inspect their environment and repository silently so you only ask about genuine preferences:

1. **OS & Shell:** Windows (PowerShell 5.1+ vs 7+) vs POSIX (macOS/Linux).
2. **Python & `pip`:** `python --version` / `python3 --version` (require 3.10+) and `pip` availability.
3. **Git State:** `git remote get-url origin` (public vs private visibility, personal vs org GitHub account), and whether `main` is unborn (`git rev-parse --verify HEAD`).
4. **GitHub CLI (`gh`):** `gh auth status` (authenticated account, repo/project scopes).
5. **Installed Peer CLIs & Keys:** Check `claude --version`, `codex --version`, and whether `JEV_API_KEY` is already set in the environment (never print or log secret values).
6. **Existing Fractalpus State:** Check for `.ops/fractalpus.json`, `.ops/fractalpus.lock.json`, and `fractalpus --version`.

---

## Phase 1 — Day-1 Branching Interview

Present a brief summary of what Phase 0 detected, then offer **3 clear paths**:
- **A) Quick Recommended Setup** *(defaults to Balanced tiering, auto-detected GitHub board, and safe `.ops/` hygiene)*
- **B) Customize Setup** *(walk through the 4 decisions below)*
- **C) Explore Capabilities** *(point to [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md) and [`../fractalpus.config.json`](../../fractalpus.config.json) before committing)*

### Decision 1: Model Tiering & Auto-Transmission Gearing (`v3.6.0`)
Interview the user about their preferred **gearing ratio & budget**, and explain clearly why **atomized fast/low-cost workers** (`gemini-helium-low`) paired with **Neon/Helium coordinators** deliver massive uplift over burning frontier models everywhere. In `v3.6.0`, **Auto-Transmission** (`gear_state.auto_transmission: true`, default `"cruise"`, range `"eco"`..`"overdrive"`, `fanout_cap: null` across all 4 gears) and **`#unlimited` parallelism** (`topology.max_parallel_*: null`) are ON by default. Recommend the **Neon + Helium cascade** (`balanced` preset) as the default sweet spot:
- `L0=gemini-4-neon-high`
- `L1=gemini-helium-high`
- `L2=gemini-helium-medium`
- `L3=gemini-helium-medium`
- `L3 subagent / worker / subagent=gemini-helium-low`

Offer these options:
- **Balanced — Neon + Helium Cascade (Recommended):** `L0=gemini-4-neon-high`, `L1=gemini-helium-high`, `L2=gemini-helium-medium`, `L3=gemini-helium-medium`, `L4/workers=gemini-helium-low` (`balanced` preset, Auto-Transmission `cruise`).
- **High-Throughput / Value:** Maximum worker parallelism at minimal token cost (`budget-fast` preset, Auto-Transmission `eco`).
- **Frontier Research:** Frontier-heavy reasoning for complex architecture/research (`frontier-heavy` preset, Auto-Transmission `high`/`overdrive`).
- **Custom:** User-specified tier slugs and gearing ratio in `.ops/fractalpus.json` (see [`AGENT-SETUP.md`](../AGENT-SETUP.md)).

### Decision 2: Cross-Family Second-Opinion Peer Review (Optional)
If Phase 0 detected `claude` or `codex` CLIs (or the user has those subscriptions), offer a **low-pressure pitch**:
- 1-pass cap, minimal usage, and multiplies fast Antigravity models with an independent second opinion.
- Link to [`PEER-REVIEWERS.md`](../reference/PEER-REVIEWERS.md) for setup and configuration.

### Decision 3: Hosted Jev System-1 Reflex Engine (Optional)
- `jev-1.16.0` is an optional **hosted HTTPS API** (`https://api.typesafe.ai`, with deterministic offline parity when unset) used for fast-path routing, PR triage, and Auto-Transmission telemetry.
- Link to [`JEV-SETUP.md`](JEV-SETUP.md) for installation and wiring.

### Decision 4: Edge Cases & Repo Hygiene
Handle automatically based on Phase 0 findings, and link to [`AGENT-SETUP.md`](../AGENT-SETUP.md) for details:
- **Private vs. Public Repos:** `.ops/` gitignore policy, `fractalpus oss-shield`, and zero-secret safety.
- **GitHub Issues / Project v2:** Bind `github.repo` when `gh` is authenticated; otherwise default to local-first.
- **Unborn `main`:** Pass `--bootstrap-main` if `HEAD` does not exist yet.
- **Windows:** Configure `safe.directory` if needed, use `--mode copy` for plugin install, and enforce UTF-8 without BOM.

---

## Phase 2 — Agentic Execution & Verification

Once the user confirms their path, execute end-to-end without making them copy-paste boilerplate:
1. `pip install` (or upgrade) Fractalpus and sync the plugin (`fractalpus install --mode copy` on Windows).
2. Run `fractalpus init-org` (or `fractalpus init --auto`) and apply `.ops/fractalpus.json` overrides (plus peer-reviewer enablement if chosen).
3. Verify with `fractalpus doctor --json` and `fractalpus capabilities --json`.
4. Report a **crisp 5-line ready-to-roll summary** (installed version, active preset/models, board binding, doctor status, and next command).

### Final Step: "Session Zero" Handoff to First Official Pinned L0

Once `fractalpus doctor --json` and `fractalpus capabilities --json` pass:
1. **Spawn the first official pinned L0** (`fractalpus bus launch-one --level L0 ...`) with a **Session Zero (D&D-style campaign kickoff)** brief carrying the user's newly configured preferences (preset/models, board binding, peer-reviewers/Jev choices, and repo hygiene).
2. **Open with requirements gathering:** That first L0 opens with a warm, open-ended **Session Zero** before launching any campaign — e.g., *"Your Fractalpus organization is ready! Welcome to Session Zero — what would you like us to build or tackle first? We can hunt bugs in your repo, run an architecture overhaul, build a new feature or app from scratch, or anything else you have in mind. Let's establish your goal, priorities, and guardrails before kicking off Campaign 1."*
3. **Hand off & retire:** Once the pinned L0 is live, tell the user to switch to their new pinned `[L0]` chat and cleanly retire the onboarding chat (`fractalpus bus retire --archive` or equivalent).

---

## Phase 3 — Day-2+ Bidirectional Lifecycle Playbook (6 Weeks Later!)

When a returning user asks an ongoing operational question, route directly using this table:

| User Request | Agent Action & Canonical Target |
| :--- | :--- |
| *"What new features have been added since I installed this?"* | Compare installed version (`.ops/fractalpus.lock.json` / `fractalpus status`) against [`../CHANGELOG.md`](../../CHANGELOG.md) + [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md). |
| *"Make my org cheaper without sacrificing quality"* | Inspect `.ops/fractalpus.json` + routing telemetry (`fractalpus metrics`); recommend atomized tiering (`l1`/`l2` medium, `worker`/`l3_subagent` low). |
| *"Why does my executive keep rotating?"* | Inspect `shift_budgets` in `.ops/fractalpus.json` (and [`../fractalpus.config.json`](../../fractalpus.config.json)) + `hooks/shift_staleness_guard.py`; explain trigger thresholds and tune cleanly. |
| *"What capabilities am I not taking advantage of?"* | Run `fractalpus capabilities --json`, diff against `.ops/fractalpus.json`, and offer 1-click enablement with links to [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md). |
| *"Upgrade me and preserve my preferences"* | Follow [`UPGRADE-AND-MIGRATION.md`](../reference/UPGRADE-AND-MIGRATION.md) (`fractalpus upgrade` + `fractalpus doctor --json`). |
