# Wave 17 Honesty Ladder Receipt (`#1226` / `W17a`–`W17c`)

- **Epic:** `#1226` (`[MEGA-EPIC Q]` — CUL Dogfooding)
- **Branch:** `docs/w18c-wave17-honesty-ladder`
- **Timestamp (UTC):** `2026-12-21T22:15:36Z`
- **Honesty Scope:** Records the exact Wave 17 receipts across `live_verified`, `unit_verified`, and `docs_verified`. Clearly preserves the `jev_tile_search` `ImportError` finding in `fractalpus/cul/visual_qa_engine.py:42` and that `W17a` ran headless Edge (`msedge.exe --headless=new`) while the Rust DXGI `cul_cli` binary was unavailable.

## 1. Wave 17 Summary (Honesty Ladder)

| Item | Status / PR / Commit | Scope | Honesty Level | Exact Receipt |
| --- | --- | --- | --- | --- |
| **`W17a`** — Live CUL visual QA dogfood receipt | Branch `docs/w17a-cul-vqa-receipt` @ `1361952`; PR `#1268` (**MERGED** `14b3f64`) | [`receipts/w17a_cul_vqa_receipt.md`](./receipts/w17a_cul_vqa_receipt.md) (`docs/cul/Fractalpus-CUL-Lab.html`) | `live_verified` | `foreground_stolen=false`, `console_errors=0`, screenshot `1280x720` (`76,489` bytes, `987.65ms` headless Edge), `assertions=8/8`, `elements_indexed=69`, `element_store_p99_ms=0.6532`, `kill_switch_fail_closed_verified=true`, finding: `jev_tile_search` `ImportError` in `fractalpus/cul/visual_qa_engine.py:42` |
| **`W17b`** — Content-hashed scout cache with TTL | PR `#1267` (`b28a6f9`) | Scout cache with content-hash keying and TTL | `unit_verified` | `13 passed in 1.74s` |
| **`W17c`** — Wave 16 Honesty Ladder receipt doc | PR `#1265` (**MERGED** `5c75093`) | [`WAVE_16_HONESTY_LADDER_RECEIPT.md`](./WAVE_16_HONESTY_LADDER_RECEIPT.md) | `docs_verified` (merged) | Wave 16 receipts indexed (`W16a` live fallback, `W16b` PR `#1260`, `W16c` PR `#1259`) |

## 2. Honesty Ladder Distinction

- **`live_verified` (`W17a` / `docs/w17a-cul-vqa-receipt` @ `1361952`, PR `#1268` merged `14b3f64`):** Real headless Microsoft Edge screenshot capture (`1280x720`, `76,489` bytes, `987.65ms`, `console_errors=0`, `foreground_stolen=false`) and real `fractalpus cul visual-qa --vision-mode dom-only` assertions (`8/8`, `elements_indexed=69`, `element_store_p99_ms=0.6532`, `kill_switch_fail_closed_verified=true`). Preserves the dogfood finding: `ImportError` on `jev_tile_search` at `fractalpus/cul/visual_qa_engine.py:42` when `PYTHONPATH` is not set to repo root.
- **`unit_verified` (`W17b` / PR `#1267`, `b28a6f9`):** Content-hashed scout cache with TTL (`13 passed in 1.74s`).
- **`docs_verified` (`W17c` / PR `#1265`, merged `5c75093`):** Wave 16 Honesty Ladder receipt doc ([`WAVE_16_HONESTY_LADDER_RECEIPT.md`](./WAVE_16_HONESTY_LADDER_RECEIPT.md)).

## 3. Rollback Condition

All changes in this receipt are strictly scoped to `docs/cul/**`. To roll back, revert this commit/PR.
