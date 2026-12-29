# Meta-RSI Vitals (`scripts/org_vitals.py`)

`scripts/org_vitals.py` is a lightweight, pure-stdlib (Python 3.10+) organizational vitals and anti-dormancy checker. It verifies that enabled live engines are actually producing local receipts, catches silent config key typos before they drop hooks, reconciles an independent upstream observer against witnessed effects, checks cached backlog health without blocking on the network, and optionally flags stale `README.md` / `assets/*.svg` showcases as advisories.

## Design Guarantees & End-User Portability

- **100% repo-agnostic:** No hardcoded repository slugs, workstation paths, or project-specific SVG filenames. All inspections resolve relative to `--repo-root` (default: current working directory) and the user's own config overlays.
- **Quiet by default in `eco` / `cruise` / offline CI:** `SUBSYSTEM_DORMANT` alarms fire **only** when the user's own configuration explicitly opts in (`jev.live_hooks.<key>: true` or an active gear in `{"high", "overdrive", "full-effort", "full_effort"}`) and zero matching local receipts exist. Clean `cruise` repos return `status == "ok"`, `alarms == []`, and `health_state == "no_opportunity"` (or `"disabled"`).
- **Zero secret exposure:** Never reads, logs, or echoes `JEV_API_KEY` or any credential values.
- **Fast-path safe:** `run_vitals(..., fast_local_only=True)` performs zero subprocess calls and zero network calls, staying well under 300ms for hook startup.
- **Raw overlay preservation:** `load_raw_jev_overlay()` reads JSON directly without stripping unknown/alias keys under `jev.live_hooks` or `jev.spool_threshold_bytes`, deep-merging `jev`, `gear_state`, and `github` across (matching `scripts/config_loader.py`):
  1. `$FRACTALPUS_USER_CONFIG` (if set; overrides XDG/home user configs) or `~/.config/fractalpus/config.json` / `~/.fractalpus/config.json` (lowest precedence)
  2. `<repo_root>/.ops/ORG_CONFIG.json`
  3. `<repo_root>/.ops/fractalpus.json`
  4. `<repo_root>/.ops/fractalpus.local.json`
  5. `$FRACTALPUS_CONFIG` (highest file precedence)
  Passing `--config <path>` reads only that explicit file. Missing or corrupt JSON files are ignored gracefully.

## CLI Usage & Exit Codes

```bash
python scripts/org_vitals.py [--assert-live] [--strict-advisory] [--json] [--repo-root <path>] [--config <path>]
```

| Flag | Description |
| :--- | :--- |
| `--assert-live` | Exit with code `1` if any non-advisory alarm (`alarm` / `warning` / `error`) is present. |
| `--strict-advisory` | When combined with `--assert-live`, also treat `severity: "advisory"` findings as exit-`1` failures. |
| `--json` | Emit the full structured JSON report to stdout. |
| `--repo-root <path>` | Repository root to inspect (defaults to cwd). |
| `--config <path>` | Explicit JSON config file path (bypasses overlay discovery). |

| Exit Code | Meaning |
| :--- | :--- |
| `0` | Green (no failing alarms), or inspection mode without `--assert-live`. |
| `1` | `--assert-live` was set and one or more failing alarms (or advisories under `--strict-advisory`) were emitted. |
| `2` | Invalid CLI arguments. |

## Health States (`HEALTH_STATES`)

Every `run_vitals()` report classifies overall health into one of five mutually exclusive states:

| State | Meaning |
| :--- | :--- |
| `disabled` | Engine explicitly disabled (`jev.enabled: false`) with no required live hooks or high-effort coverage. |
| `no_opportunity` | No eligible upstream events or required live hooks have fired yet (quiet, zero false alarms). |
| `telemetry_unknown` | Upstream observer heartbeat is missing or older than `max_observer_staleness_s`; coverage cannot be trusted. |
| `degraded` | One or more active checks alarmed, or expected upstream events passed their deadline without an independent witness. |
| `healthy` | Active/required engines produced verified receipts and all due observer events were witnessed. |

## Independent Upstream Observer & Causal Chain

To survive mid-shift hook silence (where a broken hook stops writing both errors and receipts), `scripts/org_vitals.py` provides two decoupled JSONL helpers:

