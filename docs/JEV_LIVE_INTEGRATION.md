# Jev Live Integration

Concise reference for the live Jev System-1 seams, maturity ladder, and planted-needle compression ablation.

## Wired Live Seams

| Seam | Module | Capability |
| --- | --- | --- |
| Seam 1 & 2 | `scripts/jev_watch.py` | `--wake-transport org_bus` with ACK telemetry for bus-backed wakeups. |
| Seam 3 | `scripts/behavioral_crosscheck.py` | `--jev-rank` auto-wiring and `--require-live-ranking` fail-closed exit code `3`. |
| Seam 5 | `scripts/jev_gates.py` | Lossless truncation metadata (`diff_truncated`/`diff_omitted_chars`, `contract_truncated`/`contract_omitted_chars`, `files_truncated`/`files_omitted_count`) and USD cost logging (`estimated_usd_cost`, `input_tokens`, `latency_ms`) to `.ops/routing_ledger.jsonl`. |
| Seam 5 | `scripts/jev_tile_search.py` | Live CLI (`--repo` / `--diff` / `--spool`, `--query`, `--budget-*`, `--ledger`, `--json`) with offline deterministic fallback and `.ops/routing_ledger.jsonl` cost telemetry. |

## 7-Stage Maturity Ladder

`PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> INTEGRATION_VERIFIED -> LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT`

| Capability | Current Stage | Notes |
| --- | --- | --- |
| `jev_watch.py` (`org_bus` wake + ACK) | `INTEGRATION_VERIFIED` | Pending live end-to-end run against production bus. |
| `behavioral_crosscheck.py` (`--jev-rank`) | `INTEGRATION_VERIFIED` | Fail-closed exit `3` with `--require-live-ranking`. |
| `jev_gates.py` (truncation cues + USD ledger) | `UNIT_VERIFIED` | Covered by `tests/test_jev_gates.py` and `tests/test_jev_compression_ablation.py`. |
| `jev_tile_search.py` (live CLI + USD ledger) | `UNIT_VERIFIED` | Covered by `tests/test_jev_tile_search.py` and `tests/test_jev_compression_ablation.py`. |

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
