---
name: init-org
description: Initialize Fractalpus in any repository using read-only discovery, emergent intent grounding, and non-interactive autonomy and feature-toggle setup. (Fractalpus)
disable-slash-command: true
---

# init-org — Repository Setup

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run setup-and-heal`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Prefer the `setup` skill instead. Kept for hook and agent references.

Initialize Fractalpus in the current repository with a clean `git status`, an explicit autonomy profile, per-feature toggles, and safe local-only capture defaults. Behavior follows `docs/guide/EMERGENT-ONBOARDING.md`.

Fractalpus builds itself continuously with real tests and safety checks, and can work on any project you point it at. All local orchestration and deterministic tools run offline at `$0` with zero API keys required. Hosted `jev-1.16.0` and OpenRouter routing are optional paid or keyed enhancements.

## Install Check & Harness Awareness

1. Check install state first:
   ```bash
   fractalpus --version
   ```
2. If not installed yet, install exclusively from **GitHub Releases** (`https://github.com/josh-p-dev/Fractalpus/releases/latest`) for the user's OS (Windows, macOS, or Linux). Do not direct users to clone the source repository or install from bare PyPI.
3. Adapt naturally to the active coding harness (Antigravity, Claude Code, Codex, Cursor, Windsurf, or Gemini CLI) — emit plain CLI commands outside Antigravity rather than harness-internal link syntax.

## Emergent Discovery & Consent Rules

- **Read-only discovery first:** Inspect the repo stack, git state, existing `.ops/fractalpus.json`, and prior agent rule files before asking anything.
- **Minimal questions:** Ask at most one meaningful question when genuine ambiguity materially affects what gets written. Prefer reversible defaults derived from repo evidence and state them explicitly.
- **Keep permissions independent:**
  - `autonomy != spend` (enabling local autonomy does not authorize billable API usage)
  - `expertise != complexity` (do not assume technical skill means wanting extra toggles)
  - `brevity != inexperience` (short prompts still deserve direct, substantive answers)
  - `available integrations != permission to enable` (detecting a CLI or key never authorizes enabling it silently)
- **Explicit scoped approval:** Before writing files or modifying config, state the exact `fractalpus init` command, scope, affected files, and consequences, and wait for approval.

## Non-Interactive Initialization (`fractalpus init`)

Agents run in non-TTY shells — **never** run `--interactive` commands. Pass explicit choices directly:

```bash
# Default "balanced" profile (non-interactive)
fractalpus init --autonomy balanced --yes --auto

# Example with explicit profile and feature toggles
fractalpus init --autonomy high --yes --auto --autopilot --no-auto-upgrade --ghost-hands --adhoc-mode advisory
```

### Autonomy Profiles (`--autonomy`)

| Profile | Gear | Parallelism | Autopilot | Auto-Upgrade | Release Train | Ghost Hands | Adhoc Mode |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `careful` | `cruise` | conservative (`2` slots) | OFF | OFF | OFF | OFF | `off` |
| `balanced` *(default)* | `high` | `unlimited` | OFF | OFF | OFF | ON | `advisory` |
| `high` | `high` | `unlimited` | ON | OFF | OFF | ON | `advisory` |
| `ultra-aggro` | `overdrive` | `unlimited` | ON | ON | ON | ON | `off` |

### Individual Toggle & Parallelism Flags

- `--autopilot` / `--no-autopilot` — Background rescue, merge, and CI automation.
- `--auto-upgrade` / `--no-auto-upgrade` — Background Fractalpus release upgrades (off by default on downstream repos).
- `--release-train` / `--no-release-train` — Continuous micro-releases.
- `--ghost-hands` / `--no-ghost-hands` — Browser and desktop automation (`ghost_hands.enabled`).
- `--adhoc-mode {off,advisory,enforce}` — Controls adhoc script interception.
- `--airgap` — Configures airgap privacy mode and repo-isolated `.ops/` paths.
- `--auto` — Profiles the project stack and tailors project defaults.
- `--codex-hooks` — Also installs `.codex/hooks.json` and `.codex/run_hook.py`.
- `--enable-claude-sniper` — Explicitly opt in to headless `claude -p` cross-family PR review when local `claude` CLI is detected (never enabled silently; zero API calls when disabled). Inspect with `fractalpus peer-review explain` or enable later with `fractalpus peer-review enable claude-code`. Optional parallel disjoint builders: `fractalpus claude-pool`.
- Parallelism flags: `--max-parallel-l1`, `--max-parallel-l2-per-l1`, `--max-workers-per-l2`, `--max-parallel-l3-per-l2`, `--max-subagents-per-l3`, `--default-max-l2-per-l1`.

`balanced`, `high`, and `ultra-aggro` default to `unlimited` (`null`), bounded by disjoint file ownership and real system backpressure; `careful` sets conservative slots (`2`).

## What Setup Creates

1. **Clean `git status`:** Excludes `.ops/` and local capture patterns via `.git/info/exclude` without modifying `.gitignore`.
2. **Project Overlay (`.ops/fractalpus.json`):** Stores repo overrides (`models.*`, `gears.*`, `topology.*`, `ghost_hands`, and `safety_rails`).
3. **Minimal `AGENTS.md`:** Points agents to `.ops/fractalpus.json` without duplicating rule text or deleting existing safety rules.
4. **Live Playbook & State:** Generates `.ops/CAPABILITY_PLAYBOOK.md`, `.ops/MISSION.json`, and `.ops/CURRENT.md`.
5. **Living Issue Contract (DRY pointer):** Points to `.github/ISSUE_TEMPLATE/` living forms and the 4 `living-issue-*` SmartScripts (`living-issue-author`, `living-issue-auditor`, `living-issue-memory-sync`, `living-issue-context-packer`) rather than copying templates or rubrics into repo rules.

## Privacy & Verification

When Ghost Hands is enabled, browser and desktop automation pause automatically for logins, MFA, CAPTCHAs, payments, or destructive actions. Screenshots and recordings stay local and excluded from git (`.ops/`, `.ops/captures/`, `*.ghost-hands-capture.png`, `*.ghost-hands-capture.mp4`).

Inspect, update, or verify settings anytime:

```bash
fractalpus config
fractalpus preset balanced
fractalpus models set --l0 <model> --l1 <model> --l2 <model> --l3 <model> --l3-subagent <model> --worker <model>
fractalpus status
fractalpus doctor --fix
```
