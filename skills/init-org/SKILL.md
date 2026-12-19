---
name: init-org
description: >-
  Bootstrap the Fractalpus Layer-2 project cartridge into any repository:
  stamps a lean <1,000-token repo AGENTS.md (with Cross-Harness Universal Org
  Kernel for Codex/Astra), .ops/MISSION.json, .ops/CURRENT.md (auto-injected by
  SessionStart), .ops/fractalpus.json, and a portable .codex/ bridge.
---

# `/init-org` — Bootstrap Fractalpus Layer-2 Cartridge in Any Project

Use this skill (or the one-line CLI `fractalpus init <repo_dir>`) to wire a new or existing repository into **Fractalpus** cleanly — without duplicating Layer-1 plugin prose or leaving cross-harness CLI agents blind.

## Fast 1-Command CLI Path
```bash
fractalpus init .
```
Or customize model tiers immediately in one command:
```bash
fractalpus preset balanced
fractalpus models set --l0 gemini-4-neon-high --l1 gemini-4-neon-medium --l2 gemini-helium-high --l3 gemini-helium-medium --l3-subagent gemini-helium-low --worker gemini-helium-medium
```

## Manual / Agent-Guided Flow

### Step 1: Discover Repo Ground Truth (Read-Only First)
1. Inspect the repository root (`git rev-parse --show-toplevel`, existing `AGENTS.md`, `GEMINI.md`, `.ops/`, `.codex/`, build/test manifests like `Cargo.toml`, `package.json`, `pyproject.toml`).
2. Check `$ANTIGRAVITY_PROJECT_ID` (if set) so `.ops/fractalpus.json` records the project UUID cleanly for `fractalpus bus`.
3. Ask the Founder only for missing facts you cannot infer from the repo: 1-2 sentence North-Star Vision, active milestone, and any hard stack/path/spend locks (`safety_rails.forbidden_path_patterns`).

### Step 2: Stamp the 5 Layer-2 Cartridge Files
If `AGENTS.md` already exists, **never silently delete existing safety rules** — migrate project-specific invariants into the lean template and verify 100% coverage before replacing.

1. **`<repo>/AGENTS.md` (Target: `<= 4.5 KB` / `~1,000` tokens):**
   Codex CLI reads `<repo>/AGENTS.md` and `<repo>/.agents/skills/` directly (no `@include` expansion), so inline a compact **Cross-Harness Org Kernel**: Honesty Ladder, Anti-Monkey-Paw, Safety Rails, and a pointer to `.ops/fractalpus.json` for config-driven model tiers (`models.l0`, `models.l1`, `models.l2`, `models.l3`, `models.l3_subagent`, `models.worker`, `models.subagent`, `models.peer_sniper`).
2. **`<repo>/.ops/fractalpus.json` (Per-Repo Config Overlay):**
   Inherits every default from the plugin's `fractalpus.config.json` (and optional `~/.config/fractalpus/config.json`) and overrides only what this repository needs (project ID, `github.repo`, `github.peer_swarms`, `worktree_root`, `models`, `banned_models`, `shift_budgets`, `safety_rails`).
3. **`<repo>/.ops/MISSION.json`, `<repo>/.ops/CURRENT.md`, `<repo>/.ops/pcp/project.md` & `.ops/.gitignore`:**
   - `.ops/MISSION.json`: `status: "active"`, `scope_repo: "."`, `revision: 1`, `authorized_by: "founder"`, `superseded_by: null`.
   - `.ops/CURRENT.md` (`<= 80` lines): Current Goal, Active Fronts & Owners, Verified Recent Landings, Active Blockers, Next Decision Needed.
   - `.ops/pcp/project.md` (`<= 1.5 KB`): Compact project-specific post-compaction overlay composed automatically by `/pcp` across the `5x8` PCP matrix (5 levels `l0, l1, l2, l3, worker` x 8 roles).
   - `.ops/.gitignore`: Add `shifts/` and `worktrees/` so local runtime state never dirties `git status`.
4. **Portable Cross-Harness Bridge (`<repo>/.codex/`):**
   - Copy `<PLUGIN_ROOT>/templates/codex_run_hook.py` -> `<repo>/.codex/run_hook.py` and `<PLUGIN_ROOT>/templates/codex_hooks.json` -> `<repo>/.codex/hooks.json` (UTF-8 **without BOM**).
   - `run_hook.py` resolves `guard_universal_safety.py` across `FRACTALPUS_ROOT`, `.agents/plugins/fractalpus/hooks/`, and `~/.gemini/config/plugins/fractalpus/hooks/` — zero hardcoded usernames in git!
5. **Optional Culture Ledger:** Starter `<repo>/.ops/GRAVEYARD.md` and `<repo>/.ops/SCOREBOARD.md` (see `/borax-party`).

### Step 3: Verify Before Declaring Done
1. Run `fractalpus doctor` (or `python <PLUGIN_ROOT>/hooks/session_start.py --self-test`).
2. Confirm `<repo>/AGENTS.md` is lean and zero secrets or machine-local paths leaked into tracked files.
3. Summarize the stamped files and open a clean feature-branch PR.
