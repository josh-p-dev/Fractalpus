# Train Autopilot (`fractalpus.train_autopilot` & `scripts/merge_train.py`)

Zero-token PR autopilot, CI failure diagnosis, speculative stacking, and heartbeat stall monitoring.

## Architecture Overview

1. **`AutopilotEngine`** (`fractalpus.train_autopilot.AutopilotEngine`)
   - **Dry-run by default:** Evaluates open PRs and emits structured JSON events (`PR_MERGED` / `PR_DRY_RUN` / `PR_BLOCKED`) without mutating GitHub state. Pass `--execute` to perform live `gh pr merge` calls.
   - **Stale-CI Guard:** Compares each PR's `headRefOid` against `expected_shas` (when provided) and verifies `statusCheckRollup` entries are `COMPLETED` with `SUCCESS` / `SKIPPED` / `NEUTRAL` conclusions, blocking stale or failing heads.
   - **Disjoint File Overlap Matrix:** Parses touched files per PR and detects overlapping paths across candidate PRs before merging, preventing conflicting concurrent landings.
   - **Receipt Gate:** Supports `--require-receipt` to enforce required receipt markers in PR metadata or body.

2. **`diagnose_failed_pr`** (`fractalpus.train_autopilot.diagnose_failed_pr`)
   - **1-Hop Sniper Brief:** Inspects `gh pr view` and failing `gh run view` logs for a PR, extracts failing pytest nodeids (`failed_nodeids`) and `affected_files`, and writes `diagnosis.json` and `sniper_brief.md` to `--output-dir`.

3. **`build_speculative_stack`** (`fractalpus.train_autopilot.build_speculative_stack`)
   - **Throwaway Integration Ref:** Creates an ephemeral worktree from `--base-ref`, merges each `--branch` with `--no-ff`, and updates `--target-ref` (default `refs/heads/speculative/next`) only if all merges succeed.
   - **Fail-Closed Cleanup:** On any merge conflict or failure, runs `git merge --abort`, removes the ephemeral worktree, and returns `{"ok": false, "failed_branch": ...}` without updating `--target-ref`.

4. **`HeartbeatStallMonitor`** (`fractalpus.train_autopilot.HeartbeatStallMonitor`)
   - Tracks child worker heartbeats (`last_activity_ts`) against `stall_seconds`.
   - Emits `STALL_HEARTBEAT` alerts only for `ACTIVE` children that have exceeded the stall threshold and have no `active_descendants`, ignoring `DONE`/`COMPLETED`/`KILLED`/`CLOSED`/`MERGED` states.

---

## CLI Usage (`scripts/merge_train.py`)

### 1. Run PR Autopilot (Dry-Run vs Live)
```bash
# Dry-run single cycle for PRs matching a branch prefix
python -B scripts/merge_train.py autopilot --branch-prefix feat/ --once

# Execute live merges with required receipt
python -B scripts/merge_train.py autopilot --pr 101 --pr 102 --require-receipt borax --execute --once
```

### 2. Diagnose a Failed PR
```bash
python -B scripts/merge_train.py diagnose-pr --pr 201 --output-dir .ops/diag/pr-201
```

### 3. Build a Speculative Integration Stack
```bash
python -B scripts/merge_train.py speculative-stack --base-ref origin/main --branch feat/a --branch feat/b --target-ref refs/heads/speculative/next
```

### 4. Run Speculative Merge Train (Existing)
```bash
python -B scripts/merge_train.py run --branches feat/a feat/b --base main --json
```

### 5. Deterministic Merge Queue Drain (`scripts/merge_queue_drain.py`)
One-pass deterministic PR merge queue drain (no LLM polling/sleep loops). Evaluates each PR once and returns a structured JSON receipt categorizing PRs into `MERGED`, `IN_PROGRESS`, `FAILED`, or `BLOCKED`.

```bash
# Via Fractalpus CLI
fractalpus train drain --prs 101 102 --repo owner/name [--auto-merge] [--dry-run] [--json]

# Direct script invocation
python -B scripts/merge_queue_drain.py --prs 101,102 --repo owner/name [--auto-merge] [--dry-run]
```
