# Cockpit Latency & Visual-Diff Oracle (`scripts/cockpit_latency_diff.py`)

A zero-network, stdlib-only, deterministic oracle for comparing before/after Swarm Cockpit probe JSON snapshots. It detects both **latency regressions** and **visual/structural diffs** (plus added or removed probes) across CI runs and local checks.

## CLI Usage

```bash
python scripts/cockpit_latency_diff.py \
  --before before.json \
  --after after.json \
  --max-regression-ms 25 \
  --max-regression-pct 15 \
  --json \
  --out diff_report.json
```

### Flags

| Flag | Description |
| --- | --- |
| `--before <path>` | Path to the baseline probe JSON snapshot. |
| `--after <path>` | Path to the candidate probe JSON snapshot. |
| `--max-regression-ms <float>` | Maximum allowed absolute latency increase in milliseconds. |
| `--max-regression-pct <float>` | Maximum allowed relative latency increase in percent. |
| `--json` | Emit machine-readable JSON output to stdout. |
| `--out <path>` | Optional file path to write the JSON report. |

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Clean — no latency regressions or removed probes. |
| `1` | Regression detected or one or more probes were removed. |
| `2` | Invalid input (missing file, unreadable JSON, or unsupported snapshot shape). |

## Supported Snapshot Shapes

The oracle normalizes probe entries from any of the following JSON structures:

1. **Dict-of-timings:** `{ "probe_name": 12.3, ... }`
2. **Wrapper dict:** `{ "probes": { ... } }` (or wrapper object containing a map/list of probe entries)
3. **Dict-of-objects:** `{ "probe_name": { "latency_ms": 12.3, "dom_hash": "...", ... }, ... }`
4. **List-of-samples / snapshots:** `[ { "name": "probe_name", "latency_ms": 12.3, ... }, ... ]`

## Visual-Diff Hash Fields & Statuses

When present on a probe object, the following hash fields are compared between baseline and candidate:

- `screenshot_sha256`
- `dom_hash`
- `svg_hash`
- `payload_sha256`

Each probe receives one of four diff statuses:

- `match` — present in both snapshots with identical hash fields.
- `changed` — present in both snapshots with at least one differing hash field.
- `added` — present only in `--after`.
- `removed` — present only in `--before` (triggers exit code `1`).

## Example JSON Output Schema

```json
{
  "ok": false,
  "before": "before.json",
  "after": "after.json",
  "thresholds": {
    "max_regression_ms": 25.0,
    "max_regression_pct": 15.0
  },
  "summary": {
    "total": 2,
    "match": 1,
    "changed": 0,
    "added": 0,
    "removed": 1,
    "regressions": 1
  },
  "probes": [
    {
      "name": "cockpit_render",
      "status": "match",
      "before_ms": 40.0,
      "after_ms": 42.5,
      "delta_ms": 2.5,
      "delta_pct": 6.25,
      "regression": false,
      "hashes": {
        "screenshot_sha256": { "status": "match", "before": "...", "after": "..." }
      }
    }
  ]
}
```
