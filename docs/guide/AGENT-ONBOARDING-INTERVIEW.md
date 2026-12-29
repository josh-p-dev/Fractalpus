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
5. **Installed Peer CLIs & Intelligence Keys:** Check `claude --version`, `codex --version`, and run `fractalpus keys status` to inspect BOTH `OPENROUTER_API_KEY` and `JEV_API_KEY` (boolean/source status only — never print or log secret values).
6. **Stack Profile & Live Organism State:** Run `<3s` repo profiling (`fractalpus stack-profile --summary`), `fractalpus status`, and `fractalpus doctor --json` (plus check `.ops/fractalpus.json`, `.ops/fractalpus.lock.json`, and `fractalpus --version`).

---

## `v5.0.0+` Sovereign Yin-Yang Native-First Defaults (Orient Briefly, Don't Lecture)

- **Native Blood S0 Hooks (`<5ms`):** `fractalpus-native` executes lifecycle hooks directly in native Blood (`<5ms` hot path, zero third-party deps).
- **4-System Yin-Yang Intelligence Stack:** Unites `Blood S0` (deterministic `<5ms` substrate) + `Jev S1` (`jev-1.16.0` hosted reflex) + `Embedded DeepSeek S2` (`deepseek/deepseek-v4.1-flash-1214` via OpenRouter) + `Frontier L0–L4 Swarm` (coordinated multi-agent execution).
- **Push-First Comms v2:** Zero per-agent `bus watch` polling — children push via `send_message` / `fractalpus bus send` (`@l0`, `@cos`, `@parent`, `#pr-ready`), backed by durable `.ops/bus_inbox/` and ONE singleton `autopilot` heartbeat watchdog.
- **Ghost Hands `Ghost Hands v4` Default-ON + Hard Privacy Rail:** Tier-A runs autonomous isolated browser/desktop actuation; Tier-B auto-pauses for explicit human confirmation on payments, external posts/messages, destructive actions, or login/MFA/CAPTCHA walls; real captures stay strictly local outside git.
- **Living 23-Tool MCP Server & Day-0 `C5` Arrival Tablets:** Exposes `octopus_brain`, `wave_compile`, `octopus_quality`, `epistemic_tablets`, and `astra_sniper` across harnesses.
- **Unified Living CLI:** 15 crisp domain verbs (`fractalpus --help`: `init`, `status`, `doctor`, `bus`, `board`, `ship`, `hands`, `memory`, `evolve`, `autopilot`, `config`, `eval`, `architect`, `exorcise`, `upgrade`) plus `--all` for backward-compatible legacy commands.

---

## Phase 1 — Day-1 Branching Interview

Present a brief summary of what Phase 0 detected, then offer **3 clear paths**:
- **A) Quick Recommended Setup** *(defaults to flagship `L0 = Orchestrator · Carbon High` tiering, `[HIGHLY RECOMMENDED]` Yin-Yang keys, auto-detected GitHub board, and safe `.ops/` hygiene)*
- **B) Customize Setup** *(walk through the 4 decisions below)*
- **C) Explore Capabilities** *(point to [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md) and [`../fractalpus.config.json`](../../fractalpus.config.json) before committing)*

### Decision 1: Flagship Model Tiering & Auto-Transmission (`fractalpus config`)
Interview the user about their preferred **gearing ratio & budget**, and explain clearly how Fractalpus pairs the flagship **`L0 = Gemini Neon (XHigh)`** (`gemini-4-neon-xhigh` / `Orchestrator (Neon)`) executive tier with high-throughput Neon/Helium workers. **`#unlimited` parallelism** (`topology.max_parallel_*: null` across all tiers), `sniper_max_files: 20`, and **Auto-Transmission** (`gear_state.auto_transmission: true`, default `"cruise"`, range `"eco"`..`"overdrive"`) are ON by default and configured via `fractalpus config models|gear|preset`:
- `L0 = gemini-4-neon-xhigh` (`Gemini Neon (XHigh)` — recommended flagship executive orchestrator)
- `L1 = gemini-4-neon-high`
- `L2 = gemini-4-neon-medium`
- `L3 = gemini-helium-high`
- `L3 subagent / worker / subagent = gemini-helium-medium`

