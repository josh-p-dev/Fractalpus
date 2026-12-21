# Shift Brief Cache (`scripts/shift_brief_cache.py`)

Computes and verifies content-hashed SHA-256 digests for shift brief inputs so new shifts can skip redundant re-reads when input files are unchanged.

Implementation is Python stdlib-only (`argparse`, `hashlib`, `json`, `pathlib`, `sys`).

## Usage

### `compute`

Compute a manifest from one or more input files and print JSON to stdout:

```bash
python scripts/shift_brief_cache.py compute .ops/CURRENT.md .ops/MISSION.json
```

Write the manifest to a file with `--out`:

```bash
python scripts/shift_brief_cache.py compute .ops/CURRENT.md .ops/MISSION.json --out .ops/shift_brief_cache.json
```

### `check`

Compare the current input files against a saved manifest with `--cache`:

```bash
python scripts/shift_brief_cache.py check .ops/CURRENT.md .ops/MISSION.json --cache .ops/shift_brief_cache.json
```

## JSON Schema (`shift_brief_cache/v1`)

```json
{
  "schema": "shift_brief_cache/v1",
  "digest": "<sha256-hex>",
  "files": [
    {
      "path": ".ops/CURRENT.md",
      "sha256": "<sha256-hex>",
      "bytes": 1234
    }
  ]
}
```

- `digest`: aggregate SHA-256 hex digest across all input files.
- `files`: per-file entries with `path`, `sha256`, and `bytes`.

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Success (`compute`) or cache hit (`check`). |
| `1` | Cache miss, missing input file, or missing/invalid cache manifest. |
