# JEV Watch (`scripts/jev_watch.py`)

Scoped standing evidence watch and idempotent wake service ("`epoll` for meaning") for Fractalpus.

## 1. Architecture Overview

`jev_watch` lets multiple subscribers register standing question-pack watches over evidence sources, coalesces compatible evaluations into shared batched model calls, demultiplexes authorized answers back to each subscriber, and persists pending wake deliveries before invoking any wake callback.

It reuses existing repository primitives:
- `scripts/jev_tile_search.py`: `tile_text`, `SearchBudget` (evidence tiling and tile-level search budget tracking)
- `scripts/jev_adapter.py`: `ask_pack`, `compute_state_digest`, `is_configured` (batched question-pack execution, state digests, and offline/config detection)

## 2. Core Types (Contract C.1)

### `WatchOutcome`
Outcome states returned by watch evaluation:
- `match`
- `no_match`
- `abstain`
- `partial` (incomplete tile coverage within budget)
- `expired` (dropped before dispatch or after delayed response past `expires_utc`)
- `budget_exhausted`
- `unavailable` (offline / unconfigured without transport)

### `WatchBudget`
| Field | Default | Description |
| --- | --- | --- |
| `max_requests` | *(required)* | Maximum outbound model requests |
| `max_input_units` | *(required)* | Maximum input tokens/units |
| `max_bytes` | *(required)* | Maximum input/evidence bytes |
| `max_elapsed_ms` | *(required)* | Maximum wall-clock elapsed milliseconds |
| `max_in_flight` | `1` | Maximum concurrent in-flight requests |
| `max_retries` | `1` | Maximum retries on transient failure |

### `WatchSpec`
| Field | Default | Description |
| --- | --- | --- |
| `watch_id` | *(required)* | Unique watch identifier |
| `principal` | *(required)* | Authorized owner principal |
| `scope` | *(required)* | Evidence/authorization scope |
| `evidence_source` | *(required)* | Source identifier for watched evidence |
| `question_pack` | *(required)* | Question definitions and option order |
| `model` | *(required)* | Target model identifier |
| `rubric_version` | *(required)* | Rubric/contract version string |
| `expires_utc` | *(required)* | UTC expiry timestamp |
| `budget` | *(required)* | `WatchBudget` instance |
| `subscriber` | *(required)* | Subscriber target for wake delivery |
| `wake_predicate` | *(required)* | Predicate determining wake transitions |
| `last_cursor` | `None` | Last processed event cursor/revision |
| `verify_order` | `False` | Whether to enforce/verify option order |

### `WakeDelivery`
| Field | Description |
| --- | --- |
| `delivery_id` | Unique wake delivery identifier |
| `watch_id` | Originating watch ID |
| `subscriber` | Target subscriber |
| `evidence_ref` | Retrievable reference to the evaluated evidence |
| `evidence_revision` | Evaluated evidence revision |
| `outcome` | `WatchOutcome` value |
| `transition` | Logical wake transition identifier |
| `answer` | Caller-authorized answer payload only |
| `verification_state` | Verification status metadata |
| `acked` | Whether the delivery has been acknowledged |
| `created_utc` | UTC creation timestamp |

## 3. `WatchService` API

Constructor:
```python
WatchService(state_path, *, wake_callback=None, config_loader_fn=None)
```

| Method | Purpose |
| --- | --- |
| `register` | Register a new `WatchSpec` in persistent state |
| `inspect` | Inspect a single watch's spec, cursor, and status |
| `list_watches` | List registered watches (optionally filtered) |
| `cancel` | Cancel a watch (requires authorized `principal`; siblings unaffected) |
| `resume` | Resume a paused/cancelled watch (requires authorized `principal`) |
| `ingest_event` | Process an incoming event, coalesce compatible watches, evaluate, persist pending deliveries, and wake subscribers |
| `ack_delivery` | Mark a pending `WakeDelivery` as acknowledged |
| `replay_pending` | Return unacknowledged pending deliveries (e.g., after restart or lost ACK) |
| `metrics_snapshot` | Return a snapshot of watch, coalescing, budget, and delivery metrics |

## 4. CLI Subcommands & Exit Codes

Entry points: `build_parser()`, `main(argv=None) -> int`

