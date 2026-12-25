# Rotation Resilience

**Issue:** `#1377` / **Epic:** `#318` (Addendum II §I.2)
**Implementation:** [`benchmarks/rotation_resilience.py`](../../benchmarks/rotation_resilience.py)
**Tests:** `tests/test_rotation_resilience.py` (test file is no longer present at that path)

## Purpose

`rotation_resilience.py` provides crash-safe, idempotent state tracking and retire-gating for conversation/shift rotations. It ensures an old conversation (`old_cid`) is never retired until its successor (`new_cid`) has booted, acknowledged the exact handoff digest, adopted all descendants, and passed smoke verification.

## Rotation Phases

Rotations advance monotonically through six phases:

1. `handoff_written` — Durable handoff artifact written with required metadata and computed `handoff_digest`.
2. `successor_booted` — Successor conversation (`new_cid`) launched and recorded in the journal.
3. `ack_recorded` — Successor ACK recorded and bound to the matching `handoff_digest` and `new_cid`.
4. `descendants_adopted` — Active descendant conversations listed in `adopted_descendants` reassigned/adopted by `new_cid`.
5. `smoke_verified` — Post-adoption smoke checks succeeded for the successor and adopted descendants.
6. `retire_allowed` — All retire guards satisfied; retiring `old_cid` is permitted (and double-retire is blocked).

## Required Handoff Fields

Every rotation journal record must include:

- `old_cid` — Conversation ID being rotated out.
- `new_cid` — Successor conversation ID taking ownership.
- `phase` — Current rotation phase from the sequence above.
- `handoff_digest` — Integrity digest of the handoff payload used to validate successor ACKs.
- `adopted_descendants` — Collection of descendant conversation IDs adopted by `new_cid`.

## Retire Guards

Retiring `old_cid` is blocked unless every guard passes:

- **Empty/incomplete handoff:** Missing or empty required fields (`old_cid`, `new_cid`, `phase`, `handoff_digest`, `adopted_descendants`) prevent advancement and retirement.
- **Missing/mismatched/stale successor ACK:** Retirement requires an ACK matching the current `new_cid` and `handoff_digest`; missing, mismatched, or stale ACKs are rejected.
- **Failed adopted-descendant smoke checks:** All adopted-descendant smoke checks must pass before entering `smoke_verified` / `retire_allowed`.
- **Double-retire protection:** Once `old_cid` has been retired, subsequent retire attempts are rejected idempotently without re-running destructive teardown.

## Durable Atomic Persistence & Idempotent Replay

- Journal updates are persisted as JSON using **temp-file write + `fsync` + `os.replace`**, guaranteeing atomic state transitions without partial/corrupt writes on crash or interruption.
- Replaying an already-completed phase or transition with matching state is **idempotent**: it preserves the recorded state without duplicating side effects or corrupting the journal.

## Interruption Recovery Behavior

| Interrupted Phase | Recovery Behavior |
| --- | --- |
| `handoff_written` | Keep handoff intact; retry booting `new_cid` (do not retire `old_cid`). |
| `successor_booted` | Resume waiting for or recording the successor ACK matching `handoff_digest`. |
| `ack_recorded` | Resume adopting remaining `adopted_descendants` onto `new_cid`. |
| `descendants_adopted` | Re-run adopted-descendant smoke checks before allowing retirement. |
| `smoke_verified` | Confirm all guards still hold and advance to `retire_allowed`. |
| `retire_allowed` | Allow single retire of `old_cid`; block any subsequent double-retire attempt. |

## Active Shift-Budget Defaults (`v3.6.0` / Rev-32)

Configured in `fractalpus.config.json` under `shift_budgets`:

| Scope | Yellow Turns | Red Turns | Notes |
| --- | --- | --- | --- |
| `L0` (`shift_budgets.by_level.L0`) | `50` | `60` | Top-level coordinator shift budget |
| Sub-L0 (`L1`, `L2`, `L3`) & default | `15` | `20` | `shift_budgets.yellow_turns` / `red_turns` and `by_level.{L1,L2,L3}` |

Compaction thresholds:
- `pcp_rotation_compactions`: `1`
- `red_compactions`: `2`

## CLI Usage

```bash
# Show available subcommands and options
python benchmarks/rotation_resilience.py --help

# Verify a rotation journal and retire guards
python benchmarks/rotation_resilience.py verify --journal <path-to-journal.json> --old-cid <cid>

# Inspect and recover an interrupted rotation journal
python benchmarks/rotation_resilience.py recover --journal <path-to-journal.json> --old-cid <cid>
```

## Running Tests

```bash
pytest tests/test_rotation_resilience.py -q
```
