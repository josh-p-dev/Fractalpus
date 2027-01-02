---
name: init-org
description: Set up Fractalpus in any repository with a quick repo-grounded 3-question. Interview and non-interactive initialization for autonomy profiles and per-feature toggles. (Fractalpus)
disable-slash-command: true
---

# init-org — Repository Setup

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run setup-and-heal`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Prefer the `setup` skill instead. Kept for hook and agent references.

Initialize Fractalpus in the current repository with a clean `git status`, a chosen autonomy profile, per-feature toggles, and safe local-only capture defaults.

**Why Fractalpus stands out (for beginners & power users):** It builds itself continuously with real tests and safety checks, and can build any project you point it at. Beginners can start in plain English offline at `$0` with zero API keys; power users can enable parallel workstreams, background automation, and optional cloud routing.

**Works out of the box at `$0`:** All local orchestration and deterministic tools run with zero API keys required. If you want optional hosted vision or extra model routing later, you can run `fractalpus keys status` or open [setup](slashCommand;setup) anytime.

## 0. If Fractalpus Isn't Installed Yet (Any Agent Harness)

1. Check install state first:
   ```bash
   fractalpus --version
   ```
2. If not installed yet, install from **GitHub Releases** (`https://github.com/josh-p-dev/Fractalpus/releases/latest`) for your OS (Windows, macOS, or Linux). **Never** tell users to run `git clone` and **never** use broken PyPI install commands for Fractalpus.
3. Adapt cleanly to your host coding harness (Antigravity, Claude Code, Codex, Cursor, Windsurf, or Gemini CLI) and walk through setup interactively **with** the user in warm, plain English — no dense internal jargon.
4. Once installed, run `fractalpus start` for a friendly, offline `$0` readiness tour.

## 1. Quick Repo Check & 3-Question Interview

Inspect the repository's live stack (Python, Rust, TypeScript, Godot, etc.), git state, and any existing `.ops/fractalpus.json` or prior agent rule files first.

Then ask **one** crisp, repo-grounded 3-question `ask_question` interview (skip any question the user already answered in their prompt):

1. **Autonomy Profile:** Pick `balanced` *(recommended default)*, `careful` *(conservative 2-slot parallelism)*, `high` *(adds background autopilot)*, or `ultra-aggro` *(full overdrive)*.
2. **Feature Toggles:** Confirm repo-relevant toggles — for example, browser/desktop automation (`ghost-hands`), background autopilot, or airgap privacy mode.
3. **Repo Extras:** Confirm whether to auto-profile the detected stack (`--auto`), install Codex hooks (`--codex-hooks`), or apply custom parallelism limits.

> *Agent execution:* Ground and render this interview with `fractalpus.skill_prefs.emergent_interview` (`inspect_project_context` -> `generate_emergent_interview` -> `render_ask_question_payload` -> `build_parameterized_execution_spec` via `ask_question`).

## 2. Run Non-Interactive Setup Immediately

Agents run in non-TTY shells — **never** run `--interactive` commands. Pass the user's choices directly to `fractalpus init`:

```bash
# Default "balanced" profile (non-interactive)
fractalpus init --autonomy balanced --yes --auto

# Example with explicit profile + feature toggles
fractalpus init --autonomy high --yes --auto --autopilot --no-auto-upgrade --ghost-hands --adhoc-mode advisory
```

### Autonomy Profiles (`--autonomy`)

| Profile | Gear | Parallelism | Autopilot | Auto-Upgrade | Release Train | Ghost Hands | Adhoc Mode |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `careful` | `cruise` | conservative (`2` slots) | OFF | OFF | OFF | OFF | `off` |
| `balanced` *(default)* | `high` | `unlimited` | OFF | OFF | OFF | ON | `advisory` |
| `high` | `high` | `unlimited` | ON | OFF | OFF | ON | `advisory` |
| `ultra-aggro` | `overdrive` | `unlimited` | ON | ON | ON | ON | `off` |

### Individual Toggle Flags