| Subcommand | Description |
| --- | --- |
| `register` | Register a watch spec |
| `inspect` | Inspect a watch by ID |
| `list` | List registered watches |
| `cancel` | Cancel a watch |
| `resume` | Resume a watch |
| `ingest` | Ingest an event JSON payload |
| `ack` | Acknowledge a wake delivery |
| `replay` | Replay unacknowledged pending deliveries |

Exit codes:
- `0`: Success
- `1`: Watch error / `unavailable` / `budget_exhausted`
- `2`: Invalid CLI arguments

## 5. Key Invariants

1. **Coalescing:** Compatible watches are grouped by `(evidence_revision, scope_auth_group, model, verify_order, rubric_version, deadline_bucket)` into a single batched model call per revision. Question IDs are namespaced as `f"{watch_id}__{qid}"` with option order preserved.
2. **Demultiplexing privacy:** Each subscriber's `WakeDelivery.answer` contains only its own authorized answers plus a retrievable `evidence_ref`, never sibling watches' answers.
3. **Atomic budget reservation & reconciliation:** Budget is reserved atomically before outbound dispatch and reconciled after completion.
4. **Persistence-before-wake & exactly-once logical dedup:** Pending deliveries are persisted atomically (temp file + `os.replace`) before invoking `wake_callback`. Logical deduplication is keyed on `(watch_id, evidence_revision, transition)`.
5. **Expiry drop:** Watches are checked against `expires_utc` both before dispatch and after a response arrives; expired responses are dropped with `outcome="expired"`.
6. **Integer ID `0` safety:** Event ID presence is checked with `event.get("id") is not None`, never `bool(event.get("id"))`, so ID `0` is processed normally while missing/`None` IDs raise `ValueError`.
7. **Principal & handoff authority validation:** `cancel`, `resume`, and handoff checks validate principal authority independently of any cached answers.

## 6. Config-Gated Live Hook & Verification Status

- Live ingestion is gated behind `jev.live_hooks.watch_ingest` (default: `False`, offline).
- **Verification status:** Offline unit tests exercise coalescing, privacy, persistence, replay, deduplication, expiry, budget exhaustion, and CLI behavior. Wakeup contract edges (org_bus receipt mapping/redaction, `ack_delivery` errors and clock-skew clamp, `replay_pending` limit clamping, `metrics_snapshot` isolation, CLI missing `--state` / `inspect` errors / UTF-8 BOM spec loading) are covered by `tests/test_jev_watch_wakeup_contract.py`. **Live bus wake is unverified** in offline unit tests.

## 7. Reproducible 4-Stage Mutation Gate Commands

Use the targeted pytest cases in `tests/test_jev_watch.py` to verify both mutation gates (run baseline -> inject mutant -> confirm test fails -> revert mutant & confirm pass):

### Gate #1: Integer ID `0` (`event.get("id") is not None` vs truthiness bug)
```powershell
# 1. Baseline (expect PASS)
python -B -m pytest tests/test_jev_watch.py -k "id_zero" -q

# 2. Inject mutant in scripts/jev_watch.py: replace `event.get("id") is not None` with `bool(event.get("id"))`
# 3. Run mutant check (expect FAIL)
python -B -m pytest tests/test_jev_watch.py -k "id_zero" -q

# 4. Revert mutant and re-verify (expect PASS)
python -B -m pytest tests/test_jev_watch.py -k "id_zero" -q
```

### Gate #2: Persistence-before-wake / deduplication by `(watch_id, evidence_revision, transition)`
```powershell
# 1. Baseline (expect PASS)
python -B -m pytest tests/test_jev_watch.py -k "restart or dedup or ack" -q

# 2. Inject mutant in scripts/jev_watch.py: skip persisting pending delivery before wake_callback
#    or drop (watch_id, evidence_revision, transition) deduplication check
# 3. Run mutant check (expect FAIL)
python -B -m pytest tests/test_jev_watch.py -k "restart or dedup or ack" -q

# 4. Revert mutant and re-verify (expect PASS)
python -B -m pytest tests/test_jev_watch.py -k "restart or dedup or ack" -q
```

## 8. Rollback Condition

If `jev_watch` causes unexpected wakes, excessive budget consumption, or state corruption:
1. **Immediate disable:** Set `jev.live_hooks.watch_ingest` to `false` in config (returns service to offline/no-op live hook mode without data loss).
2. **Code rollback:** Revert the commit introducing `scripts/jev_watch.py` (and associated tests/docs) via standard `git revert`.
