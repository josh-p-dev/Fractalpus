# SmartScripts Engine

System-1 deterministic script compilation, execution, integrity verification, and self-healing for Fractalpus workflows.

## 1. Architecture Overview

The SmartScripts Engine lives in `fractalpus/smartscripts/` and compiles repeated live workflow trajectories into deterministic, parameterised Python scripts (`vN_script.py`) with paired manifests (`vN.manifest.json`).

| Module | Responsibility |
| :--- | :--- |
| `fractalpus/smartscripts/recorder.py` | Records live workflow trajectories (`traj-*`) with per-step argv, exit codes, and wall-clock latency. |
| `fractalpus/smartscripts/compiler.py` | Compiles recorded trajectories into versioned `vN_script.py` + `vN.manifest.json` artifacts with SHA-256 checksums. |
| `fractalpus/smartscripts/runtime.py` | Executes compiled System-1 scripts, verifies integrity before execution, and records execution receipts. |
| `fractalpus/smartscripts/healer.py` | Detects deterministic failures during System-1 execution and repairs/promotes a new version (`vN+1`) when `auto_heal=True`. |
| `fractalpus/smartscripts/__main__.py` | CLI entrypoint (`python -m fractalpus.smartscripts`). |
| `fractalpus/smartscripts/__init__.py` | Public package exports for the SmartScripts Engine. |
| `fractalpus/skill_compiler.py` | Backward-compatibility shim re-exporting legacy `skill_compiler` symbols onto `fractalpus.smartscripts`. |

## 2. CLI Quickstart

Run via `python -m fractalpus.smartscripts <subcommand>`:

- `record` — Record a complete workflow trajectory in a single invocation.
- `record-start` — Begin a multi-step trajectory recording session.
- `record-step` — Append a step (argv, exit code, timing) to an active recording session.
- `record-finish` — Finalize an active recording session and persist the trajectory.
- `compile` — Compile recorded trajectories into a versioned System-1 script and manifest.
- `list` — List compiled SmartScripts skills and active versions.
- `inspect` — Inspect a compiled skill's manifest, version history, and integrity status.
- `run` — Execute a compiled SmartScript (with optional `--auto-heal`).
- `rollback` — Roll back the active version pointer of a compiled skill (e.g. `v2 -> v1`).
- `stats` — Display execution counts, hit/miss/healed metrics, and latency/token summaries.

## 3. Safety Rails & Integrity Verification

1. **SHA-256 Tamper Rejection:** Before executing any compiled skill, `runtime.py` verifies the SHA-256 digests of `vN_script.py` and `vN.manifest.json`. Any mismatch aborts execution.
2. **Strict `live_execution` Provenance Gating:** Compilation and execution enforce `live_execution` provenance so synthetic or unverified trajectories cannot be promoted as trusted System-1 skills.
3. **Step Safety Validation (`validate_step_safety`):** Rejects unsafe step definitions including `shell=True`, `eval`/`exec` invocations, and empty `argv` lists.

## 4. Live Dogfood Receipts

End-to-end dogfooding of workflow `repo_hygiene_and_status_check` (3 steps: `git rev-parse --abbrev-ref HEAD`, `python <worktree>/scripts/check_public_hygiene.py`, `python -m pytest -q <target_test>`) in `<sandbox>`:

### Recorded Live Trajectories
- **Run 1 (`traj-c3d8e69b5770`, `target_test=test_alpha.py`):** `succeeded=true`, `wall_latency_ms=5787.92`
- **Run 2 (`traj-73034ca9f189`, `target_test=test_beta.py`):** `succeeded=true`, `wall_latency_ms=6154.09`
- **Average recorded live latency:** `5971.01 ms`

### Compilation
- **Skill:** `skill_id=repo-hygiene-and-status-check`, `version=1`, `step_count=3`
- **Artifact:** `v1_script.py` (`90` lines, SHA-256 prefix `209f3cbf9b6c4ae5`)

### System-1 Execution, Auto-Heal & Rollback
- **System-1 `v1`:** receipt `aca1123d783d49c48a12126e0ff5ecc0`, `execution_mode=system1`, `hit_or_miss=hit`, `exit_code=0`, `latency_ms=5553.38`, `tokens_used=0`
- **Injected Failure (`target_test=test_missing_injected_failure.py`, exit code `4`) + `auto_heal=True`:** receipt `7f01556bea2741ba89d1cf4ef10d6451`, `execution_mode=system1_healed`, `hit_or_miss=healed`, `healed_to_version=2`, `exit_code=0`, `latency_ms=8019.55`, `tokens_used=0`
- **System-1 `v2`:** receipt `0c676943b2e94dc5adddb5ba82489816`, `execution_mode=system1`, `hit_or_miss=hit`, `exit_code=0`, `latency_ms=6127.61`, `tokens_used=0`
- **Rollback (`v2 -> v1`):** `active_version_after_rollback == 1`; history: `compiled (v1) -> healed (v2) -> rollback (2 -> 1)`

### Before / After Comparison
- **Tokens:** `0` tokens used on System-1 runs and deterministic repair (`baseline_tokens_saved=0` because pure shell steps had `avg_tokens_used=0`).
- **Latency:** `5971.01 ms` recorded avg vs `5553.38 ms` System-1 `v1` (`-417.63 ms` / ~7% faster) vs `8019.55 ms` heal run (`+2048.54 ms` one-time overhead) vs `6127.61 ms` System-1 `v2`.
