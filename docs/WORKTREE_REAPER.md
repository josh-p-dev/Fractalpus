# Worktree Reaper (`scripts/worktree_reaper.py`)

Pure-stdlib, `PYTHONPATH=""`-safe CLI helper for sweeping and optionally reaping clean, merged, unprotected parallel git worktrees.

## Safety Guarantees

- **Dry-run by default:** Without `--apply`, the script only inspects worktrees and prints a report.
- **Protected worktrees are never removed:**
  - The primary/main repository worktree (first entry in `git worktree list --porcelain`).
  - Branches or worktree directories matching `release-*`.
  - Branches or worktree directories matching `*race*`.
  - Locked worktrees (`git worktree lock`).
  - Any branch, directory name, or path matching a `--protect` glob.
- **Dirty worktrees are skipped:** Checked via `git status --porcelain`.
- **Unmerged worktrees are skipped:** Checked via `git merge-base --is-ancestor <head> <base-ref>`.
- **Safe removal only:** `--apply` calls `git worktree remove <path>` — never `rm -rf` or `shutil.rmtree`.

## Flags

| Flag | Default | Description |
| --- | --- | --- |
| `--repo-root` | current git top-level or cwd | Path inside the target git repository. |
| `--base-ref` | `origin/main` | Base ref used for ancestry / merge checks. |
| `--protect` | *(none)* | Repeatable glob pattern for protected worktrees or branches. |
| `--dry-run` | *(default)* | Report candidates without removing any worktree. |
| `--apply` | `False` | Remove only clean, merged, unprotected worktrees via `git worktree remove`. |
| `--max-remove` | *(unlimited)* | Non-negative integer cap on how many eligible worktrees `--apply` removes; remaining eligible worktrees are reported as `capped_skipped`. |
| `--json` | `False` | Emit structured JSON with `would_remove`, `protected`, `dirty_skipped`, `unmerged_skipped`, `removed`, `capped_skipped`, `failed`, and `counts`. |

## Examples

Dry-run scan with human-readable summary:

```powershell
python scripts/worktree_reaper.py --repo-root D:\Fractalpus --dry-run
```

Dry-run scan with JSON output and extra protection globs:

```powershell
python scripts/worktree_reaper.py --repo-root D:\Fractalpus --dry-run --protect "keep-*" --json
```

Apply removal to clean, merged, unprotected worktrees:

```powershell
python scripts/worktree_reaper.py --repo-root D:\Fractalpus --apply
```

Apply removal with a safety cap (stops after removing at most 5 worktrees, reporting remaining eligible ones as `capped_skipped`):

```powershell
python scripts/worktree_reaper.py --repo-root D:\Fractalpus --apply --max-remove 5 --json
```
