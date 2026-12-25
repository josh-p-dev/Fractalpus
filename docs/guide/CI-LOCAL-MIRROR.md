# Local Fast Gate Mirror (`ci_local`)

`fractalpus/ci_local.py` and its thin CLI entrypoint `scripts/run_fast_gate_local.py` mirror the `.github/workflows/ci.yml` **Fast** gate locally so contributors and agents can validate changes before pushing.

## Purpose

- **Mirrors CI Fast Gate:** Executes the same 6-step Fast gate sequence defined in `.github/workflows/ci.yml`:
  1. `public_hygiene`: `python -I scripts/check_public_hygiene.py`
  2. `org_bus_self_test`: `python -I scripts/org_bus.py --self-test`
  3. `gh_board_self_test`: `python -I scripts/gh_board.py --self-test`
  4. `guard_universal_safety_self_test`: `python -I hooks/guard_universal_safety.py --self-test`
  5. `borax_stub_audit`: `python -I scripts/borax_stub_audit.py --strict --fail-on-p0`
  6. `pytest`: `python -m pytest ...` targeting impacted tests (or full `tests` suite)
- **`python -I` Compatibility:** Written in pure Python 3.10+ stdlib with no third-party imports, so it runs cleanly under isolated mode (`python -I scripts/run_fast_gate_local.py ...`). `scripts/run_fast_gate_local.py` prepends the repository root to `sys.path` when needed so `fractalpus.ci_local` resolves even under `-I`.

## CLI Flags

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--self-test` | `false` | Run deterministic offline self-tests (verifies `.github/workflows/ci.yml` parsing, PCP regression rule, and 6-step Fast gate construction). |
| `--base <ref>` | `origin/main` | Base git ref for computing changed files. Falls back cleanly to `main`, `HEAD~1`, or `HEAD` if `origin/main` is absent. |
| `--repo <path>` | `.` | Repository root path. |
| `--dry-run` | `false` | Print selected pytest targets and commands without executing any steps. |
| `--all` | `false` | Force running the full `tests` suite regardless of changed files. |
| `--json` | `false` | Emit a structured JSON receipt (with `passed`, `total_duration_seconds`, `steps`, `pytest_targets`, `xdist_available`, etc.). |

## `Determine CI scope` & PCP Regression Rule

1. **Changed-file collection:** `collect_changed_files()` gathers unique repo-relative paths from `git diff --name-only <base_ref>...HEAD`, `git diff --name-only`, and `git ls-files --others --exclude-standard`.
2. **Impact routing:** `select_tests_with_pcp_rule()` loads `scripts/ci_router.py` (`select_impacted_tests`) to map changed files to impacted `pytest_targets` (unless `--all` is set, which forces `["tests"]`).
3. **PCP regression rule:** If any changed file matches `pcp/levels/*.md` and `pytest_targets` is not already `["tests"]`, `ci_local` automatically appends:
   - `tests/test_research_and_planning.py`
   - `tests/test_wave6_l3_config_pcp.py`

## `pytest-xdist` Auto-Detection

`has_xdist()` checks `importlib.util.find_spec("xdist") is not None`:
- If a single test file is targeted, it runs `python -m pytest -q <target>`.
- Otherwise, if `xdist` is installed, it runs `python -m pytest -n auto --dist loadfile -q <targets...>`.
- If `xdist` is not installed, it falls back to `python -m pytest -q <targets...>`.

## Avoiding Bare `scripts` Imports Under `PYTHONPATH=""`

Bare `from scripts import ...` or `import scripts...` statements in `tests/` fail in CI when `PYTHONPATH=""` because the repository root is not on `sys.path`, raising `ModuleNotFoundError: No module named 'scripts'`.

Load script modules directly via `importlib.util.spec_from_file_location` (see `tests/test_graveyard_recall.py`, commit `517237c`):

```python
SCRIPT_PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "graveyard_recall.py"
_SPEC = importlib.util.spec_from_file_location("graveyard_recall", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
gr = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = gr
_SPEC.loader.exec_module(gr)
```

`tests/test_no_bare_scripts_import.py` enforces this rule with an AST guard. Run it locally with:

- **POSIX:** `PYTHONPATH="" pytest tests/test_no_bare_scripts_import.py -v`
- **PowerShell:** `$env:PYTHONPATH = ""; pytest tests/test_no_bare_scripts_import.py -v`

## Live Dogfooding Wall-Clock Receipt

_Pending live run completion._
