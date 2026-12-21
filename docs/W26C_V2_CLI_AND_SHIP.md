# Wave 26-C: v2.0 CLI Additions & Ship Workflow

Wave 26-C delivers Day-1 CLI ergonomics, zero-drift initialization, self-healing diagnostics, Mega-Epic close protection, and Hydrogen `eco` tier defaults across **41 top-level `fractalpus` commands**.

---

## 1. New Top-Level CLI Commands

| Command | Key Subcommands / Flags | Purpose |
| :--- | :--- | :--- |
| `fractalpus ship` | `[options]` | End-to-end feature-branch ship workflow: runs local verification, hygiene checks, PR preparation, and merge-train readiness |
| `fractalpus worktree` | `gc \| [subcmd] [options]` | Manage isolated agent git worktrees; `fractalpus worktree gc` garbage-collects stale or orphaned worktrees safely |
| `fractalpus onboard` | `[--repo <dir>] [options]` | Guided `<30s` cold onboarding and repository readiness workflow |
| `fractalpus benchmark` | `[--json] [options]` | Run the closed-loop organizational benchmark and fault-injection suite |

---

## 2. Self-Healing Diagnostics (`fractalpus doctor --fix`)

`fractalpus doctor --fix` automatically remediates common local state drift without manual intervention:

- **Lockfile version drift:** Re-syncs `.ops/fractalpus.lock.json` to match the installed plugin version.
- **Orphaned staging directories:** Cleans up leftover staging directories from interrupted upgrades or runs.

Run `fractalpus doctor --repo /path/to/your-repo --fix` to inspect and auto-repair in one pass.

---

## 3. Zero-Drift `fractalpus init --auto`

`fractalpus init --auto` provides zero-drift Day-1 repository bootstrapping:

- **Polyglot profiling:** Detects root and nested package manifests (**Python / TS / Rust / Go**), wiring `merge_train.default_test_cmd` and `merge_train.high_risk_globs` without defaulting non-Python repositories to `pytest`.
- **GitHub & local-first parity:** Auto-detects `github.repo` (`owner/repo`) from `git remote get-url origin` (SSH or HTTPS) and enables `github.enforce_issue_binding` and `require_sub_issues_per_wave` when configured, or defaults both to `false` for local-first repositories.
- **Day-1 lockfile sync:** Stamps `.ops/fractalpus.lock.json` immediately so `fractalpus doctor` passes `config_lock_sync` out of the box.

---

## 4. Mega-Epic Close Protection

To prevent premature closure of long-running Mega-Epics during wave transitions:

- Mega-Epic close operations enforce continuity and sub-issue completion checks before allowing closure.
- `SessionStart` and `pcp_recovery_hook.py` preserve active Mega-Epic context across cold starts and compactions.

---

## 5. Hydrogen `eco` Defaults

`fractalpus.config.json` locks default worker and coordinator tiers to Hydrogen `eco` slugs for cost-efficient, high-throughput execution:

| Tier | Default Model Slug |
| :--- | :--- |
| `l1`, `l2` | `gemini-4-hydrogen-medium` |
| `l3`, `l3_subagent`, `worker`, `subagent` | `gemini-4-hydrogen-low` |

Override per-repository in `.ops/fractalpus.json` or via `fractalpus models set`.
