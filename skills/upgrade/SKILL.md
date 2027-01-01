---
name: upgrade
description: Check your installed Fractalpus version, upgrade cleanly to the latest release. Fix broken multi-Python or stale MCP installs, and verify doctor passes. (Fractalpus)
disable-slash-command: true
---

# `upgrade` — Check, Upgrade & Verify Fractalpus

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run update-and-verify`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [update](slashCommand;update) instead. Kept for hook and agent references.

Keep Fractalpus up to date with automatic rollback protection, checksum verification, multi-Python sync, and post-upgrade health checks.

## 0. Context Inspection, Emergent Interview & Durable Preferences

1. Check saved preferences and parse any natural-language request:
   ```bash
   fractalpus skill-config get upgrade --repo-root . --json
   fractalpus skill-config parse-nl upgrade --prompt "<user text>" --repo-root . --json
   ```
2. Inspect live installation context and run an emergent adaptive interview (zero static menus) using `fractalpus/skill_prefs/emergent_interview.py`:
   - Call `inspect_project_context` to detect installed Fractalpus version, repo vs. downstream checkout, multi-Python/split-brain signals, and native binary state.
   - When `onboarded == false`, the upgrade source/mode is unspecified, or the user asks to reconfigure, call `generate_emergent_interview` to synthesize only the high-signal questions grounded in live install state (for example: GitHub release vs. `main` vs. `--local-main`, copy vs. symlink mode, and optional background auto-upgrade).
   - Call `render_ask_question_payload` and present the adaptive choices via Antigravity's native **`ask_question`** tool.
   - Call `build_parameterized_execution_spec` to lock the selected upgrade plan into an executable spec.
3. Persist durable defaults when onboarding or reconfiguring:
   ```bash
   fractalpus skill-config set upgrade --scope repo --mark-onboarded --set key=value
   ```
   *(On repeat runs, apply saved defaults seamlessly and honor one-off natural-language overrides without nagging.)*

## 1. Check Current Version & Preview

```bash
fractalpus status --repo .
python -B -m fractalpus.doctor --check parity.split_brain --json
fractalpus upgrade --from-github --latest --auto-upgrade --dry-run --json
```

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

## 4. Verify Everything Passes

Confirm the upgrade is healthy before moving on:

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

## 1-Tap Contextual Handoffs
Offer only the next steps relevant to the outcome using native auto-invoke syntax:
- [swarm-status](slashCommand;swarm-status) — Run a full read-only health, worktree, and PR dashboard check after upgrading.
- [setup](slashCommand;setup) — Verify or refresh OpenRouter and hosted `jev-1.16.0` API keys on the upgraded version.
- [guide](slashCommand;guide) — Explore newly upgraded Fractalpus capabilities and pick your next workflow.
- [setup](slashCommand;setup) — Initialize or refresh repository org scaffolding (`AGENTS.md`, `.ops/`) if this is a newly onboarded repo.
- [feedback](slashCommand;feedback) — Log local-only upgrade friction or regression notes.
- [feedback](slashCommand;feedback) — File a clean upstream issue if an upgrade or rescue step hit a reproducible bug.
