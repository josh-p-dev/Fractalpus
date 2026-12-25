# Heterarchy Decision Log Replay (`scripts/heterarchy_replay.py`)

`scripts/heterarchy_replay.py` is a pure-stdlib, `PYTHONPATH=""`-safe CLI tool for replaying `decision_log.jsonl` files produced by `scripts/heterarchy_lease.py` and live `heterarchy` race runs (Epic `#1227`).

It reconstructs:
1. Who knew what (`evidence_entries`)
2. Who deferred to whom (`deferrals`)
3. What changed their minds (`mind_changes`)
4. When the last manager became unnecessary (`last_manager_unnecessary_at`)
5. Any structural or protocol anomalies (`anomalies`)

It uses only the Python standard library (`argparse`, `json`, `pathlib`, `sys`, `typing`) and reuses `EVIDENCE_RANKS` from `scripts/heterarchy_lease.py` with a standalone fallback (`{"hunch": 1, "one_sided_repro": 2, "both_sides_check": 3}`).

## Usage

```bash
python -B scripts/heterarchy_replay.py <jsonl_path> [--json] [--strict]
```

### CLI Flags

| Flag | Description |
| --- | --- |
| `<jsonl_path>` | Path to the input `decision_log.jsonl` file. |
| `--json` | Emit the structured JSON report instead of the default human-readable text timeline. |
| `--strict` | Exit non-zero (`1`) if any anomaly or malformed JSONL line is detected; otherwise exit `0`. |

## Supported Event Types

The replay tool handles the exact event names emitted by `scripts/heterarchy_lease.py`:

- `council_formed` — fields: `affected_peers`, `reason`, `settling_check`
- `lease_transferred` — fields: `from_owner`, `to_owner`, `evidence_kind`, `evidence_score`, `digest`, `summary`
- `transfer_skipped_ablation` — fields: `current_owner`, `evidence_kind`, `summary`
- `late_decision_rejected` — fields: `expected_owner`, `expected_generation`, `reason`
- `decision_submitted` — fields: `check_passed`, `decision`
- `lease_handoff_on_expiry` — fields: `from_owner`, `to_owner`, `evidence_kind`
- `lease_blocked_on_expiry` — fields: `handoff_used`
- `contract_published` — fields: `decision`
- `dependents_woken` — fields: `affected_peers`
- `council_dissolved` — fields: `outcome`

Every valid JSONL event record must be a JSON object containing the required base fields: `timestamp`, `event_type`, `question_id`, `actor`, and integer `generation`.

## Output Schema (`--json`)

```json
{
  "source": "path/to/decision_log.jsonl",
  "event_count": 0,
  "evidence_entries": [],
  "deferrals": [],
  "mind_changes": [],
  "last_manager_unnecessary_at": null,
  "anomalies": []
}
```

| Key | Type | Description |
| --- | --- | --- |
| `source` | `string` | Path to the replayed `decision_log.jsonl` (or `"<string>"` when calling `replay_jsonl()` directly). |
| `event_count` | `int` | Count of parsed valid event records. |
| `evidence_entries` | `list[dict]` | Evidence submitted with `{seq, timestamp, question_id, peer, evidence_kind, evidence_score, digest, summary}`. |
| `deferrals` | `list[dict]` | Coordination handoffs/deferrals with `{seq, timestamp, question_id, event_type, actor, from_owner, to_owner, generation, reason, summary}`. Includes `council_formed`, `lease_transferred`, `lease_handoff_on_expiry`, `transfer_skipped_ablation`, and `late_decision_rejected`. |
| `mind_changes` | `list[dict]` | Ownership transfers driven by evidence with `{seq, timestamp, question_id, from_owner, to_owner, from_score, to_score, delta, evidence_kind, digest, summary}`. Scores default to `EVIDENCE_RANKS.get(evidence_kind, 0)` when `evidence_score` is omitted. |
| `last_manager_unnecessary_at` | `dict \| null` | `{seq, timestamp, question_id, event_type, generation, reason}` for the first `council_dissolved` where all active shared leases have dissolved cleanly with passing verification checks, or `null` if any lease remained unresolved, blocked, or unclosed. |
| `anomalies` | `list[dict]` | List of detected issues with `{kind, seq, line, question_id, message}`. |

## Anomaly Definitions

| Kind | Trigger |
| --- | --- |
| `malformed_jsonl` | Invalid JSON syntax, non-object JSON line, missing required base field (`timestamp`, `event_type`, `question_id`, `actor`, `generation`), or non-integer `generation`. Valid lines are still parsed. |
| `late_decision_accepted` | A `decision_submitted` event from a non-current owner or stale generation relative to the active lease's current `owner` / `generation`. |
| `expired_unresolved_lease` | A `lease_blocked_on_expiry` event, or a `lease_handoff_on_expiry` event without a subsequent resolution / `council_dissolved`. |
| `unclosed_lease` | A `council_formed` event without a matching `council_dissolved`. |

Note: `late_decision_rejected` is expected protocol behavior and is recorded under `deferrals`, **not** as an anomaly.

## Real Replay Example

```bash
python -B scripts/heterarchy_replay.py D:\Fractalpus-ops\shifts\l0_shift70\live_race_1413\heterarchy\decision_log.jsonl --json --strict
```
