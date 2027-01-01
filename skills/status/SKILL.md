---
name: status
description: Check overall health, active work, open PRs, blockers, background daemons. And disk or worktree hygiene in one plain-English summary. (Fractalpus)
disable-slash-command: true
---

# `status` — One-Tap Repository & Health Dashboard

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [swarm-status](slashCommand;swarm-status) instead. Kept for hook and agent references.

Run a fast, read-only check of Fractalpus and the current repository, then report a short, plain-English summary. Never modify files or stop running processes during `status`.

## 0. Context Inspection, Emergent Interview & Durable Preferences

1. Check saved preferences and parse any natural-language request:
   ```bash
   fractalpus skill-config get status --repo-root . --json
   fractalpus skill-config parse-nl status --prompt "<user text>" --repo-root . --json
   ```
2. Inspect live repository context and run an emergent adaptive interview (zero static menus) using `fractalpus/skill_prefs/emergent_interview.py`:
   - Call `inspect_project_context` to gather live repo topology, dirty worktree signals, open PR indicators, and `.ops/` state.
   - When `onboarded == false` or the user asks to reconfigure reporting depth/focus, call `generate_emergent_interview` to synthesize only the high-signal question(s) grounded in live repo state (for example: crisp 4-section dashboard vs. one-liner vs. deep doctor/worktree diagnostics).
   - Call `render_ask_question_payload` and present the adaptive choices via Antigravity's native **`ask_question`** tool.
   - Call `build_parameterized_execution_spec` to lock the selected diagnostic scope into an executable spec.
3. Persist durable defaults when onboarding or reconfiguring:
   ```bash
   fractalpus skill-config set status --scope repo --mark-onboarded --set key=value
   ```
   *(On repeat runs, apply saved defaults seamlessly and honor one-off natural-language overrides without nagging.)*

## Checks to Run

Run these read-only checks together:

```bash
fractalpus status --repo .
fractalpus doctor --repo .
git status -sb
git worktree list
gh pr list --limit 20
fractalpus autopilot status
```

Check available disk space for the repo drive (and worktree drive if different):

- **Windows (PowerShell):**
  ```powershell
  Get-PSDrive -PSProvider FileSystem | Select-Object Name, @{N='FreeGB';E={[math]::Round($_.Free/1GB,1)}}, @{N='UsedGB';E={[math]::Round($_.Used/1GB,1)}}
  ```
- **macOS / Linux:**
  ```bash
  df -h .
  ```

If a command is unavailable (for example, `gh` not authenticated or `fractalpus` not on `PATH`), note it plainly under **Blockers** instead of failing silently. Try `python -B -m fractalpus.cli <command>` if `fractalpus` is not on `PATH`.

## How to Report

Present a crisp, scannable summary with these four sections — keep it in plain human English and never leak internal jargon (`cid=`, `slot=`, `conflict-cone`, `S0/S1/S2`, `MAST-tagged`, raw UUIDs, or internal hook names) unless the user explicitly asks for verbose or debug details:

1. **Overall Health** — Pass/warn/fail from `fractalpus status` and `fractalpus doctor`, current installed version, and whether any background daemon (`fractalpus autopilot status`) is running or idle.
2. **Active Work** — Current branch, uncommitted changes from `git status`, active worktrees, and open PRs (number, title, draft/CI state if visible).
3. **Blockers** — Any failing checks, stale daemon lock, missing auth/CLI tools, merge conflicts, or version drift. Say "None" if clear.
4. **Disk & Worktree Hygiene** — Free disk space (flag if below 10 GB), count of extra worktrees, and whether any old worktrees look ready to clean up (recommend `git worktree remove <path>` — never delete them automatically during `status`).

## Advanced / Power-User Options
- **Verbose / Debug Diagnostics:** Add `--json` to `fractalpus status` or `fractalpus doctor`, or run `python -B -m fractalpus.cli <command>` if `fractalpus` is not on `PATH`.
- **Customize Saved Defaults:** Re-run `fractalpus skill-config set status --scope repo --mark-onboarded --set key=value` to switch your default view between the 4-section dashboard, a one-liner, or deep worktree diagnostics.

## 1-Tap Contextual Handoffs
Offer only the next steps relevant to what the dashboard surfaced using native auto-invoke syntax:
- [update](slashCommand;update) — Fix version drift, stale MCP processes, or split-brain Python installs flagged by `doctor`.
- [setup](slashCommand;setup) — Configure missing OpenRouter or hosted `jev-1.16.0` keys if key checks reported unconfigured.
- [megaswarm](slashCommand;megaswarm) — Verify, review, and merge ready local branch changes or open PRs.
- [exorcise](slashCommand;exorcise) — Hunt and eliminate persistent blockers, flaky checks, or architectural debt surfaced in the dashboard.
- [guide](slashCommand;guide) — Get a guided walkthrough of the best Fractalpus workflow for your next move.
- [megaswarm](slashCommand;megaswarm) — Dispatch parallel multi-agent execution when the repo is clean and ready for a new wave.
