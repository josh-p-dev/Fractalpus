# `scripts/speculative_race.py`

## Purpose

Runs 2 or more candidate commands (optionally in separate working directories/worktrees) in parallel against an objective oracle command and records a structured JSON receipt. Uses Python's standard library only.

## CLI Usage

```bash
python scripts/speculative_race.py \
  --candidate fast::python solve_fast.py \
  --candidate worktree-b::/path/to/worktree::python solve_b.py \
  --oracle "pytest tests/test_solution.py" \
  --timeout 120 \
  --max-workers 4 \
  --json-out race_receipt.json
```

### Options

- `--candidate` (repeatable, at least 2): `name::cmd` or `name::cwd::cmd`
- `--oracle`: Objective verification command executed after each candidate
- `--timeout`: Per-command timeout in seconds
- `--max-workers`: Maximum parallel worker threads/processes
- `--json-out`: Path to write the JSON receipt

## Receipt JSON Schema

Top-level keys:

| Key | Description |
| --- | --- |
| `winner` | Winning candidate name/entry, or `null` if none passed |
| `all_failed` | Boolean indicating whether every candidate failed |
| `oracle_command` | Oracle command string |
| `timestamp` | Receipt timestamp |
| `candidates` | List of per-candidate result objects |

Per-candidate keys:

| Key | Description |
| --- | --- |
| `name` | Candidate identifier |
| `cwd` | Working directory used for execution |
| `command` | Candidate command string |
| `candidate_rc` | Candidate exit code |
| `candidate_elapsed_s` | Candidate runtime in seconds |
| `candidate_timed_out` | Whether the candidate hit `--timeout` |
| `candidate_stdout_tail` | Trailing stdout from the candidate |
| `candidate_stderr_tail` | Trailing stderr from the candidate |
| `oracle_command` | Oracle command string run for this candidate |
| `oracle_rc` | Oracle exit code |
| `oracle_elapsed_s` | Oracle runtime in seconds |
| `oracle_timed_out` | Whether the oracle hit `--timeout` |
| `oracle_stdout_tail` | Trailing stdout from the oracle |
| `oracle_stderr_tail` | Trailing stderr from the oracle |
| `total_elapsed_s` | Combined elapsed time in seconds |
| `passed` | Boolean indicating whether the candidate passed |

## Exit Codes

- `0`: A winner exists (at least one candidate passed)
- `1`: No candidate passed
- `2`: Invalid arguments
