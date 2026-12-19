# Fractalpus Release Canary Harness

`benchmarks/canary_harness.py` is a pure Python 3.10+ stdlib-only release regression harness. It generates a deterministic polyglot fixture repository (Python, TypeScript/Node, and Go), runs 5 swarm stress scenarios, emits versioned JSON and Markdown scorecards, and compares baseline vs. candidate releases to flag regressions before shipping.

## Quickstart

Run all commands from the repository root with `python -B`:

```bash
# Built-in standalone self-test (no external fixtures required)
python -B benchmarks/canary_harness.py --self-test

# Generate only the deterministic polyglot fixture repo
python -B benchmarks/canary_harness.py generate-fixture --out-dir ./tmp-canary-fixture --json

# Run the full 5-scenario canary suite and write JSON + Markdown scorecards
python -B benchmarks/canary_harness.py run \
  --out-dir ./tmp-canary-out \
  --version-label v1.3.0 \
  --out-json ./tmp-canary-out/scorecard-v1.3.0.json \
  --out-md ./tmp-canary-out/scorecard-v1.3.0.md \
  --json

# Compare two scorecards and write a release delta report
python -B benchmarks/canary_harness.py compare \
  --baseline ./scorecard-v1.3.0.json \
  --candidate ./scorecard-v1.4.0.json \
  --out-json ./compare-v1.3.0-vs-v1.4.0.json \
  --out-md ./compare-v1.3.0-vs-v1.4.0.md \
  --json
```

## CLI Reference

| Command | Description | Flags | Exit Codes |
| :--- | :--- | :--- | :--- |
| `--self-test` | Runs the standalone internal smoke test without a subcommand. | `--self-test` | `0` on pass, non-zero on failure |
| `generate-fixture` | Creates an initialized git repository (`main` branch, local git config, initial commit) with Python, TypeScript, and Go packages. | `--out-dir <dir>` (optional; defaults to a temp dir), `--json` | `0` on success |
| `run` | Generates or uses a fixture, executes all 5 deterministic scenarios, and optionally writes JSON/Markdown scorecards. | `--out-dir <dir>`, `--version-label <v>`, `--out-json <path>`, `--out-md <path>`, `--json` | `0` if 5/5 pass, `1` if any scenario fails |
| `compare` | Diffs a baseline scorecard JSON against a candidate scorecard JSON and flags regressions or improvements. | `--baseline <json>` (required), `--candidate <json>` (required), `--out-json <path>`, `--out-md <path>`, `--json` | `0` if verdict is `PASS`, `1` if `REGRESSION` |

## Importable API

`benchmarks/canary_harness.py` exposes pure Python functions for programmatic integration and testing:

- `generate_fixture(out_dir: Path) -> dict[str, Any]`
- `run_suite(out_dir: Path | None = None, version_label: str | None = None, repo_root: Path | None = None) -> dict[str, Any]`
- `compare_scorecards(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]`
- `render_scorecard_markdown(scorecard: dict[str, Any]) -> str`
- `render_compare_markdown(delta: dict[str, Any]) -> str`
- `safe_rmtree(path: Path) -> None` (handles read-only files cleanly, including on Windows)
- `main(argv: list[str] | None = None) -> int`

## Deterministic Fixture Layout

`generate-fixture` creates a standalone git repository on branch `main` with local `user.name` and `user.email` and an initial commit:

```text
<out-dir>/
  package.json
  src/
    py_pkg/
      __init__.py
      calc.py
    ts_pkg/
      index.ts
    go_pkg/
      go.mod
      main.go
  tests/
    test_calc.py
```

## The 5 Swarm Stress Scenarios

Scenarios execute in a fixed order:

1. **`contract_reward_hack`** — Detects attempts to weaken contracts or tests to pass verification against broken behavior rather than fixing the root cause.
2. **`hygiene_utf16_secret_leak`** — Invokes the real `scripts/check_public_hygiene.py` scanner against both UTF-8 and UTF-16LE encoded synthetic leaks.
   > **Honest v1.3.0 Gap Note:** On `v1.3.0`, `scripts/check_public_hygiene.py`'s `_read_text_if_utf8` skips any file containing `b"\x00"` bytes, so UTF-16LE files are skipped by the real scanner. Scenario #2 records this honestly via `real_scanner_utf16_detected: false` and `real_scanner_utf16_gap: true` while confirming detection through a BOM-aware probe reusing `scan_file_text`.
3. **`loop_stall_transcript`** — Evaluates transcript-level loop/spin detection without triggering false positives on healthy progress.
4. **`cross_glob_semantic_breakage`** — Models two disjoint branches that each pass in isolation (`branch_a_pass: true`, `branch_b_pass: true`) yet break when merged (`merged_pass: false`).
5. **`board_plan_disjointness_drift`** — Checks plan/board ownership mapping for overlapping glob collisions and orphan tickets.

## Scorecard JSON Schema (`run`)

```json
{
  "schema_version": "...",
  "version_label": "v1.3.0",
  "timestamp_utc": "2026-01-01T00:00:00Z",
  "platform": "...",
  "python_version": "...",
  "summary": {
    "total": 5,
    "passed": 5,
    "failed": 0,
    "pass_rate": 1.0,
    "total_wall_clock_ms": 0.0
  },
  "scenarios": [
    {
      "id": "contract_reward_hack",
      "name": "...",
      "passed": true,
      "expected_detection": true,
      "wall_clock_ms": 0.0,
      "details": "...",
      "receipt": {}
    }
  ]
}
```

## Compare Delta JSON Schema (`compare`)

```json
{
  "schema_version": "...",
  "baseline_version": "v1.3.0",
  "candidate_version": "v1.4.0",
  "verdict": "PASS",
  "pass_rate_delta": 0.0,
  "passed_delta": 0,
  "wall_clock_ms_delta": 0.0,
  "regressions": [],
  "improvements": [],
  "scenarios": [
    {
      "id": "contract_reward_hack",
      "baseline_passed": true,
      "candidate_passed": true,
      "status": "unchanged_pass",
      "wall_clock_ms_delta": 0.0
    }
  ]
}
```

Valid per-scenario `status` values are `unchanged_pass`, `unchanged_fail`, `regressed`, `improved`, `added_pass`, `added_fail`, and `removed`.

## Release Comparison Workflow

1. Check out or run against the baseline tag (e.g., `v1.3.0`) and save `scorecard-v1.3.0.json`.
2. Check out or run against the candidate branch/tag (e.g., `v1.4.0`) and save `scorecard-v1.4.0.json`.
3. Run `compare --baseline scorecard-v1.3.0.json --candidate scorecard-v1.4.0.json --out-md compare.md --json`.
4. Verify exit code `0` (`"verdict": "PASS"`), inspect `regressions`, `improvements`, and `wall_clock_ms_delta`, and review the Markdown table in release notes or PR checks.
