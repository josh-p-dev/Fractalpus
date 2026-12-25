# Live 3-Way Topology Race Harness

`scripts/live_topology_race.py` runs a **real (non-simulated)** 3-way engineering race between:

1. `fractalpus_4tier`
2. `flat_dag_successor`
3. `heterarchy`

Each contestant operates in an **isolated git worktree** off the exact same `--base-ref`, with a separate state directory, deterministically rotated run order, and anonymized patch IDs (`patch-<hash>`) for blind independent read-only acceptance evaluation.

## Guarantees

- **No simulation fallback:** `evidence_mode` is `"live"` only when a real patch was produced and evaluated by the independent acceptance command, and `"failed"` / `"incomplete"` otherwise. It is never `"simulated"`.
- **Lexicographic scoring:**
  1. Verified acceptance checks passed (descending)
  2. Elapsed wall-clock seconds (ascending)
  3. Total recorded cost (`worker_calls + retries + coordination + idle_waits + cleanup`, ascending)
  Failures and timeouts remain on the scoreboard.
- **Heterarchy reporting:** If `heterarchy` finishes third, the first line of the text summary is `heterarchy_finished_third: true` (and `heterarchy_finished_third: true` in JSON).
- **Blind independent acceptance:** Runs with `PYTHONPATH=""`, capturing stdout, stderr, exit code, `git diff --stat`, changed files, and per-test pytest pass/fail results.
- **Modes:**
  - `rehearsal`: Excluded from scored holdouts (e.g., `#1389`/`#1404` prompt-dependency incident).
  - `live_issue`: Scored real holdout (e.g., `#1413`).

## CLI

```bash
python scripts/live_topology_race.py \
  --repo-root <repo> \
  --base-ref <sha> \
  --spec <json> \
  --state-dir <dir> \
  [--resume] \
  [--blind-eval] \
  [--format json|text]
```

Machine-readable output includes `frontier_feedback` (`schema: "fractalpus.live_topology_race.v1"`) compatible with `scripts/octopus_cycle.py` and `scripts/possibility_frontier.py`.

## Running the First Real 3-Way Heat on `#1413`

1. Create a spec JSON (e.g., `race_1413.json`):

```json
{
  "race_id": "issue-1413-heat-1",
  "mode": "live_issue",
  "rehearsal": false,
  "rotation": 0,
  "timeout_seconds": 600,
  "acceptance_timeout_seconds": 120,
  "acceptance_cmd": ["python", "-m", "pytest", "tests/test_org_bus_model_guard.py", "-v"],
  "contestant_commands": {
    "fractalpus_4tier": ["python", "<runner_4tier.py>"],
    "flat_dag_successor": ["python", "<runner_flat_dag.py>"],
    "heterarchy": ["python", "<runner_heterarchy.py>"]
  }
}
```

2. Run the race off the pinned base commit:

```bash
python scripts/live_topology_race.py \
  --repo-root D:\Fractalpus \
  --base-ref <base_sha_for_1413> \
  --spec race_1413.json \
  --state-dir D:\Fractalpus-ops\races\issue-1413-heat-1 \
  --format text
```

3. Re-run blind acceptance only (without re-running builders):

```bash
python scripts/live_topology_race.py \
  --repo-root D:\Fractalpus \
  --base-ref <base_sha_for_1413> \
  --spec race_1413.json \
  --state-dir D:\Fractalpus-ops\races\issue-1413-heat-1 \
  --blind-eval \
  --format json
```
