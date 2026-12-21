# Velocity Telemetry (`scripts/velocity_telemetry.py`)

A stdlib-only, deterministic CLI summarizer for local PR and CI receipt data. It aggregates merge counts, CI pass/fail metrics, duration percentiles, and outputs a recommended gear-shift action.

## Supported Input Formats

Input is read from a file path or from stdin (`--input -`). Supported formats:

- **JSON list**: `[ {...}, {...} ]`
- **Wrapped JSON object**: `{"records": [...]}` or `{"receipts": [...]}`
- **Single JSON object**: `{...}`
- **JSON Lines (`.jsonl`)**: One JSON object per line

### Field Normalization

Records are normalized across common field names:

- **`merged`**: Boolean/merge indicator for counting `merge_count`.
- **`ci_status`**: CI outcome classified into `pass_count`, `fail_count`, or `unknown_count`.
- **`ci_duration_s` / `duration_ms`**: CI duration in seconds (`duration_ms` is converted to seconds).

## CLI Flags

| Flag | Description |
| --- | --- |
| `--input` | Path to input file (`.json` / `.jsonl`) or `-` for stdin. |
| `--format json\|text` | Output format (`json` or `text`). |
| `--output` | Write output to a file instead of stdout. |
| `--pretty` | Pretty-print JSON output with indentation. |
| `--scale-up-pass-rate` | Minimum pass rate threshold required to recommend `scale_up`. |
| `--scale-down-pass-rate` | Pass rate threshold at or below which `scale_down` is recommended. |
| `--scale-up-min-merges` | Minimum number of merges required to recommend `scale_up`. |
| `--max-p90-s` | Maximum allowed p90 CI duration (seconds) before triggering `scale_down`. |
| `--scale-up-max-p90-s` | Maximum p90 CI duration (seconds) allowed to recommend `scale_up`. |

### Examples

```bash
# Summarize a JSONL file as pretty JSON
python scripts/velocity_telemetry.py --input receipts.jsonl --format json --pretty

# Read from stdin and emit a text summary
cat receipts.json | python scripts/velocity_telemetry.py --input - --format text

# Write JSON output to a file with custom thresholds
python scripts/velocity_telemetry.py \
  --input receipts.json \
  --format json \
  --output summary.json \
  --scale-up-pass-rate 0.95 \
  --scale-down-pass-rate 0.70 \
  --scale-up-min-merges 5 \
  --max-p90-s 600 \
  --scale-up-max-p90-s 300
```

## Output Schema

| Field | Description |
| --- | --- |
| `total_records` | Total number of parsed input records. |
| `merge_count` | Number of records marked as `merged`. |
| `pass_count` | Number of records with a passing `ci_status`. |
| `fail_count` | Number of records with a failing `ci_status`. |
| `unknown_count` | Number of records with an unrecognized or missing `ci_status`. |
| `pass_rate` | Fraction of records passing CI. |
| `fail_rate` | Fraction of records failing CI. |
| `ci_duration_median_s` | Median CI duration in seconds. |
| `ci_duration_p90_s` | 90th-percentile CI duration in seconds. |
| `gear_shift` | Recommended action: `scale_down`, `scale_up`, or `hold`. |

## Gear-Shift Decision Rules

- **`scale_down`**: Recommended when the pass rate falls to or below `--scale-down-pass-rate`, or when `ci_duration_p90_s` exceeds `--max-p90-s`.
- **`scale_up`**: Recommended when `pass_rate` meets `--scale-up-pass-rate`, `merge_count` meets `--scale-up-min-merges`, and `ci_duration_p90_s` is within `--scale-up-max-p90-s`.
- **`hold`**: Recommended when neither `scale_down` nor `scale_up` criteria are met.