Offer these options:
- **Flagship Default (Recommended — Rev 80 Helium-First Lean `cruise`):** `L0=gemini-4-neon-xhigh` (`Gemini Neon (XHigh)`), `L1=gemini-helium-high` (ceiling `gemini-4-neon-high`), `L2=gemini-helium-medium` (ceiling `gemini-4-neon-medium`), `L3=gemini-helium-medium` (ceiling `gemini-4-neon-low`), `L3 subagent / worker / subagent=gemini-helium-low` (ceiling `gemini-helium-medium`), Auto-Transmission `cruise`, `#unlimited` parallelism, `sniper_max_files: 20`.
- **High-Throughput / Value:** Maximum worker parallelism at lower token cost (`fractalpus config gear eco` or `fractalpus config preset`).
- **Overdrive / Frontier Research:** Frontier-heavy reasoning for complex architecture/research (`fractalpus config gear high` / `overdrive`).
- **Custom:** User-specified tier slugs and gearing ratio via `fractalpus config models` / `.ops/fractalpus.json` (see [`AGENT-SETUP.md`](../AGENT-SETUP.md)).

### Decision 2: 4-System Yin-Yang Intelligence Keys — `[HIGHLY RECOMMENDED]`
Present **OpenRouter (`deepseek/deepseek-v4.1-flash-1214`) + Jev (`jev-1.16.0`)** together as a first-class **`[HIGHLY RECOMMENDED]`** onboarding step right after Model Tiering:

```bash
fractalpus keys set --both --prompt --whitelist-recommended --verify-live
```