- **`record_eligible_event(event_id, *, revision=1, deadline_s=60.0, ops_dir=None, source="organic", now_ts=None, metadata=None)`** — appends an expected event keyed by `(event_id, revision, deadline)` to `.ops/observer_expected.jsonl`.
- **`record_witnessed_event(event_id, *, revision=1, stage="independently_witnessed_effect", deadline=None, ops_dir=None, source="organic", now_ts=None, effect_witnessed=None, valid_response=None, consumer_decision=None, metadata=None)`** — fail-open helper that appends a witnessed event record to `.ops/observer_witnessed.jsonl`.
- **`reconcile_observer_events(*, ops_dir=None, now_ts=None, observer_heartbeat_ts=None, max_observer_staleness_s=300.0)`** — compares `.ops/observer_expected.jsonl` against `.ops/observer_witnessed.jsonl`:
  - Only stages in `TERMINAL_WITNESS_STAGES` (`independently_witnessed_effect`, `witnessed`, `witnessed_effect`, `effect_witnessed`, `terminal_success`) clear an expected obligation. Non-terminal/failed rows (`attempt`, `cache_hit`, `failure`, `error`, `timeout`) or `effect_witnessed=False` NEVER clear obligations or shadow a terminal witness.
  - Missed past-deadline event (while observer metadata is fresh) -> `health_state: "degraded"` and `OBSERVER_MISSED_EVENT`.
  - Missing/stale observer heartbeat or metadata -> `health_state: "telemetry_unknown"` and `TELEMETRY_UNKNOWN`.

Every report includes:
- **`causal_chain`**: `eligible`, `attempt_or_valid_cache_hit`, `valid_response`, `consumer_decision`, `independently_witnessed_effect`.
- **`traffic_counts`**: separated buckets `synthetic_canary`, `cache_hit`, and `organic` so test canaries and cache hits never inflate organic coverage.

## Done-Audit Deduplication

To prevent Goodharting metrics with duplicate `DONE.json` writes for one goal, `dedup_done_audit_receipts(records)` deduplicates receipts strictly by:

```text
(logical_completion, scope, rubric)
```

`hooks/post_tool_use.py` persists seen keys in `.ops/done_audit_dedup.jsonl` so duplicate triggers return `dedup_skipped` without re-invoking `audit_done_receipt`.

## `HUMAN_INTERVENTION_LEDGER`

`org_vitals.HUMAN_INTERVENTION_LEDGER` encodes the four wave interventions that motivated this detector, each with `id`, `human_evidence`, `org_observable_source`, and `detector_test`:

1. `jev_dormancy_key_mismatch` — Jev dormancy / `post_tool_use_filter` key mismatch.
2. `jev_tile_search_timeout_misattribution` — `jev_tile_search` multi-tile timeout misattributed as `source=jev` + `evict_to_graveyard`.
3. `rsi_metrics_goodhart_done_json` — `rsi_metrics` Goodharted `cost_per_verified_slice` rewarding extra `DONE.json` reports on one goal.
4. `watch_wake_mode_serialized_rpc_stall` — `watch --wake-mode any` blocked on serialized remote state RPCs.

## Checks & Alarm vs Advisory Separation

