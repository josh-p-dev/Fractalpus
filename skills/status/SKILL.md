---
name: status
description: Check overall health, active work, open PRs, blockers, background daemons, and disk or worktree hygiene in one plain-English summary.
---

# `/status` — One-Tap Repository & Health Dashboard

Run a fast, read-only check of Fractalpus and the current repository, then report a short, plain-English summary. Never modify files or stop running processes during `/status`.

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

Present a crisp, scannable summary with these four sections — keep it concise and free of internal jargon:

1. **Overall Health** — Pass/warn/fail from `fractalpus status` and `fractalpus doctor`, current installed version, and whether any background daemon (`fractalpus autopilot status`) is running or idle.
2. **Active Work** — Current branch, uncommitted changes from `git status`, active worktrees, and open PRs (number, title, draft/CI state if visible).
3. **Blockers** — Any failing checks, stale daemon lock, missing auth/CLI tools, merge conflicts, or version drift. Say "None" if clear.
4. **Disk & Worktree Hygiene** — Free disk space (flag if below 10 GB), count of extra worktrees, and whether any old worktrees look ready to clean up (recommend `git worktree remove <path>` — never delete them automatically during `/status`).