- **Cross-OS Echo-Free Safety:** Uses Python's `getpass.getpass()`, so macOS `zsh`, Linux `bash`, and Windows `PowerShell` users never hit shell `read -s` syntax differences or echo secrets into chat/history.
- **Automatic Orchestration:** Once configured, **Fractalpus automatically decides where, when, and how to invoke them** across hooks, SmartScripts, Auto-Composer, 1,000-mind Squads (`HyperSquadRunner`), log compaction, routing, and sleep distillation.
- **Offline Fail-Open:** If skipped or offline, Fractalpus degrades cleanly with **zero-crash offline fail-open fallback** to deterministic local heuristics.
- **Hosted-Jev Honesty:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`, strictly optional); only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local. See [`JEV-SETUP.md`](JEV-SETUP.md) for precedence, 59-provider auto-routing, and verification details.

### Decision 3: Cross-Family Second-Opinion Peer Review (Optional)
If Phase 0 detected `claude` or `codex` CLIs (or the user has those subscriptions), offer a **low-pressure pitch**:
- 1-pass cap, minimal usage, and multiplies fast Antigravity models with an independent second opinion.
- Link to [`PEER-REVIEWERS.md`](../reference/PEER-REVIEWERS.md) for setup and configuration.

### Decision 4: Edge Cases & Repo Hygiene
Handle automatically based on Phase 0 findings, and link to [`AGENT-SETUP.md`](../AGENT-SETUP.md) for details:
- **Private vs. Public Repos:** `.ops/`, `.ops/*key*`, and `.ops/.*key*` gitignore protection, `fractalpus oss-shield`, and zero-secret safety.
- **GitHub Issues / Project v2:** Bind `github.repo` when `gh` is authenticated; otherwise default to local-first.
- **Unborn `main`:** Pass `--bootstrap-main` if `HEAD` does not exist yet.
- **Windows:** Configure `safe.directory` if needed, use `--mode copy` for plugin install, and enforce UTF-8 without BOM.

---

## How Downstream Agents Use Fractalpus's Full Power

1. **4-System Yin-Yang Stack:** Combine `Blood S0` (`<5ms` `fractalpus-native`), `Jev S1` (`jev-1.16.0` 3-outcome `act/escalate/hold` Legible Net & `fractalpus jev-craft`), `Embedded DeepSeek S2` (`deepseek/deepseek-v4.1-flash-1214` via `fractalpus intel`, SmartScripts `embedded_s2`, `fractalpus compose` Auto-Composer, and `HyperSquadRunner` 100–1,000 parallel micro-minds), and `Frontier L0–L4 Swarm` (`fractalpus bus launch --manifest` & 1-hop `fractalpus bus launch-sniper`).
2. **Ghost Hands (`Ghost Hands v4`):** Run `fractalpus hands` / `fractalpus hands` (`multitab`, `web-rag`, isolated desktop/browser actuation; Tier-A autonomous, Tier-B human confirm, captures gitignored).
3. **Living 23-Tool MCP Server & Day-0 `C5` Arrival Tablets:** Expose `octopus_brain`, `wave_compile`, `octopus_quality`, `epistemic_tablets`, and `astra_sniper` to any MCP-compatible harness.
4. **Shift-Left Quality, Speculative Coding Races & Media:** Use `fractalpus verify-falsify`, `fractalpus bon-mav race`, `fractalpus humanizer` (investigative zero-slop narrative), and `fractalpus podcast` (dual-voice zero-slop EBU R128 Kokoro audio).

---

## Phase 2 — Agentic Execution & Verification

Once the user confirms their path, execute end-to-end without making them copy-paste boilerplate:
1. `pip install` (or upgrade) Fractalpus and sync the plugin (`fractalpus install --mode copy` on Windows).
2. Run `fractalpus init --auto` and apply any `fractalpus config models|gear|preset` or `.ops/fractalpus.json` overrides (plus peer-reviewer enablement if chosen).
3. Verify and self-heal with `fractalpus doctor --fix`, `fractalpus doctor --json`, and `fractalpus capabilities --verify-live`.
4. Report a **crisp 5-line ready-to-roll summary** (installed version, active preset/models, board binding, doctor status, and next command).

### Final Step: "Session Zero" Handoff to First Official Pinned L0

Once `fractalpus doctor --json` and `fractalpus capabilities --verify-live` pass:
1. **Spawn the first official pinned L0** (`fractalpus bus launch-one --level L0 ...`) with a **Session Zero (D&D-style campaign kickoff)** brief carrying the user's newly configured preferences (preset/models, board binding, peer-reviewers/Jev choices, and repo hygiene).
2. **Open with requirements gathering:** That first L0 opens with a warm, open-ended **Session Zero** before launching any campaign — e.g., *"Your Fractalpus organization is ready! Welcome to Session Zero — what would you like us to build or tackle first? We can hunt bugs in your repo, run an architecture overhaul, build a new feature or app from scratch, or anything else you have in mind. Let's establish your goal, priorities, and guardrails before kicking off Campaign 1."*
3. **Hand off & retire:** Once the pinned L0 is live, tell the user to switch to their new pinned `[L0]` chat and cleanly retire the onboarding chat (`fractalpus bus retire --archive` or equivalent).

---

## Phase 3 — Day-2+ Bidirectional Lifecycle Playbook (6 Weeks Later!)

When a returning user asks an ongoing operational question, route directly using this table:

| User Request | Agent Action & Canonical Target |
| :--- | :--- |
| *"What new features have been added since I installed this?"* | Compare installed version (`.ops/fractalpus.lock.json` / `fractalpus status`) against [`../CHANGELOG.md`](../../CHANGELOG.md) + [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md). |
| *"Tune my models, gear, or spend without sacrificing quality"* | Inspect `.ops/fractalpus.json` + routing telemetry (`fractalpus status` / `fractalpus config models\|gear\|preset`); adjust gear (`eco`..`overdrive`) or tier slugs cleanly. |
| *"Refresh my repo stack profile or pre-PR checks"* | Run `fractalpus stack-profile --summary` (or `--pre-pr-plan`) to re-detect languages, frameworks, and verification commands. |
| *"Why does my executive keep rotating?"* | Inspect `shift_budgets` in `.ops/fractalpus.json` (and [`../fractalpus.config.json`](../../fractalpus.config.json)) + `hooks/shift_staleness_guard.py`; explain trigger thresholds and tune cleanly. |
| *"What capabilities am I not taking advantage of?"* | Run `fractalpus capabilities --verify-live`, diff against `.ops/fractalpus.json`, and offer 1-click enablement with links to [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md). |
| *"Upgrade me and preserve my preferences"* | Follow [`UPGRADE-AND-MIGRATION.md`](../reference/UPGRADE-AND-MIGRATION.md) (`fractalpus upgrade --from-github` + `fractalpus doctor --fix`). |
