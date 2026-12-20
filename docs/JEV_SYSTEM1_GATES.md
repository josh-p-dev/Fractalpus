# Jev System-1 Gates

This guide describes the Fractalpus System-1 gates implemented in [jev_gates.py](file:///scripts/jev_gates.py) and backed by [jev_adapter.py](file:///scripts/jev_adapter.py).

## Canonical Adapter & Integration

- The canonical adapter module is **`scripts/jev_adapter.py`**.
- `scripts/jev_adapter.py` exports `judge_routing`, `judge_diff_risk`, and `shadow_judge` for use by `scripts/routing_bandit.py` (`_maybe_run_jev_shadow`).
- API key resolution checks, in order: `JEV_API_KEY` environment variable, `JEV_API_KEY_FILE`, `.ops/fractalpus.local.json`, and (on Windows only) user-scope `HKCU\Environment` via stdlib `winreg`. Keys are never printed, echoed, or logged.

## Dry-Run Default vs. `--live`

Every gate defaults to **dry-run** (zero network calls, using deterministic local heuristics). Pass `--live` to send a request to the Jev `/v1/systemone` endpoint:

```bash
python -B scripts/jev_gates.py smoke
python -B scripts/jev_gates.py --live smoke
python -B scripts/jev_gates.py pr-gate --files scripts/jev_adapter.py --issue-contract "Fix shadow judge contract"
python -B scripts/jev_gates.py audit-done --file path/to/DONE.json
```

## Fallback Telemetry Contract

Both `scripts/jev_adapter.py` shadow functions and `scripts/routing_bandit.py` propagate explicit telemetry on every call:

- `jev_invoked` (`bool`): whether a request attempt was actually sent.
- `jev_status` (`"ok" | "unavailable" | "invalid" | "stale"`): normalized evaluation outcome.
- `fallback_reason` (`str | None`): concise non-secret reason when falling back (for example `dry_run`, `missing_api_key`, `auth_failed`, `http_429`, or `network_error`).

## Gates & Composition Helpers

1. **Context Assembly & Rubric Builder:** `build_evidence_slice`, `noul_question`, `choice_question`, `score_question`, `compose_gate_decision` (companion `noul` guard at `> 0.70` / `< 0.30`, top-to-second choice separation, and MAD score confidence), and `aggregate_chunk_scores` (`max` for risk checks, `min` for positive checks).
2. **Pre-CI / Pre-Astra PR Gate:** evaluates `has_secret_or_leak`, `matches_issue_contract`, `slop_or_bloat_score`, and `needs_astra_sniper`.
3. **Anti-Slop `DONE.json` Receipt Auditor:** evaluates `claims_match_receipts` and `unit_only_claiming_live`.
4. **Post-Wave RSI Scar Triage:** `triage_scars` in `scripts/rsi_propose.py` deduplicates scars, ranks them by ROI, and supports optional dry-run-default Jev triage with Brier calibration logging.

## Brier Calibration Logging

`log_brier_calibration` appends compact JSONL records (`record_type: "brier_calibration"`, `gate`, `question_id`, `predicted_prob`, `outcome`, `brier_score`, `model`, `state_digest`) to `.ops/routing_ledger.jsonl`. Logging fails safely when offline or when the directory does not exist.
