# Elegance Gate (`fractalpus.elegance_gate`)

`fractalpus.elegance_gate` is a lightweight AST- and line-window-based quality gate that inspects Python files for structural elegance issues and computes a deterministic score (`0..100`).

## Public API

Both entry points are re-exported from `fractalpus.public_api` (and listed in `PUBLIC_API_SYMBOLS`):

- `analyze_file_elegance(path, *, max_func_lines=60, max_nesting=4, min_dup_lines=5)`
  - Analyzes a single Python file and returns a report dictionary containing `path`, `elegance_score`, `findings`, `p1_count`, and `p2_count`.
  - On a `SyntaxError`, returns a structured finding without crashing.
- `audit_changed_elegance(repo_root, files=None, *, strict=False)`
  - Audits the specified `files` list (or changed files in `repo_root` when `files is None`).
  - Aggregates `elegance_score`, `p1_count`, `p2_count`, `findings`, and `ok`.
  - When `strict=True`, fails closed (`ok=False`) if `p1_count > 0`. When `strict=False`, `ok` remains `True`.

## Finding Schema

Each finding is a dictionary with the following keys:

| Key | Description |
| --- | --- |
| `severity` | Severity level (e.g. `P1`, `P2`). |
| `rule` | Rule identifier that triggered the finding. |
| `symbol` | Function, class, or module symbol associated with the finding. |
| `line` | 1-based line number where the issue starts. |
| `message` | Human-readable description of the issue. |
| `suggestion` | Actionable remediation guidance. |

## Rules

- `function_too_long`: Flags functions exceeding `max_func_lines` (default `60`).
- `excessive_nesting`: Flags control-flow nesting deeper than `max_nesting` (default `4`).
- `too_many_parameters`: Flags functions with more than `6` parameters.
- `missing_docstring`: Flags public functions and classes missing a docstring. Private names prefixed with `_` are ignored.
- `duplicate_block`: Flags repeated normalized line windows of at least `min_dup_lines` lines (default `5`) within a file.

## Scoring

Each file and audit aggregate is scored on a `0..100` scale:

- A clean file with zero findings scores `100`.
- Each finding deducts points based on severity, clamped to `[0, 100]`.

## CLI Usage

```bash
python -m fractalpus.elegance_gate --repo . --json
```

You can also target specific files:

```bash
python -m fractalpus.elegance_gate --repo . --json --files path/to/file.py
```

And enforce strict failure on `P1` findings:

```bash
python -m fractalpus.elegance_gate --repo . --json --strict
```