| Check | Code | Severity | Fails `--assert-live`? | Trigger |
| :--- | :--- | :--- | :--- | :--- |
| `config_keys` | `CONFIG_KEY_TYPO` | `warning` | Yes | Any key under `jev.live_hooks` not in `KNOWN_LIVE_HOOK_KEYS` (which accepts `"watch"` alongside `"watch_ingest"`). |
| `jev_live` | `SUBSYSTEM_DORMANT` | `alarm` | Yes | `jev.enabled` is not `false` **and** (`active_gear` in `HIGH_EFFORT_GEARS` or any `jev.live_hooks.*` is `true`), with 0 valid recent successful receipts across `.ops/routing_ledger.jsonl`, `.ops/jev_*.jsonl`, and `.ops/done_audit_dedup.jsonl`. Recognizes nested `result.jev_status` / `result.status` (e.g. `jev_done_audit`) and `ranking_source == "jev_live"` (e.g. `jev_crosscheck_rank`). Manual `gear_shift` rows, fixture/`jev_file`/dry-run/offline/unavailable/error/skipped rows (including nested invalid statuses), and raw unclassified files under `.ops/tool_spools/` do NOT count as live healthy Jev receipts. |
| `cul_outcomes` | `CUL_ALL_ABSTAINED` / `CUL_NO_LIVE_SUCCESS` | `alarm` | Yes | When `.ops/ghost_hands_outcomes.jsonl` contains rows, `status` is `"ok"` **only** if at least one non-abstained live success exists (`cul_live_success_count >= 1`, `task_success_rate > 0.0`, and `abstention_rate < 1.0`). When all recorded rows abstained or failed, vitals emits an alarm and `--assert-live` exits non-zero. |
| `astra_coverage` | `SUBSYSTEM_DORMANT` | `alarm` | Yes | Only when `active_gear` is in `HIGH_EFFORT_GEARS` and `.ops/` has zero valid `astra_audit*.json`, non-empty `*astra*.jsonl`, or `merge_train*.json` containing `astra_audit_result`. Skipped, dry-run, disabled, stubbed, error, unavailable, or zero-pass Astra receipts do NOT count as healthy coverage. |
| `observer` | `OBSERVER_MISSED_EVENT` | `alarm` | Yes | Expected upstream event passed its deadline without an independent witness. |
| `observer` | `TELEMETRY_UNKNOWN` | `warning` | Yes | Upstream observer heartbeat/metadata is missing or stale. |
| `showcase_sync` | `SHOWCASE_STALE` | `advisory` | Only with `--strict-advisory` | Skipped when `fast_local_only=True`, no `README.md`, or not a git repo. Otherwise warns when `>= 3` `feat`/`fix` commits landed since `README.md` or `assets/*.svg` was last modified. |
| `backlog_queue` | `BACKLOG_STARVED` | `advisory` | Only with `--strict-advisory` | Strictly local/cached (no network). When `github.repo` is configured and `.ops/board_cache.json` or `.ops/backlog_state.json` reports `ready_count < min_ready`. |
| `registry_worktree_hygiene` | `REGISTRY_WORKTREE_HYGIENE` | `advisory` | Only with `--strict-advisory` | Fail-open, stdlib-only check via `check_registry_worktree_hygiene(repo_root, *, max_stale_age_s=86400.0, now_ts=None, fast_local_only=False)`. Flags corrupt/stale `.ops/*registry*.json` entries and (when `fast_local_only=False`) orphaned/prunable git worktrees; never raises on missing dirs, corrupt JSON, or git failures. |

## Evidence Maturity Ladder

Do not conflate proof stages when reporting Meta-RSI progress. Track each claim strictly at its highest receipt-backed stage:

`DETECTED` | `DECIDED` | `ENFORCED` | `TRANSFERRED` | `REPLICATED` | `ACCELERATED`

- **`DETECTED`**: Vitals or observer emits a reproducible finding/test failure from real or synthetic evidence.
- **`DECIDED`**: An explicit policy/ticket records the intended remediation and owner.
- **`ENFORCED`**: A hook, CLI gate (`--assert-live`), or CI check blocks regression automatically.
- **`TRANSFERRED`**: The same check works cleanly on an independent repo/worktree without repo-specific hardcoding.
- **`REPLICATED`**: Multiple independent shifts/waves reproduce the detection or fix reliably.
- **`ACCELERATED`**: Measured cycle-time or defect-escape reduction beats the pre-change baseline.

## Hook Wiring

- **`fractalpus doctor` (`scripts/fractalpus_cli.py`):** Runs `run_vitals(repo_root=..., fast_local_only=True)` and `check_registry_worktree_hygiene(repo_root=..., fast_local_only=True)` as advisory checks (`PASS` when clean, `WARN` on advisories/alarms/degraded/unavailable/error). Both are strictly non-blocking and never fail `doctor` or break offline runs.
- **`hooks/session_start.py`:** Calls `run_vitals(repo_root=..., fast_local_only=True)` and passes the report to `format_vitals_banner()`. Returns `""` when there are no alarms.
- **`hooks/tool_output_spooled_filter.py` & `hooks/post_tool_use.py`:** Emit live receipts under `.ops/tool_spools/` and `.ops/jev_*.jsonl` with coverage/failure metadata and deduplicated `done_audit` receipts.

## Anti-Complacency L0 Gate

```bash
python scripts/org_vitals.py --assert-live --json --repo-root <repo>
```

Use `--strict-advisory` only when you intentionally want `SHOWCASE_STALE` or `BACKLOG_STARVED` advisories to fail the gate.
