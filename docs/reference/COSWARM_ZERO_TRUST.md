# Coswarm Zero-Trust Contributor / PR Policy Gate

`scripts/coswarm_zero_trust_check.py` is a pure-stdlib policy gate for multi-human, zero-trust contributor and pull-request checks. It evaluates proposed diffs, changed file lists, metadata, and active lane ownership to produce a deterministic verdict before integration.

## Architecture & Reuse

The gate is implemented with the Python standard library only and **zero `sys.path` mutations**. It reuses:

- `fractalpus.oss_shield` (`scan_diff`, `scan_metadata`, `scan_paths`, `evaluate_verdict`) for secret, metadata, path, and diff scanning.
- `scripts._sibling_loader` for loading sibling modules cleanly without mutating `sys.path`.

## CLI Usage & Flags

```bash
python scripts/coswarm_zero_trust_check.py [OPTIONS]
```

| Flag | Description |
| --- | --- |
| `--diff-file PATH` | Path to a unified diff file to inspect. |
| `--files-json PATH` | Path to a JSON file containing the list of changed file paths. |
| `--files PATH [PATH ...]` | One or more changed file paths passed directly on the command line. |
| `--metadata-json PATH` | Path to a JSON file containing PR/contributor metadata for `oss_shield.scan_metadata`. |
| `--active-lanes-json PATH` | Path to a JSON file describing active lane file ownership to detect overlaps. |
| `--allow-dep-escalation` | Allow dependency changes that would otherwise trigger `DEPENDENCY_ESCALATION`. |
| `--allow-workflow-escalation` | Allow workflow/CI changes that would otherwise trigger `WORKFLOW_ESCALATION`. |
| `--escalation-mode {block,warn}` | Action to take on escalation findings (`block` or `warn`). |
| `--fail-on-warn` | Treat `warn` verdicts as failing (exit code `1`). |
| `--manifest-json PATH` | Path to a JSON manifest supplying inputs for a manifest-driven check. |
| `--output-json PATH` | Write the JSON verdict payload to the given file path. |

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | `allow`, or `warn` when `--fail-on-warn` is not set. |
| `1` | `warn` when `--fail-on-warn` is set. |
| `2` | `block`, or fail-closed input error (`INPUT_ERROR`). |

## JSON Verdict Schema

The gate emits a structured JSON verdict with the following top-level fields:

```json
{
  "verdict": "allow | warn | block",
  "reason_codes": ["..."],
  "findings": [],
  "checked_files": ["..."],
  "oss_shield_verdict": "allow | warn | block"
}
```

- `verdict`: Overall gate decision (`allow`, `warn`, or `block`).
- `reason_codes`: Deduplicated list of triggered reason codes.
- `findings`: Detailed finding records produced by policy checks and `oss_shield`.
- `checked_files`: List of files evaluated during the run.
- `oss_shield_verdict`: Underlying verdict returned by `fractalpus.oss_shield.evaluate_verdict`.

## Reason Codes

| Code | Meaning |
| --- | --- |
| `FORBIDDEN_PATH` | A changed file matches a forbidden or protected path pattern. |
| `DEPENDENCY_ESCALATION` | A change modifies dependency manifests/lockfiles without `--allow-dep-escalation`. |
| `WORKFLOW_ESCALATION` | A change modifies CI/workflow definitions without `--allow-workflow-escalation`. |
| `SYS_PATH_MUTATION` | A diff introduces a `sys.path` mutation. |
| `LANE_OWNERSHIP_OVERLAP` | Changed files overlap with an active lane listed in `--active-lanes-json`. |
| `OSS_SHIELD_*` | Findings forwarded from `fractalpus.oss_shield` (diff, metadata, or path scans). |
| `INPUT_ERROR` | Missing, unreadable, or malformed input; fails closed with exit code `2`. |

## Example Invocations

### 1. Clean check

```bash
python scripts/coswarm_zero_trust_check.py \
  --diff-file pr.diff \
  --files src/app.py docs/COSWARM_ZERO_TRUST.md \
  --metadata-json pr_metadata.json \
  --output-json verdict.json
```

### 2. Active lanes overlap check

```bash
python scripts/coswarm_zero_trust_check.py \
  --diff-file pr.diff \
  --files-json changed_files.json \
  --active-lanes-json active_lanes.json \
  --escalation-mode block \
  --fail-on-warn
```

### 3. Manifest-driven check

```bash
python scripts/coswarm_zero_trust_check.py \
  --manifest-json coswarm_manifest.json \
  --output-json verdict.json
```
