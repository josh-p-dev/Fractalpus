---
name: swarm-status
description: Check live swarm health, open PRs, blockers, and disk status. (Fractalpus)
---

# [swarm-status](slashCommand;swarm-status) — Live Swarm & Repository Health Dashboard

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Run a fast, read-only health check of Fractalpus, active swarms, open PRs, blockers, background daemons, and disk or worktree hygiene in one plain-English summary. Never modify files or stop running processes during [swarm-status](slashCommand;swarm-status).

## 0. Live Repo & Learned Prefs Inspection First

Before asking any questions, inspect saved preferences and live repository state:

```bash
fractalpus skill-config get swarm-status --repo-root . --json
fractalpus skill-config parse-nl swarm-status --prompt "<user text>" --repo-root . --json
```

Read live git/repo context and `.ops/skill_prefs.json` via `fractalpus/skill_prefs/emergent_interview.py` and `preference_learner` (`inspect_project_context`):
- Gather repo topology, dirty worktree signals, open PR indicators, `.ops/` state, and learned user preferences.
- When `onboarded == false` or the user asks to reconfigure reporting depth/focus, run `generate_emergent_interview` -> `render_ask_question_payload` and present an adaptive **`ask_question`** interview with `(Recommended)` defaults derived from live repo signals and learned preferences (e.g., 4-section dashboard `(Recommended)` vs. one-liner vs. deep doctor/worktree diagnostics).
- Lock the selected scope with `build_parameterized_execution_spec` and persist durable defaults when onboarding or reconfiguring:
  ```bash
  fractalpus skill-config set swarm-status --scope repo --mark-onboarded --set key=value
  ```

## 1. Read-Only Checks to Run

Run these read-only checks together across the Fractalpus 4-system org primitives (Blood S0, hosted `jev-1.16.0` S1, OpenRouter `:floor` S2, Agentic S2) and live SmartScripts/daemons:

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

## 2. Dry-Run & Consent Gate (Read-Only Guarantee)

[swarm-status](slashCommand;swarm-status) is strictly **read-only**: zero file edits, zero worktree deletions, and zero daemon kills. If hygiene issues appear, recommend the exact cleanup command (such as `git worktree remove <path>`) and require explicit user confirmation before any mutating action.

## 3. How to Report

Present a crisp, scannable plain-English summary with these four sections (avoid internal jargon like `cid=`, `slot=`, `conflict-cone`, `S0/S1/S2`, `MAST-tagged`, or raw UUIDs unless the user asks for verbose/debug output):

1. **Overall Health** — Pass/warn/fail from `fractalpus status` and `fractalpus doctor`, current installed version, and whether `fractalpus autopilot status` is running or idle.
2. **Active Work** — Current branch, uncommitted changes from `git status -sb`, active worktrees, and open PRs (number, title, draft/CI state if visible).
3. **Blockers** — Failing checks, stale daemon lock, missing auth/CLI tools, merge conflicts, or version drift. Say "None" if clear.
4. **Disk & Worktree Hygiene** — Free disk space (flag if below 10 GB), count of extra worktrees, and any old worktrees that look ready to clean up.

## 4. Native SmartScripts & Power-User Options

- **Verbose / Debug Diagnostics:** Add `--json` to `fractalpus status` or `fractalpus doctor`, or inspect available SmartScripts with `fractalpus smartscripts list --json`.
- **Update Saved Defaults:** Re-run `fractalpus skill-config set swarm-status --scope repo --mark-onboarded --set key=value`.

## 1-Tap Handoffs

- [update](slashCommand;update) — Fix version drift, stale MCP processes, or split-brain Python installs flagged by `doctor`.
- [setup](slashCommand;setup) — Configure repo settings, API keys, model presets, or gear limits.
- [exorcise](slashCommand;exorcise) — Hunt and eliminate persistent blockers, flaky checks, or architectural debt.
- [megaswarm](slashCommand;megaswarm) — Dispatch parallel multi-agent execution when the repo is clean and ready.
- [feedback](slashCommand;feedback) — Draft redacted local feedback if a health check surfaced a reproducible Fractalpus issue.
- [guide](slashCommand;guide) — Get a guided walkthrough of the best Fractalpus workflow for your next move.
