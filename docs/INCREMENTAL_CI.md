# Incremental CI Selector

Faster, cheaper local verification using `fractalpus/incremental_ci.py` and `fractalpus/ci_local.py --changed`.

Instead of running the entire test suite on every local edit, the incremental CI selector inspects the git diff, builds a static Python AST import graph, and runs only the affected `tests/test_*.py` files—while failing closed to the full suite whenever safety or coverage cannot be guaranteed.

## CLI Usage

```bash
# Select and run tests affected by current changes (against default base ref)
python -B -m fractalpus.ci_local --changed

# Compare against an explicit base git ref
python -B -m fractalpus.ci_local --changed --base origin/main

# Force the full test suite regardless of changed files
python -B -m fractalpus.ci_local --changed --all

# Emit structured JSON selection/receipt output
python -B -m fractalpus.ci_local --changed --json
```

## How It Works

1. **`discover_changed_files(repo_root, base_ref)`**
   Collects all changed files across:
   - Commits on the branch: `base_ref...HEAD`
   - Staged changes
   - Unstaged working-tree modifications
   - Untracked files

2. **`build_import_graph(repo_root)`**
   Runs a static Python AST import scanner across:
   - `fractalpus/`
   - `scripts/`
   - `hooks/`
   - `tests/`

   Handles both absolute imports (`import pkg.mod`, `from pkg.mod import name`) and relative imports (`from . import mod`, `from ..pkg import mod`).

3. **`select_affected_tests(repo_root, changed_files, force_all)`**
   Computes the reverse-graph transitive closure from changed modules to all dependent `tests/test_*.py` files, and includes any directly edited test files.

## Fail-Closed Fallback Rules

The selector fails closed and sets `fallback_full_suite: true` (with an explicit `rationale`) in any of the following cases:

- **Explicit override:** `--all` / `force_all=True`.
- **Global config or hook edits:** Changes to `pyproject.toml`, `fractalpus.config.json`, or any file under `hooks/`.
- **High fan-out core modules:** A changed non-test module exceeds `CORE_FANOUT_THRESHOLD = 15` or affects more than 50% of all discovered tests.

## JSON Output Schema

When invoked with `--json`, the selector emits a JSON object with the following fields:

| Field | Type | Description |
| :--- | :--- | :--- |
| `repo_root` | `string` | Resolved path to the repository root. |
| `base_ref` | `string` | Git base ref used for diff discovery. |
| `changed_files` | `list[string]` | Normalized paths of all discovered changed files. |
| `selected_tests` | `list[string]` | Test files selected for execution (or full suite on fallback). |
| `fallback_full_suite` | `boolean` | `true` when fail-closed fallback triggered the full suite. |
| `rationale` | `string` | Human-readable explanation of the selection or fallback reason. |
