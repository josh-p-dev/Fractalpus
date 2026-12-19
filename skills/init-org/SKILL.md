---
name: init-org
description: >-
  Bootstrap Fractalpus Layer-2 cartridge into any repo: lean AGENTS.md,
  .ops/MISSION.json, .ops/CURRENT.md, .ops/fractalpus.json, .codex/ bridge.
---

# `/init-org` — Bootstrap Layer-2 Cartridge

Wire any repo into Fractalpus without duplicating plugin prose (`pcp/base.md`, `rules/AGENTS.md` stay canonical).

## 1-Command CLI
```bash
fractalpus init .
fractalpus preset balanced
fractalpus models set --l0 gemini-4-neon-high --l1 gemini-4-neon-medium --l2 gemini-helium-high --l3 gemini-helium-medium --l3-subagent gemini-helium-low --worker gemini-helium-medium
```

## Manual / Agent-Guided Flow
### Step 1: Discover Repo Ground Truth
1. Inspect `git rev-parse --show-toplevel`, `AGENTS.md`, `GEMINI.md`, `.ops/`, `.codex/`, build/test manifests.
2. Note `$ANTIGRAVITY_PROJECT_ID` for `.ops/fractalpus.json` and `fractalpus bus`.
3. Ask Founder only for missing facts: 1-2 sentence vision, active milestone, `safety_rails.forbidden_path_patterns`.

### Step 2: Stamp the 5 Cartridge Files
Never silently delete existing `AGENTS.md` safety rules; migrate and verify coverage first.

1. **`<repo>/AGENTS.md` (`<= 4.5 KB`):** Compact Cross-Harness Org Kernel (Codex does not expand `@include`) pointing to `pcp/base.md`, `rules/AGENTS.md`, and `.ops/fractalpus.json` tiers (`models.l0,l1,l2,l3,l3_subagent,worker,subagent,peer_sniper`).
2. **`<repo>/.ops/fractalpus.json`:** Minimal overlay inheriting plugin `fractalpus.config.json` (project ID, `github.repo`, `github.peer_swarms`, `worktree_root`, `models`, `banned_models`, `shift_budgets`, `safety_rails`).
3. **`.ops/MISSION.json`, `.ops/CURRENT.md`, `.ops/pcp/project.md`, `.ops/.gitignore`:**
   - `MISSION.json`: `status: "active"`, `scope_repo: "."`, `revision: 1`, `authorized_by: "founder"`, `superseded_by: null`.
   - `CURRENT.md` (`<= 80` lines): Goal, Active Fronts, Recent Landings, Blockers, Next Decision.
   - `pcp/project.md` (`<= 1.5 KB`): Overlay for `/pcp` `5x8` matrix (`l0,l1,l2,l3,worker` x 8 roles).
   - `.gitignore`: Ignore `shifts/` and `worktrees/`.
4. **`.codex/` bridge:** Copy `templates/codex_run_hook.py` -> `.codex/run_hook.py` and `templates/codex_hooks.json` -> `.codex/hooks.json` (UTF-8 no BOM; no hardcoded usernames).
5. **Culture ledger (optional):** `.ops/GRAVEYARD.md`, `.ops/SCOREBOARD.md` (`/borax-party`).

### Step 3: Verify
Run `fractalpus doctor` (or `python <PLUGIN_ROOT>/hooks/session_start.py --self-test`), confirm zero leaked secrets/local paths, and open a feature-branch PR.
