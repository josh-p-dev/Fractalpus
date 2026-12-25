# Live Symbol Guard Hook

`hooks/symbol_guard_hook.py` wires the pure-stdlib repository code graph (`scripts/repo_graph.py`) and target validator (`scripts/symbol_guard.py`) into live `PreToolUse` and `PostToolUse` edit hooks for Antigravity and Codex. It provides fast, fail-open advisory warnings before and after file edits without blocking normal workflows.

For the underlying SQLite WAL/FTS5 schema, BM25F scoring, and `TargetCheck` validation taxonomy, see [repo_graph_and_symbol_guard.md](repo_graph_and_symbol_guard.md).

## 1. Architecture and Module Roles

| Component | Responsibility |
| --- | --- |
| `hooks/symbol_guard_hook.py` | Thin stdin/stdout hook adapter. Resolves the repository root, filters to edit tools, performs lazy imports, emits `{}` on clean/fast-path/error outcomes, and returns advisory JSON when findings occur. |
| `scripts/symbol_guard.py` | Symlink-loop-safe path containment, AST symbol definition checks, line-range validation, and deterministic Levenshtein suggestions via `validate_target`. |
| `scripts/repo_graph.py` | Per-repository SQLite WAL + FTS5 code graph (`<repo_root>/.ops/cache/code_graph.db`) providing `update_incremental`, `callers`, and reverse-dependency `impact` lookups. |

## 2. Fast-Path and Warm Incremental Design

The hook is structured to keep overhead minimal on the common path:

- **Top-level imports only:** `hooks/symbol_guard_hook.py` imports only `json`, `os`, `sys`, and `time` at module load time. Heavy stdlib and project modules (`ast`, `sqlite3`, `repo_graph`, `symbol_guard`, `pathlib`, `re`, `hashlib`, `subprocess`) are **not** imported on the fast path.
- **Fast-path budget (`<2ms` target):** Non-edit tools, malformed/empty payloads, and out-of-scope edits short-circuit immediately and emit `{}` without touching SQLite or parsing ASTs.
- **Warm incremental budget (`<=15ms` target):** When a Python edit target hits an existing warm cache at `.ops/cache/code_graph.db`, `RepoGraph.update_incremental` updates only the single touched file and resolves affected edges, keeping advisory lookup latency bounded.
- **Dual-phase lifecycle:**
  - `PreToolUse` (`--event pre`): Advisory pre-edit check for path/symbol/line validity and potential downstream impact before the edit lands.
  - `PostToolUse` (`--event post`): Advisory post-edit check after the file is written, including incremental graph refresh and caller/impact visibility for changed symbols or signatures.

> **Note:** Live dogfood latency and impact proof receipts are recorded per wave after running against real worktrees. This document defines target design budgets only and does not claim measured benchmark numbers.

## 3. Public Contract (`hooks/symbol_guard_hook.py`)

### Constants

```python
EDIT_TOOLS: frozenset[str] = frozenset({
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "Edit",
    "Write",
    "MultiEdit",
    "apply_patch",
})

CREATE_TOOLS: frozenset[str] = frozenset({
    "write_file",
    "write_to_file",
    "Write",
})

LOG_REL_PATH = ".ops/cache/symbol_guard_hook.log"
CACHE_DB_REL_PATH = ".ops/cache/code_graph.db"
```

### Functions

- `resolve_repo_root(target_path: str, cwd: str | None = None) -> str | None`  
  Resolves the owning repository root from the target file path (falling back to `cwd`). Returns `None` if no repository root can be determined.
- `handle_payload(payload: Any, *, event_override: str | None = None) -> dict[str, Any]`  
  Evaluates a decoded hook payload and returns either `{}` (clean, fast-path, or error) or the advisory warning payload defined below.
- `main(argv: list[str] | None = None) -> int`  
  Accepts an optional `--event {auto,pre,post}` flag, reads JSON from stdin, prints the JSON response to stdout, and **always returns `0`**.

## 4. Supported Tools and Hook Registration

### Antigravity (`hooks.json`)

Registered under the top-level `"fractalpus-symbol-guard"` entry (`enabled: true`, `timeout: 5`):

- `PreToolUse` invokes `hooks/symbol_guard_hook.py --event pre` for all 5 Antigravity edit tools:
  - `edit_file`
  - `write_file`
  - `replace_file_content`
  - `multi_replace_file_content`
  - `write_to_file`
- `PostToolUse` invokes `hooks/symbol_guard_hook.py --event post` for the same 5 Antigravity edit tools.

All 6 pre-existing top-level hook entries in `hooks.json` are preserved unchanged:
`fractalpus-session-mission`, `fractalpus-universal-safety`, `fractalpus-pcp-recovery`, `fractalpus-shift-staleness`, `fractalpus-topology-guard`, and `fractalpus-post-tool-use-done`.

### Codex (`templates/codex_hooks.json`)

