# Astra Scar Harvester

The **Astra Scar Harvester** parses Astra Pass-1 markdown review receipts into a deduplicated, schema-validated scar evaluation pack (`benchmarks/astra_scar_eval_pack.json`). It enables regression benchmarks and verifier evaluations to track real defects caught during Pass-1 reviews without leaking machine-local paths or personal data.

## CLI Usage

```bash
# Harvest receipts from the default docs/receipts directory into JSON
python scripts/astra_scar_harvester.py \
  --input-dir docs/receipts \
  --out benchmarks/astra_scar_eval_pack.json \
  --format json

# Export only P0/P1 findings as JSONL
python scripts/astra_scar_harvester.py \
  --input-dir docs/receipts \
  --out benchmarks/astra_scar_eval_pack.jsonl \
  --format jsonl \
  --min-severity P1

# Merge newly harvested scars into an existing pack (deduplicated by id)
python scripts/astra_scar_harvester.py \
  --input-dir docs/receipts \
  --out benchmarks/astra_scar_eval_pack.json \
  --merge-existing

# Strict mode: fail with exit code 2 if any record fails schema validation or sanitization
python scripts/astra_scar_harvester.py \
  --input-dir docs/receipts \
  --out benchmarks/astra_scar_eval_pack.json \
  --strict

# Generate draft follow-up actions for open P0/P1 scars (dry-run default; no GitHub mutations)
python scripts/astra_scar_harvester.py \
  --input-dir docs/receipts \
  --out benchmarks/astra_scar_eval_pack.json \
  --draft-actions-out benchmarks/astra_scar_draft_actions.json

# Explicit opt-in: apply draft actions (still requires explicit --apply to mutate GitHub)
python scripts/astra_scar_harvester.py \
  --input-dir docs/receipts \
  --out benchmarks/astra_scar_eval_pack.json \
  --draft-actions-out benchmarks/astra_scar_draft_actions.json \
  --apply
```

### Flags

| Flag | Description |
| :--- | :--- |
| `--input-dir` | Directory containing Astra Pass-1 markdown receipt files. |
| `--out` | Output path for the harvested scar pack (e.g., `benchmarks/astra_scar_eval_pack.json`). |
| `--format` | Output serialization format: `json` (default) or `jsonl`. |
| `--min-severity` | Minimum severity threshold to include: `P0`, `P1`, or `P2`. |
| `--merge-existing` | Load an existing output pack and merge new scars without duplicating existing `id` entries. |
| `--strict` | Enforce schema validation and sanitization checks; exits with code `2` on violation. |
| `--draft-actions-out` | Output path for deterministic draft follow-up actions JSON for `open` P0/P1 scars (dry-run by default). |
| `--apply` | Explicit opt-in to execute GitHub mutations for generated draft actions. Without `--apply`, `dry_run` stays `true` and no GitHub mutations occur. |

## Record Schema

Each harvested scar record conforms to the following schema:

| Field | Type | Description |
| :--- | :--- | :--- |
| `id` | `string` | Stable, deduplication key derived from source PR and finding identity. |
| `source_pr` | `string` | Pull request identifier where the Pass-1 receipt originated. |
| `verdict` | `string` | Astra Pass-1 verdict (e.g., `FAIL`, `PASS`, `CHANGES_REQUESTED`). |
| `severity` | `string` | Severity level: `P0`, `P1`, or `P2`. |
| `title` | `string` | Concise summary title of the defect or finding. |
| `counterexample` | `string` | Concrete failure case, input, or trace demonstrating the bug. |
| `expected_behavior` | `string` | Correct behavior required to resolve the finding. |
| `category` | `string` | Defect category classification (e.g., `security`, `logic`, `schema`, `docs`). |
| `affected_paths` | `string[]` | List of repo-relative POSIX paths touched by the finding. |
| `status` | `string` | Current lifecycle status of the scar record (e.g., `open`, `verified`, `fixed`). |

## Draft Actions JSON Schema

When `--draft-actions-out` is passed, the harvester writes a deterministic JSON document containing follow-up drafts for unresolved high-severity scars.

### Top-Level Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `schema_version` | `string` | Schema version identifier (`"1.0"`). |
| `dry_run` | `bool` | Whether draft generation ran in dry-run mode (default `true`; `false` only with explicit `--apply`). |
| `actions` | `array` | Deterministically sorted list of draft action objects. |

### Action Fields

