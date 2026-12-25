# CI Failure Triage (`scripts/ci_failure_triage.py`)

`scripts/ci_failure_triage.py` is a deterministic, pure-stdlib CI failure classifier and 1-hop `fractalpus bus launch-sniper` brief generator. It inspects CI log output, classifies the root failure mode using an ordered rule table, extracts anchored evidence snippets, and produces either a machine-readable JSON payload or a human-readable Markdown triage report.

## CLI Usage

### Classify a log file as JSON (default)

```bash
python scripts/ci_failure_triage.py path/to/ci.log --format json
```

`--format json` is the default, so `--format json` may also be omitted.

### Classify from stdin as Markdown

```bash
gh run view <run-id> --log-failed | python scripts/ci_failure_triage.py --stdin --format markdown
```

### Write output to a file

```bash
python scripts/ci_failure_triage.py path/to/ci.log --format json --output triage.json
```

## Failure Classes

Rules are evaluated in strict priority order. The first matching rule determines `failure_class`, `confidence`, and the default `verification_command`.

| Priority | `failure_class` | Confidence | Trigger Patterns | Default Verification Command |
| :--- | :--- | :--- | :--- | :--- |
| 1 | `oss_shield_pi001` | High | OSS shield / PI001 policy violation markers (e.g., `PI001`, `oss_shield`, forbidden path/secret shield hits) | `python scripts/ci_failure_triage.py --stdin` / repo OSS shield check |
| 2 | `module_not_found` | High | `ModuleNotFoundError`, `ImportError: No module named`, missing package/module tracebacks | `python -m pytest` (or targeted import/test check) |
| 3 | `sys_path_mutation` | High | Unexpected `sys.path` mutation or test-isolation import-path violations | `python -m pytest` on the affected test module |
| 4 | `lint_hygiene` | Medium–High | Linter, formatter, ruff/flake8, trailing whitespace, or hygiene gate failures | Relevant lint/hygiene check command |
| 5 | `timeout_flake` | Medium | `TimeoutExpired`, `timed out`, deadline/hang errors, transient CI timeout markers | Re-run the timed-out test or job command |
| 6 | `test_regression` | Medium | `AssertionError`, `FAILED `, pytest/unittest failure summaries without a higher-priority root cause | `python -m pytest <failing_test>` |
| 7 | `unknown` | Low | Fallback when no deterministic rule matches | Inspect raw CI log and narrow the failing step |

## JSON Output Schema

```json
{
  "schema_version": "1.0",
  "failure_class": "module_not_found",
  "confidence": 0.95,
  "reason": "Missing Python module or package import failure detected in CI log.",
  "matched_rule": "module_not_found",
  "evidence_snippet": "ModuleNotFoundError: No module named 'example_pkg'",
  "anchors": [
    "ModuleNotFoundError",
    "tests/test_example.py:12"
  ],
  "verification_command": "python -m pytest tests/test_example.py",
  "sniper_brief": "Fix module_not_found in tests/test_example.py (< 4 files) and verify with: python -m pytest tests/test_example.py"
}
```

### Field Reference

- `schema_version` (`string`): Output schema version identifier.
- `failure_class` (`string`): One of `oss_shield_pi001`, `module_not_found`, `sys_path_mutation`, `lint_hygiene`, `timeout_flake`, `test_regression`, or `unknown`.
- `confidence` (`number`): Deterministic confidence score for the matched rule.
- `reason` (`string`): Concise explanation of why the failure was classified this way.
- `matched_rule` (`string`): Rule identifier that triggered the classification.
- `evidence_snippet` (`string`): Short excerpt from the CI log surrounding the matched error.
- `anchors` (`string[]`): Extracted identifiers (paths, line references, error codes, or test names) to pinpoint the fix.
- `verification_command` (`string`): Default command to reproduce or verify the fix locally.
- `sniper_brief` (`string`): Ready-to-use brief for a 1-hop sniper fixup.

## Markdown Output Structure

When invoked with `--format markdown`, the tool renders a compact triage summary with sections for:

1. **Classification Header**: `failure_class`, `confidence`, and `matched_rule`.
2. **Reason**: One-line summary of the root cause.
3. **Anchors**: Bullet list of extracted file/line/code anchors.
4. **Evidence Snippet**: Fenced code block containing the relevant CI log excerpt.
5. **Verification Command**: Fenced command block to verify the fix.
6. **Sniper Brief**: Copy-ready 1-hop brief for `fractalpus bus launch-sniper`.

## Integration with `fractalpus bus launch-sniper`

For deterministic CI/test fixups touching **fewer than 4 files**, use the 1-hop sniper fast path instead of spinning up a multi-tier `L2 -> L3 -> worker` chain:

```bash
fractalpus bus launch-sniper \
  --slot "sniper_<failure_class>" \
  --title "CI triage: <failure_class>" \
  --brief-file ".ops/shifts/sniper_<failure_class>/brief.md" \
  --sniper-file "<target-file>"
```

Pair the generated `sniper_brief` and `verification_command` so the sniper conversation boots once, applies the targeted fix, runs the verification command, pushes the fixup, and auto-archives on completion.
