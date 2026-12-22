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

## Sanitization & Zero-PII Guarantees

Before writing any record, the harvester enforces strict hygiene:

- **Repo-relative POSIX paths only:** All entries in `affected_paths` are normalized to forward slashes (`/`) relative to the repository root. Absolute paths (Windows drive prefixes, POSIX root paths) are stripped or rejected under `--strict`.
- **No hardcoded local usernames or paths:** Personal directory prefixes, machine-local usernames, and temporary OS paths are rejected or sanitized.
- **No secrets or credentials:** Output packs are intended for version control and benchmark replay, so tokens and private credentials must never appear in receipt text or harvested fields.

## Supported Receipt Formats

The parser extracts findings from the following Astra Pass-1 markdown patterns:

1. **Numbered bold findings** — e.g.:
   ```markdown
   1. **[P1] Missing boundary check in parser** — Counterexample: empty input crashes. Expected: return empty list.
   ```
2. **Markdown table rows** — structured rows containing columns for severity, title, counterexample, expected behavior, and affected paths.
3. **Heading sections** — markdown headings (`##` / `###`) scoped to a single finding with labeled metadata lines (`Severity:`, `Counterexample:`, `Expected:`, `Paths:`).
4. **`NOT ASSESSED` skip behavior** — receipts or sections marked `NOT ASSESSED` are intentionally skipped and excluded from the harvested scar pack so unverified items never pollute benchmark ground truth.