- `--autopilot` / `--no-autopilot` — Background rescue, merge, and CI automation.
- `--auto-upgrade` / `--no-auto-upgrade` — Background Fractalpus release upgrades (off by default on downstream repos).
- `--release-train` / `--no-release-train` — Continuous micro-releases.
- `--ghost-hands` / `--no-ghost-hands` — Browser and desktop automation (`ghost_hands.enabled`).
- `--adhoc-mode {off,advisory,enforce}` — Controls adhoc script interception.
- `--airgap` — Configures airgap privacy mode and repo-isolated `.ops/` paths.
- `--auto` — Profiles your project stack and tailors project defaults.
- `--codex-hooks` — Also installs `.codex/hooks.json` and `.codex/run_hook.py`.
- `--enable-claude-sniper` — Explicitly opt in to the `(Recommended)` headless `claude -p` cross-family PR reviewer when local `claude` CLI is detected (never enabled silently; zero API calls when disabled). Check details anytime with `fractalpus peer-review explain` or enable later with `fractalpus peer-review enable claude-code`. Optional parallel disjoint builders: `fractalpus claude-pool`.

## 3. What Setup Creates

1. **Clean `git status`:** Excludes `.ops/` and local capture patterns via `.git/info/exclude` without cluttering `.gitignore`.
2. **Project Overlay (`.ops/fractalpus.json`):** Stores only your repo overrides (`models.*`, `gears.*`, `topology.*`, `ghost_hands`, and `safety_rails`).
3. **Minimal `AGENTS.md`:** Points agents to `.ops/fractalpus.json` without duplicating rule text or deleting existing safety rules.
4. **Live Playbook & State:** Generates `.ops/CAPABILITY_PLAYBOOK.md`, `.ops/MISSION.json`, and `.ops/CURRENT.md`.
5. **Living Issue Contract (DRY pointer):** Reference `.github/ISSUE_TEMPLATE/` living forms and the 4 `living-issue-*` SmartScripts (`living-issue-author`, `living-issue-auditor`, `living-issue-memory-sync`, `living-issue-context-packer`) instead of copying YAML templates or rubric prose into repo rules.

Inspect or update settings anytime:

```bash
fractalpus config
fractalpus preset balanced
fractalpus models set --l0 <model> --l1 <model> --l2 <model> --l3 <model> --l3-subagent <model> --worker <model>
```

## 4. Parallelism & Privacy Defaults

- **Parallelism:** `balanced`, `high`, and `ultra-aggro` default to `unlimited` (`null`) — bounded only by disjoint file ownership and real system backpressure. `careful` sets conservative slots (`2`). You can also pass explicit caps via CLI flags (`--max-parallel-l1`, `--max-parallel-l2-per-l1`, `--max-workers-per-l2`, `--max-parallel-l3-per-l2`, `--max-subagents-per-l3`, `--default-max-l2-per-l1`).
- **Ghost Hands Privacy:** When enabled, browser and desktop automation run autonomously for safe observation and testing, while pausing automatically for logins, MFA, CAPTCHAs, payments, or destructive actions. Screenshots and recordings stay local and excluded from git (`.ops/`, `.ops/captures/`, `*.ghost-hands-capture.png`, `*.ghost-hands-capture.mp4`).

## 5. Verify Setup

Run a quick health check after initialization:

```bash
fractalpus status
fractalpus doctor --fix
```

*(Hosted Jev `jev-1.16.0` is an optional paid API; all local deterministic tools run offline at `$0`.)*

## 1-Tap Contextual Handoffs (Harness-Adaptive)

Offer only the next steps relevant to the initialized repository. In Antigravity you can share clickable links below; in Claude Code, Codex, Cursor, Windsurf, Gemini CLI, or a terminal, share the matching plain CLI command instead:
- [fractalpus](slashCommand;fractalpus) — Launch a dedicated pinned `[L0]` project lead now that the repo is initialized.
- [setup](slashCommand;setup) — Optional: configure OpenRouter and hosted Jev (`jev-1.16.0`) API keys echo-free (`fractalpus keys status`).
- [plan](slashCommand;plan) — Recover original project goals from local prompt history if this is a brownfield repo.
- [exorcise](slashCommand;exorcise) — Audit prior agent rules (`CLAUDE.md`, `.cursorrules`, `GEMINI.md`) and dead scaffolding before large refactors.
- [swarm-status](slashCommand;swarm-status) — Inspect live repository, `.ops/` state, and health checks (`fractalpus status`).
- [guide](slashCommand;guide) — Explore all available Fractalpus skills and workflows.