Under `hooks.PreToolUse`, the matcher `"Edit|Write|MultiEdit"` invokes `symbol_guard_hook.py` via `.codex/run_hook.py` (`timeout: 5`), and a separate `"apply_patch"` matcher also invokes `symbol_guard_hook.py` (`timeout: 5`). The existing `Bash` hook (`guard_universal_safety.py`) and `fractal_topology_guard.py` hook are preserved unchanged.

For Codex events (`Edit`, `Write`, `MultiEdit`, `apply_patch`, or payloads carrying `hook_event_name`), warning responses also include `hookSpecificOutput: {"hookEventName": "PreToolUse" | "PostToolUse", "additionalContext": ...}`.

## 5. Advisory Payload JSON Schema

### Clean, Fast-Path, or Internal Error

```json
{}
```

### Advisory Warning

```json
{
  "additionalContext": "Symbol Guard warning summary for the model...",
  "systemMessage": "Concise status line for the operator/UI...",
  "symbolGuard": {
    "status": "warn",
    "event": "pre",
    "file": "scripts/example.py",
    "findings": [
      {
        "kind": "HALLUCINATED_SYMBOL",
        "symbol": "missing_helper",
        "status": "HALLUCINATED_SYMBOL",
        "reason": "Symbol 'missing_helper' is not defined in scripts/example.py.",
        "suggestions": ["existing_helper"],
        "callers": [],
        "impact_files": []
      }
    ],
    "elapsed_ms": 0.0
  }
}
```

*(Field values above are illustrative schema examples, not measured runtime receipts.)*

### Finding Fields

| Key | Description |
| --- | --- |
| `kind` | Finding classification (see table below). |
| `symbol` | Target or affected symbol name (if applicable). |
| `status` | Validation or advisory status string. |
| `reason` | Human-readable explanation of the finding. |
| `suggestions` | Deterministic closest defined symbol suggestions (when available). |
| `callers` | Known callers from `RepoGraph.callers`. |
| `impact_files` | Reverse-dependency files from `RepoGraph.impact`. |

### Finding Kinds

| `kind` | Meaning |
| --- | --- |
| `HALLUCINATED_PATH` | Target path is missing, non-regular, escapes the repository root, or fails symlink-loop containment checks. |
| `HALLUCINATED_SYMBOL` | Referenced symbol is not defined (or file fails AST parsing) in the target module. |
| `IMPORTED_NOT_DEFINED` | Referenced symbol is imported into the target module rather than defined there. |
| `LINE_OUT_OF_RANGE` | Provided 1-based line target falls outside the file's line bounds. |
| `SIGNATURE_CHANGE` | Pre- or post-edit detection that an existing symbol signature changed, surfaced with callers and reverse-dependency impact files. |

## 6. Fail-Open Contract and Error Logging

- The hook is strictly **advisory and fail-open**: `main()` always exits with status `0` and emits `{}` on any internal exception, invalid stdin JSON, missing cache database, or unresolvable repository root.
- On internal exceptions, a concise diagnostic is written to `stderr` and appended to:

```text
<repo_root>/.ops/cache/symbol_guard_hook.log
```

- Because both the log file and `code_graph.db` live under `<repo_root>/.ops/cache/`, they are isolated per repository and excluded from indexing via `IGNORED_DIRS`.

## 7. Companion Fail-Open Hooks Wired in Wave 18-A

Alongside `hooks/symbol_guard_hook.py`, both `hooks.json` and `templates/codex_hooks.json` register two companion fail-open hooks while preserving all pre-existing hook groups (`fractalpus-session-mission`, `fractalpus-universal-safety`, `fractalpus-pcp-recovery`, `fractalpus-shift-staleness`, `fractalpus-topology-guard`, `fractalpus-post-tool-use-done`, Codex `Bash` `guard_universal_safety.py`, and Codex `Edit|Write|MultiEdit` `fractal_topology_guard.py`):

| Hook Script | Antigravity (`hooks.json`) | Codex (`templates/codex_hooks.json`) |
| --- | --- | --- |
| `hooks/symbol_guard_hook.py` | `fractalpus-symbol-guard`: `PreToolUse` (`--event pre`) & `PostToolUse` (`--event post`) on all 5 edit tools | `PreToolUse` matcher `Edit\|Write\|MultiEdit` via `.codex/run_hook.py` |
| `hooks/dogfood_telemetry_hook.py` | `fractalpus-dogfood-telemetry`: `PostToolUse` on all 5 edit tools and `run_command` | `PostToolUse` matchers `Edit\|Write\|MultiEdit` and `Bash` via `.codex/run_hook.py` |
| `hooks/wire_lexicon_guard.py` | `fractalpus-wire-lexicon-guard`: `PreToolUse` on `send_message` | `PreToolUse` matcher `send_message` via `.codex/run_hook.py` |

## 8. Testing

Run the dedicated hook test suite from the repository root:

```bash
pytest -q tests/test_w18_symbol_guard_live_hook.py
```
