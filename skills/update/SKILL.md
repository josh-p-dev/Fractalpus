---
name: update
description: Update to the latest release, repair installs, and run doctor. (Fractalpus)
---

# [update](slashCommand;update) — Check, Upgrade, Repair & Verify Fractalpus

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run update-and-verify`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Keep Fractalpus up to date with automatic rollback protection, SHA-256 checksum verification, multi-Python sync, stale MCP cleanup, and post-upgrade `doctor` checks.

## 0. Live Repo & Learned Prefs Inspection First

Before asking any questions, inspect live install state and `.ops/skill_prefs.json`:

```bash
fractalpus skill-config get update --repo-root . --json
fractalpus skill-config parse-nl update --prompt "<user text>" --repo-root . --json
```

Read live installation context via `fractalpus/skill_prefs/emergent_interview.py` and `preference_learner` (`inspect_project_context`):
- Detect installed Fractalpus version, downstream vs. local checkout, multi-Python/split-brain signals, and native binary state.
- When `onboarded == false`, the upgrade source/mode is unspecified, or the user asks to reconfigure, call `generate_emergent_interview` -> `render_ask_question_payload` and present an adaptive **`ask_question`** interview with `(Recommended)` defaults derived from live signals and learned preferences (e.g., latest GitHub release `(Recommended)` vs. `main` vs. `--local-main`, symlink vs. copy mode, and optional background auto-upgrade).
- Lock the plan with `build_parameterized_execution_spec` and persist durable defaults when onboarding or reconfiguring:
  ```bash
  fractalpus skill-config set update --scope repo --mark-onboarded --set key=value
  ```

## 1. Dry-Run Preview & Consent Gate

Always preview the upgrade before mutating the environment:

```bash
fractalpus status --repo .
python -B -m fractalpus.doctor --check parity.split_brain --json
fractalpus upgrade --from-github --latest --auto-upgrade --dry-run --json
```

Show the user the version change, target interpreters, and any rescue actions in plain English, and confirm before applying.

## 2. Upgrade

### From the Latest GitHub Release (recommended for most repos)

Includes a downgrade guard (refuses silent downgrades unless `--exact-tag` or `--allow-downgrade` is passed):

```bash
fractalpus upgrade --from-github --latest --auto-upgrade --migrate-legacy --verify-live-release --json
```

Useful options:
- `--ref main` — Track the `main` branch instead of a tagged release.
- `--mode copy` — Copy plugin files instead of symlinking (useful on Windows without symlink permissions).
- `--all-repos` — Upgrade all repos listed in `fractalpus fleet list`.

### From a Local `main` Checkout

```bash
fractalpus upgrade --local-main --verify-live-release --json
# Optional: rebuild and stage the native Blood binary too
fractalpus upgrade --local-main --rebuild-native --verify-live-release --json
```

What local upgrade does atomically:
1. Builds the wheel once and installs it across every detected Python interpreter (skipping broken `WindowsApps` stubs).
2. Removes stale shadow plugin copies under `~/.gemini/config/plugins/`.
3. Runs an A/B swap guarded by `python -I -S -B <hook_isolation_canary.py> --strict` (auto-rolls back on failure; never use `-m` with `-S`).
4. Verifies `SHA256SUMS.txt` and refreshes `fractalpus-native` when present.
5. Recycles only proven-older `fractalpus mcp serve` PIDs by exact numeric PID and runs `fractalpus verify-live-release --json`.

### Optional Background Auto-Upgrade (downstream repos only)

```bash
fractalpus auto-upgrade enable --interval-minutes 15
fractalpus auto-upgrade status --json
fractalpus auto-upgrade disable
```

Major version bumps stay blocked unless explicitly allowed.

## 3. Rescue a Broken Multi-Python or Stale MCP Install

If an older installation shadows your active Python environment or locks files on Windows:

- **Windows (PowerShell):**
  ```powershell
  & .\install.ps1 -Targets native -Rescue
  ```
- **macOS / Linux:**
  ```bash
  bash ./install.sh --targets native --rescue
  ```

## 4. Verify Everything Passes (4-System Org & SmartScripts Parity)

```bash
fractalpus doctor --repo . --fix
fractalpus verify-live-release --json
python -B -m fractalpus.doctor --check parity.split_brain --json
fractalpus capabilities --verify-live
fractalpus playbook sync --json
```

If `fractalpus` is not on `PATH`, run `python -B -m fractalpus.cli <command>`.

## Safety Rules

- Any release asset or native binary failing SHA-256 verification is blocked (`blocked_checksum_mismatch`).
- Stale MCP processes are recycled strictly by exact numeric PID — never wildcard process kills.
- Always run `fractalpus doctor` after upgrading to confirm all Python interpreters and plugin files match the target version.

## 1-Tap Handoffs

- [swarm-status](slashCommand;swarm-status) — Run a full read-only health, worktree, and PR dashboard check after upgrading.
- [setup](slashCommand;setup) — Initialize or refresh repo config, API keys, model presets, and gear limits.
- [feedback](slashCommand;feedback) — Draft redacted local feedback if an upgrade or rescue step hit friction.
- [guide](slashCommand;guide) — Explore upgraded Fractalpus capabilities and pick your next workflow.
