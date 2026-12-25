# Jev Live Integration (`v3.6.0`)

Concise reference for the live Jev System-1 seams, maturity ladder, and planted-needle compression ablation.

> **Hosted-Jev Honesty:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`), strictly optional with deterministic offline parity. Only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local.

## Wired Live Seams

| Seam | Module | Capability |
| --- | --- | --- |
| Seam 1 & 2 | `scripts/jev_watch.py` | `--wake-transport org_bus` with ACK telemetry for bus-backed wakeups. |
| Seam 3 | `scripts/behavioral_crosscheck.py` | `--jev-rank` auto-wiring and `--require-live-ranking` fail-closed exit code `3`. |
| Seam 4 | `scripts/merge_train.py` | `gate_p0` default crosscheck gate policy for `>= 2` branches, live Jev transport resolution with deterministic fallback, and `.ops/routing_ledger.jsonl` adoption receipts. |
| Seam 5 | `scripts/jev_gates.py` | Lossless truncation metadata (`diff_truncated`/`diff_omitted_chars`, `contract_truncated`/`contract_omitted_chars`, `files_truncated`/`files_omitted_count`) and USD cost logging (`estimated_usd_cost`, `input_tokens`, `latency_ms`) to `.ops/routing_ledger.jsonl`. |
| Seam 5 | `scripts/jev_tile_search.py` | Live CLI (`--repo` / `--diff` / `--spool`, `--query`, `--budget-*`, `--ledger`, `--json`) with offline deterministic fallback and `.ops/routing_ledger.jsonl` cost telemetry. |

## 7-Stage Maturity Ladder

`PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> INTEGRATION_VERIFIED -> LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT`

| Capability | Current Stage | Notes |
| --- | --- | --- |
| `jev_watch.py` (`org_bus` wake + ACK) | `INTEGRATION_VERIFIED` | Pending live end-to-end run against production bus. |
| `behavioral_crosscheck.py` (`--jev-rank`) | `INTEGRATION_VERIFIED` | Fail-closed exit `3` with `--require-live-ranking`. |
| `merge_train.py` (`gate_p0` + live Jev transport) | `INTEGRATION_VERIFIED` | Wired into `run_merge_train`; pending live Jev API verification run. |
| `jev_gates.py` (truncation cues + USD ledger) | `UNIT_VERIFIED` | Covered by `tests/test_jev_gates.py` and `tests/test_jev_compression_ablation.py`. |
| `jev_tile_search.py` (live CLI + USD ledger) | `UNIT_VERIFIED` | Covered by `tests/test_jev_tile_search.py` and `tests/test_jev_compression_ablation.py`. |

## Seam 4: `merge_train.py` (`gate_p0` Crosscheck Gate)

- **`gate_p0` Default for `>= 2` Branches:** When `len(branches) >= 2` and not explicitly opted out, `run_merge_train` automatically enables crosscheck with policy `gate_p0`.
  - **Blocks** on verified cross-PR interaction failures / P0 conflicts: verdicts `interaction_detected`, `interaction_found`, `conflict`, `p0_conflict`, `failed`, `error`, `timeout`, or boolean flags `p0_conflict=True` / `interaction_detected=True` (and unrecognized verdicts).
  - **Passes** cleanly on `no_interaction_in_probes`, `skipped`, `no_probes`, `inconclusive`, and `branch_already_broken`.
- **Pairwise Multi-Branch Checking:** For `>= 2` branches, `merge_train.py` evaluates every unique pair `itertools.combinations(branches, 2)` in deterministic order, aggregates verdicts conservatively (`interaction_found` / P0 conflicts over `inconclusive_*`, and `inconclusive_*` over `no_interaction_in_probes`), and records `checked_pairs`, `pairs_checked`, and `pair_verdicts`.
- **Opt-Outs:**
  - `--crosscheck-policy advisory`: always passes; emits telemetry only.
  - `--crosscheck-policy gate`: strict mode; blocks unless verdict is `no_interaction_in_probes`.
  - `--no-crosscheck`: disables crosscheck entirely.
- **Live Jev Transport Resolution Order & Offline Retry:**
  1. `JEV_API_KEY` environment variable (non-empty, stripped).
  2. `~/.fractalpus/config.json` (`jev` section or top-level keys).
  3. When `JEV_API_KEY` / config is present and `run_crosscheck(..., jev_rank=True)` raises `TypeError`, `TimeoutError`, `OSError`, `RuntimeError`, or `ValueError`, `merge_train.py` retries offline without `jev_rank=True` before recording `ranking_mode="deterministic_fallback"`. If the offline invocation itself fails, it returns `verdict="inconclusive_env_error"` and `ranking_mode="error"`.
  4. Graceful offline deterministic fallback emits explicit receipt metadata: `jev_live` (`bool`), `ranking_mode` (`"jev_live"` | `"deterministic_fallback"` | `"error"`), and `ranking_fallback_reason`.
  - **Allowlisted `ranking_fallback_reason` Codes (Zero Raw Error/Secret Forwarding):** Upstream freeform text is never forwarded into return dicts, receipts, or `.ops/routing_ledger.jsonl`. Only allowlisted reason codes (`single_branch_or_empty`, `no_probes`, `module_unavailable`, `jev_unconfigured_offline`, `jev_transport_unavailable`, `jev_transport_error`, `jev_transport_timeout`, `jev_type_error`, `ranking_fallback`) are emitted; any unknown string maps to `"ranking_fallback"`.
  - No API key or secret is ever logged, printed, or written to receipts.
- **Routing Ledger Adoption Receipts:** Fail-open JSONL append to `<repo_root>/.ops/routing_ledger.jsonl` recording `ts_utc`, `subsystem="merge_train_crosscheck"`, `policy`, `verdict`, `passed`, `branch_count`, `pairs_checked`, `jev_live`, `ranking_mode`, `ranking_fallback_reason`, and `latency_ms` (zero secrets).

## 3-Arm Planted-Needle Ablation

`tests/test_jev_compression_ablation.py` injects deterministic decision-flipping needles past each bounded field limit:

- `max_diff_chars` (`> 4000`)
- `max_contract_chars` (`> 1200`)
- `files[50]` (index `>= 50`)

It compares three arms:

1. `uncompressed` — oracle ceiling over the full input.
2. `compressed` — `jev_gates.build_evidence_slice()` alone.
3. `compressed_plus_spool` — `build_evidence_slice()` plus bounded `jev_tile_search` reread triggered by explicit truncation cues.

Tracked metrics:

- `needle_recall_rate`: fraction of planted needles recovered.
- `decision_flip_rate`: fraction of cases whose verdict differs from the oracle.
- `silent_drop_rate`: fraction of dropped needles that lacked an explicit truncation cue.
- `reread_recovery_rate`: fraction of dropped needles recovered by spool rereads.

When truncation cues are suppressed (legacy behavior), `silent_drop_rate == 1.0` and `reread_recovery_rate == 0.0`. With explicit truncation metadata enabled, `silent_drop_rate == 0.0`, `reread_recovery_rate == 1.0`, and `decision_flip_rate` drops to `0.0` relative to `compressed` alone.
