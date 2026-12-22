# Race-to-Router Ingest (`scripts/race_to_router_ingest.py`)

Pure-stdlib CLI that closes the loop between live topology race artifacts and
`scripts/dispatch_topology_router.py`'s calibration ledger.

## Schema Reuse

`scripts/race_to_router_ingest.py` imports directly from
`scripts/dispatch_topology_router.py` rather than duplicating schema definitions:

- `TOPOLOGIES`
- `ALLOWED_FEATURE_FIELDS`
- `FORBIDDEN_LEAKAGE_FIELDS`
- `LeakageError`
- `_validate_features`
- `load_ledger`
- `record_outcome`
- `evaluate_ledger`

## Zero-Leakage Contract

Dispatch-time features are loaded from (in precedence order):

1. Explicit `--features <json|@file|->`
2. `<race_dir>/features.json`
3. `<race_dir>/race_meta.json` (`features` key)
4. Minimal defaults (`files=1, shared_contracts=0, prior_art_hit=False, estimated_steps=10, risk="low"`)

All feature dicts are validated via `_validate_features(...)`. Any post-hoc
outcome field (`elapsed_seconds`, `winner`, `rank`, `outcomes`, etc.) inside
dispatch-time features raises `LeakageError` and exits non-zero. Trace files
only supply `outcomes` (`elapsed_seconds` and `passed = (tests_exit_code == 0)`
or explicit `passed` bool).

## CLI Usage

```bash
python scripts/race_to_router_ingest.py \
  --race-dir D:\Fractalpus-ops\shifts\l0_shift70\live_race_1413 \
  --ledger "$env:TEMP\race_1413_ledger.jsonl" \
  --json
```

Key flags:

- `--race-dir <path>` (required): Directory with per-topology subdirectories containing `trace.json`. Fails closed if missing or if zero valid `trace.json` entries exist.
- `--ledger <path>` (required): Target JSONL calibration ledger path.
- `--race-id <id>` / `--task-id <id>`: Record identifier (defaults to `race_dir.name`).
- `--features <json|@file|->`: Optional dispatch-time features.
- `--notes <str>`: Optional notes stored on the record.
- `--allow-overwrite`: Replace an existing entry with the same `task_id` (otherwise duplicate `task_id` fails closed).
- `--dry-run`: Validate and print the record without creating or modifying `--ledger`.
- `--json`: Pretty-print JSON output.
