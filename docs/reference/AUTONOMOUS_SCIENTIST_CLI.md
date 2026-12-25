# Autonomous Scientist CLI (`scripts/autonomous_scientist_cli.py`)

A lightweight, read-only-by-default CLI that closes the scientific verification loop on local engineering observations without mutating repository state.

## Overview

```
Observation JSON
  -> Falsifiable Hypotheses (ranked by eig_per_cost)
  -> Cheapest Discriminating Read-Only Probe (dry-run default)
  -> Honest Verdict + Evidence Receipt
```

Given scars, telemetry records, explicit hypotheses, or numeric observations, the CLI:

1. Normalizes input into pre-registered, falsifiable hypotheses using `PreRegisteredHypothesis`.
2. Ranks candidate hypotheses by expected information gain per unit cost (`eig_per_cost`).
3. Selects the cheapest discriminating read-only probe (dry-run unless `--execute` is passed).
4. Evaluates sequential evidence with `BettingEProcess` and emits an honest verdict paired with a SHA-256-anchored Evidence Receipt.

## CLI Flags

| Flag | Type | Default | Description |
| --- | --- | --- | --- |
| `--input` | path or `-` | `-` (stdin) | Path to observation JSON file, or `-` to read JSON from stdin. |
| `--json` | flag | `false` | Emit the full Evidence Receipt JSON to stdout. |
| `--out` | path | `None` | Write the Evidence Receipt JSON to the specified file path. |
| `--execute` | flag | `false` | Execute the selected read-only probe (must pass the strict allowlist). Default is dry-run. |
| `--probe` | string | `None` | Override the automatically selected probe with an explicit allowlisted probe name or command. |
| `--alpha` | float | `0.05` | Significance threshold for the anytime betting e-process (`e_value >= 1 / alpha`). |

## Example Invocations

### File input (dry-run default)

```bash
python scripts/autonomous_scientist_cli.py --input observations.json
```

### Stdin input with JSON output

```bash
cat observations.json | python scripts/autonomous_scientist_cli.py --input - --json
```

### Dry-run inspecting a specific allowlisted probe

```bash
python scripts/autonomous_scientist_cli.py --input observations.json --probe git_status --json
```

### Execute a safe read-only probe

```bash
python scripts/autonomous_scientist_cli.py --input observations.json --execute --probe git_status --json
```

### Save Evidence Receipt to disk

```bash
python scripts/autonomous_scientist_cli.py --input observations.json --execute --out receipt.json
```

## Input JSON Shapes

The CLI accepts a single JSON object containing one or more of the following sections:

### Scars

```json
{
  "scars": [
    {
      "id": "scar-001",
      "severity": "high",
      "message": "Timeout during concurrent subprocess wait",
      "category": "concurrency"
    }
  ]
}
```

### Telemetry `records`

```json
{
  "records": [
    {
      "duration_s": 12.4,
      "exit_code": 0,
      "lane": "worker-a"
    },
    {
      "duration_s": 98.1,
      "exit_code": 1,
      "lane": "worker-b"
    }
  ]
}
```

### Explicit `hypotheses`

```json
{
  "hypotheses": [
    {
      "id": "H1",
      "statement": "Unbounded retries cause tail latency spikes",
      "eig": 0.85,
      "cost": 1.0,
      "probe": "git_status"
    }
  ]
}
```

### Numeric `observations`

```json
{
  "observations": [0.12, 0.15, 0.91, 0.88, 0.94]
}
```

## Output Evidence Receipt Schema

| Field | Type | Description |
| --- | --- | --- |
| `schema_version` | string | Receipt schema version identifier. |
| `timestamp` | string | ISO-8601 UTC timestamp when the receipt was generated. |
| `input_sha256` | string | Hex SHA-256 digest of the raw input JSON payload. |
| `hypotheses` | array | Normalized falsifiable hypotheses ranked by `eig_per_cost`. |
| `selected_probe` | string \| null | Identifier of the cheapest discriminating read-only probe chosen. |
| `probe` | object \| null | Details of the probe (command argv, allowlist status, stdout/stderr summary if executed). |
| `executed` | boolean | `true` only when `--execute` was passed and the probe actually ran. |
| `verification_level` | string | One of `dry_run`, `probe_executed`, or `unit_verified`. |
| `verdict` | string | Honest outcome classification derived from probe output and e-process state. |
| `exit_code` | integer | Exit code of the CLI (or executed probe when applicable). |
| `summary` | string | Concise human-readable summary of findings and next step. |
| `e_value` | number \| null | Current betting e-process value computed against `--alpha`. |
| `reused_engines` | array | List of reused Fractalpus engine identifiers invoked during the run. |

## Reused Engines Map

| Engine Symbol | Role in CLI |
| --- | --- |
| `fractalpus.experiment_scientist.PreRegisteredHypothesis` | Represents and scores pre-registered, falsifiable hypotheses (`eig_per_cost`). |
| `fractalpus.anytime_scientist.BettingEProcess` | Computes anytime-valid sequential evidence (`e_value`) against `--alpha`. |
| `scripts.velocity_telemetry.summarize_records` | Aggregates telemetry `records` into summary statistics for hypothesis generation. |
| `scripts.astra_scar_harvester._infer_category` & `SEVERITY_RANK` | Classifies and ranks scar entries by category and severity. |
| `scripts._sibling_loader.load_sibling_module` | Safely loads sibling script modules without mutating `sys.path`. |

## Safety Model

- **Dry-run default:** Probes are never executed unless `--execute` is explicitly provided.
- **Strict read-only probe allowlist:** Only pre-approved, non-mutating probes may run under `--execute`. Unrecognized or mutating commands are rejected.
- **`shell=False`:** Subprocess execution uses argument lists with `shell=False` to prevent shell injection.
- **No `sys.path.insert`:** Sibling modules are loaded via `scripts._sibling_loader.load_sibling_module` rather than modifying `sys.path`.

## Honest Verification Levels

Every Evidence Receipt reports a `verification_level` reflecting what actually ran:

| Level | Meaning |
| --- | --- |
| `dry_run` | Input was parsed, hypotheses were ranked, and the cheapest probe was selected without executing it. |
| `probe_executed` | An allowlisted read-only probe actually executed with `shell=False` and produced an exit code and output. |
| `unit_verified` | Local unit tests exercised the CLI or hypothesis/e-process logic against controlled fixtures. |

None of these levels are ever conflated with `live_verified`, which requires independent verification against a live target environment.
