# CI Failure Repro Draft (`scripts/ci_failure_repro_draft.py`)

Deterministic pytest/CI failure reproducer-ticket draft generator. It parses pytest/CI failure output and emits a structured ticket draft in Markdown or JSON so engineers can file reproducible failure reports quickly without manual copy-paste.

## CLI Usage

```bash
# Read from a saved pytest/CI log file (Markdown output by default)
python scripts/ci_failure_repro_draft.py --input path/to/pytest.log

# Read from stdin (omit --input or pass -)
pytest -q | python scripts/ci_failure_repro_draft.py
pytest -q | python scripts/ci_failure_repro_draft.py --input -

# Emit JSON instead of Markdown
python scripts/ci_failure_repro_draft.py --input path/to/pytest.log --format json

# Explicitly request Markdown output
python scripts/ci_failure_repro_draft.py --input path/to/pytest.log --format md
```

### Flags

| Flag | Default | Description |
| --- | --- | --- |
| `--input <path>` | stdin (`-`) | Path to a pytest/CI log file, or `-` / omitted to read from stdin. |
| `--format {md,json}` | `md` | Output format: Markdown (`md`) or JSON (`json`). |

## Output Format

### JSON (`--format json`)

Emits a JSON object with the following fields:

| Field | Type | Description |
| --- | --- | --- |
| `title` | `string` | Generated ticket title summarizing the failure(s). |
| `failure_count` | `int` | Total number of parsed failures. |
| `nodeids` | `list[string]` | Ordered list of failing pytest node IDs. |
| `failures` | `list[object]` | Per-failure details parsed from the log. |
| `repro_command` | `string` | Deterministic command to reproduce the failing test(s). |

### Markdown (`--format md`)

Emits a ticket-ready Markdown draft containing:

- **Title** summarizing the failure(s)
- **Summary / Failure Count**
- **Failing Tests (Node IDs)**
- **Failure Details**
- **Repro Command**

## Empty / No-Failure Behavior

When the input is empty or contains no detected pytest/CI failures, the script exits with code `0` and emits a clear empty draft (e.g., `failure_count: 0`, empty `nodeids` and `failures`, and a no-failures-detected message in Markdown).
