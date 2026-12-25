# Graveyard Recall

`scripts/graveyard_recall.py` is a read-only Phase-1 scout brief injector and CLI that queries verified dead-ends from `.ops/graveyard.jsonl` and Astra scar evaluation packs (`scripts/astra_scar_harvester.py` schema).

It surfaces prior failures, stale entries, and known review scars before planning or implementation begins so scouts and builders do not repeat previously falsified approaches.

## CLI Usage

```bash
# Default lookup in the current repository
python scripts/graveyard_recall.py

# Target a specific repository root with path and keyword filters
python scripts/graveyard_recall.py \
  --repo-root /path/to/repo \
  --path scripts/foo.py \
  --keyword timeout

# Override input paths and output budgets
python scripts/graveyard_recall.py \
  --graveyard-path .ops/graveyard.jsonl \
  --scar-pack .ops/astra_scars.jsonl \
  --max-items 10 \
  --max-chars 4000 \
  --now-utc 2026-12-22T00:00:00Z

# Emit structured JSON instead of the XML brief block
python scripts/graveyard_recall.py --json
```

### Flags

| Flag | Description |
| --- | --- |
| `--repo-root` | Repository root directory used to resolve default input paths. |
| `--graveyard-path` | Path to the graveyard JSONL file (defaults to `.ops/graveyard.jsonl` under `--repo-root`). |
| `--scar-pack` | Path to an Astra scar eval pack following the `scripts/astra_scar_harvester.py` schema. |
| `--path` | Filter results relevant to a given file or path prefix (repeatable where supported). |
| `--keyword` | Filter results matching a keyword (repeatable where supported). |
| `--max-items` | Maximum number of matched entries to include before omitting overflow. |
| `--max-chars` | Maximum character budget for the rendered output before truncating. |
| `--now-utc` | Explicit UTC timestamp (ISO-8601) for deterministic staleness evaluation. |
| `--json` | Emit structured JSON output instead of XML-tagged brief text. |

## Output Format

In default text mode, the CLI emits a tagged `<graveyard_recall>` block that explicitly reports match, omission, and truncation counts:

```xml
<graveyard_recall total_matched="..." omitted="..." truncated="...">
  <verified_dead_ends>
    ...
  </verified_dead_ends>
  <stale_entries>
    ...
  </stale_entries>
  <astra_scars>
    ...
  </astra_scars>
  <warnings>
    ...
  </warnings>
</graveyard_recall>
```

- `<verified_dead_ends>`: Active, verified dead-ends matching the current query.
- `<stale_entries>`: Matched graveyard entries that have expired or become stale relative to `--now-utc`.
- `<astra_scars>`: Relevant scar records loaded from `--scar-pack`.
- `<warnings>`: Non-fatal diagnostics (for example, malformed lines or missing optional inputs).

## Core Invariants

- **Read-only:** Never modifies `.ops/graveyard.jsonl`, scar packs, or any repository file.
- **Zero silent truncation:** Always reports `total_matched`, `omitted`, and `truncated` explicitly when item or character caps apply.
- **Zero fabricated citations:** Only emits records and references actually read from the configured inputs.
- **Graceful exit 0:** Missing, empty, or corrupt input files produce `<warnings>` diagnostics and exit `0` rather than crashing Phase-1 scout injection.
