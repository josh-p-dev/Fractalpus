# Heterarchy Decision-Lease Topology (`--topology heterarchy`)

Addendum V (Epic #1227) introduces a pure-stdlib, `PYTHONPATH=""`-safe decision-lease engine in `scripts/heterarchy_lease.py` (historical/removed module reference). Instead of a permanent global hierarchy, authority is represented as a **non-transitive overlapping graph** where peers lead different domains simultaneously, and cross-domain disagreements are settled via temporary **`DecisionLease`** context managers that automatically dissolve on `__exit__`.

## Core Concepts

### 1. `AuthorityGraph`
Stores domain-scoped leadership (`domain -> leader, followers, reason`) with no global total rank.
- Methods: `set_lead(domain, leader, followers, reason="")`, `leader_for(domain)`, `leads(a, b, domain)`, `overlaps()`, `to_dict()`.
- `build_default_heterarchy_graph()` demonstrates three concurrent, non-transitive relationships:
  - `A` leads `B` on `wire_format`
  - `B` leads `A` on `crash_recovery`
  - `C` leads `A, B` on `backward_compatibility`

### 2. `Evidence` Ranking
Decisions transfer when a peer presents strictly stronger evidence:
- Kinds and scores: `both_sides_check` (`3`) > `one_sided_repro` (`2`) > `hunch` (`1`).
- `rank_key()` returns `(rank_score, digest_or_peer_id)` for deterministic comparison and tie-breaking (higher wins; ties break deterministically by digest or `peer_id`).

### 3. `DecisionLease` Lifecycle
A Python context manager (`__enter__` / `__exit__`) backed by an append-only `EventLog` (`DecisionEvent` records serialized as JSONL):
- `__enter__`: sets `council_active = True` and logs `council_formed`.
- `transfer_if_stronger(new_owner, evidence)`: compares `evidence.rank_key()` against the current owner's score. If strictly stronger, increments `generation`, records the previous owner in `previous_owners`, updates owner/score/reason, logs `lease_transferred`, and returns `True`.
- `submit_decision(actor, decision, generation=None, check_passed=True)`: rejects any former owner or stale `generation` by logging `late_decision_rejected` and raising `StaleLeaseError`. On valid submission, logs `decision_submitted` and sets `status = "resolved"` if `check_passed` is `True`.
- `expire_or_handoff(fallback_peer=None, evidence=None)`: if unresolved and no handoff has occurred yet (`handoff_used == False`) with a `fallback_peer` and transfer enabled, performs a single handoff (`handoff_used = True`, increments `generation`, logs `lease_handoff_on_expiry`) and returns `"handed_off"`. Otherwise marks `status = "blocked"`, `council_active = False`, logs `lease_blocked_on_expiry`, and returns `"blocked"`.
- `__exit__`: if `status == "resolved"`, logs `contract_published`, `dependents_woken`, and `council_dissolved`, then sets `council_active = False`. If still `"open"` or past `expires_at`, marks `status = "blocked"`, logs `council_dissolved`, and sets `council_active = False`. Never swallows exceptions (returns `False`).

### 4. Crash-the-Coronation
`run_crash_coronation(disable_authority_transfer=False)` interrupts the active owner, transfers the lease to the next strongest peer via `transfer_if_stronger`, delivers the old owner's late decision (asserting `StaleLeaseError` and `late_decision_rejected`), continues unrelated work, and dissolves the council on `__exit__`.

### 5. Ablation (`disable_authority_transfer=True`)
Disables both evidence-based transfers and expiry handoffs: `transfer_if_stronger` logs `transfer_skipped_ablation` and returns `False`, and `expire_or_handoff` skips handoff and resolves to `"blocked"`.

### 6. Event-Log Replay (`replay_decision`)
Reconstructs a crisp chronological narrative from an `EventLog`, recording who deferred to whom, what evidence changed minds, and the exact `dissolved_at` timestamp when the temporary council ceased to be necessary.

## CLI Usage

```bash
python scripts/heterarchy_lease.py [flags]
```

| Flag | Description |
| :--- | :--- |
| `--demo` | Run the default heterarchy decision-lease demonstration. |
| `--crash-test` | Run the Crash-the-Coronation fault-injection scenario. |
| `--disable-authority-transfer` | Ablation flag; disables `transfer_if_stronger` and expiry handoffs. |
| `--replay <jsonl>` | Replay an append-only event log from a JSONL file path. |
| `--json` | Emit structured JSON output to stdout. |

## JSON Output Schemas

### `--demo --json`
Returns the demo summary dictionary, including the active `AuthorityGraph`, `replay` output, and serialized `events` list.

### `--crash-test --json`
```json
{
  "valid_decisions_count": 1,
  "rejected_late_decisions": 1,
  "unrelated_work_completed": true,
  "council_active": false,
  "authority_transfer_disabled": false,
  "graph": {},
  "replay": {
    "events_count": 0,
    "question_id": "...",
    "narrative": ["..."],
    "dissolved_at": "..."
  },
  "events": [
    {
      "timestamp": "...",
      "event_type": "...",
      "question_id": "...",
      "actor": "...",
      "generation": 1,
      "details": {}
    }
  ]
}
```

### `--replay <jsonl> --json`
```json
{
  "events_count": 0,
  "question_id": "...",
  "narrative": ["..."],
  "dissolved_at": "..."
}
```

## Running Tests

```bash
PYTHONPATH="" python -m pytest tests/test_heterarchy_lease.py -v
```