| Field | Type | Description |
| :--- | :--- | :--- |
| `scar_id` | `string` | Harvested scar `id` corresponding to the action. |
| `dedupe_key` | `string` | Stable deduplication key in the form `scar:<scar_id>`. |
| `severity` | `string` | Scar severity level (`P0` or `P1`). |
| `target_test_path` | `string` | Repo-relative POSIX path for the suggested regression test file. |
| `pytest_stub` | `string` | Deterministic skipped `pytest` stub targeting the scar counterexample. |
| `gh_ticket_draft` | `object` | Draft GitHub issue payload containing `title`, `body`, `labels` (including `status:ready`), and `board_cmd` (invokes `fractalpus board create --dry-run` when `dry_run` is `true`). |

### Filtering, Ordering & Safety

- Only `open` `P0`/`P1` scars are emitted.
- Actions are deduplicated by `dedupe_key` (`scar:<scar_id>`).
- Actions are sorted deterministically by `(severity, scar_id)`.
- No GitHub mutations occur without literal `--apply` (`allow_abbrev=False` rejects abbreviated flags such as `--a`).
- Before creating an issue, `--apply` queries `gh issue list --search <dedupe_key> --state all` and skips duplicates matching `scar:<scar_id>`.
- Generated `pytest_stub` code is rendered with `repr()` and syntax-checked via `ast.parse()`.
- Any non-zero subprocess exit code from lookup or `fractalpus board create` fails closed by exiting non-zero.

## Post-Astra Pass-1 Dry-Run Hook (`scripts/invoke_astra_portable.py`)

`scripts/invoke_astra_portable.py` supports an **opt-in** post-Astra Pass-1 hook that invokes `scripts/astra_scar_harvester.py` on the saved Pass-1 markdown report to emit a dry-run draft-action plan JSON without mutating GitHub or writing regression test files.

- **Opt-in activation:** Disabled by default; enabled only when the caller explicitly passes the post-Astra scar-draft flag (`--scar-draft-out <path>`).
- **Default dry-run guarantee:** The hook always runs in dry-run mode (`dry_run: true`). It performs **zero GitHub mutations** (every generated `board_cmd` includes `--dry-run`) and **zero test-file writes** (regression stubs remain embedded as strings in the JSON plan).
- **Strictly gated `--apply`:** Mutating GitHub issues is never triggered automatically by `invoke_astra_portable.py`; applying draft actions requires an explicit, standalone invocation of `scripts/astra_scar_harvester.py` with literal `--apply` (`allow_abbrev=False`).
- **Honest error surfacing:** If the harvester fails (non-zero exit code, missing report, or schema/sanitization error), the failure is surfaced directly rather than silently swallowed.
- **Pure-stdlib & zero `sys.path.insert` invariant:** The hook invokes the harvester via standard-library subprocess execution with no `sys.path.insert` mutations or third-party runtime dependencies.

## Sanitization & Zero-PII Guarantees

Before writing any record, the harvester enforces strict hygiene:

- **Repo-relative POSIX paths only:** All entries in `affected_paths` are normalized to forward slashes (`/`) relative to the repository root. Absolute paths (Windows drive prefixes, POSIX root paths) are stripped or rejected under `--strict`.
- **No hardcoded local usernames or paths:** Personal directory prefixes, machine-local usernames, and temporary OS paths are rejected or sanitized.
- **Secret key-value redaction:** Key-value patterns (`token`, `api_key`, `secret`, `password`, including quoted values) are redacted to `<REDACTED>` during parsing and again when building draft action plans (including merged records). This is pattern-based redaction, not a guarantee against arbitrary secret formats.

## Supported Receipt Formats

The parser extracts findings from the following Astra Pass-1 markdown patterns:

1. **Numbered bold findings** — e.g.:
   ```markdown
   1. **[P1] Missing boundary check in parser** — Counterexample: empty input crashes. Expected: return empty list.
   ```
2. **Markdown table rows** — structured rows containing columns for severity, title, counterexample, expected behavior, and affected paths.
3. **Heading sections** — markdown headings (`##` / `###`) scoped to a single finding with labeled metadata lines (`Severity:`, `Counterexample:`, `Expected:`, `Paths:`).
4. **`NOT ASSESSED` skip behavior** — receipts or sections marked `NOT ASSESSED` are intentionally skipped and excluded from the harvested scar pack so unverified items never pollute benchmark ground truth.
