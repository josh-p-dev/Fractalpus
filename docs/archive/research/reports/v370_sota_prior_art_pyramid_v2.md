# SOTA Prior-Art Pyramid v2 — Live Verification Report (`v3.7.0-dev`)

**Date:** 2026-12-25  
**Mode:** `browser` (`browser_mode="persistent_profile"`, `allow_live_browser_attach=false`)  
**Jev Synthesis:** Hosted `jev-1.16.0` (`typesafe_std_2027_0.042_per_1M_in_0_out`)  
**Target URL Set:** 28 primary URLs (OSWorld, Mind2Web, Voyager, GEPA, SWE-bench, UI-TARS, OmniParser, OS-Atlas, AutoGen, SWE-agent, Amdahl's law, and companion arXiv papers).

---

## Before vs. After (Honest Live Comparison)

| Metric | Baseline (`v3.5.0`) | Upgraded (`v3.7.0-dev`) |
| --- | --- | --- |
| `tabs_succeeded` | `28/28 OK` | `28/28 OK` (`0` failed, `0` handoff required) |
| `elapsed_s` | `46.303s` | `46.3648s` |
| `box_z_ready` (batch 1 / batch 2) | `0.10 / 0.07` | `0.10 / 0.15` |
| `prior_art_relevance` (batch 1 / batch 2) | `3.28 / 2.48` (`conf=0.64 / 0.52`) | `3.48 / 3.68` (`conf=0.57 / 0.73`) |
| `box_a_status` (batch 1 / batch 2) | — | `thin_evidence (0.19)` / `mixed_tradeoffs (0.31)` |
| `tri_state` | `escalate` | `escalate` |
| `jev_call_ids` | `["01a2ad6c-f406-7000-8def-453386b33f6c", "01a2ad6c-f498-7000-b58f-3a55ccf18090"]` | `["01a2ade2-4383-7000-8c33-418d0d63d9e4", "01a2ade2-4420-7000-8508-e2f03e85601c"]` |
| `estimated_cost_usd` | `$0.000327894` | `$0.000325206` |
| `extraction_stats` | N/A | Not emitted at top level of `research_receipt.json` on this browser-path run (`avg_nav_chrome_ratio`, `by_extractor_kind`, `total_raw_chars`, `total_extracted_chars` omitted). |

> **Honesty Note:** All Jev evaluations in both runs were executed against the hosted `jev-1.16.0` API with verifiable `jev_call_ids` and token-based `estimated_cost_usd` receipts (`typesafe_std_2027_0.042_per_1M_in_0_out`). No `.ops/` artifacts are committed.

---

## Live Bi-Temporal Refresh Proof

**Temp Ledger Path:** `<TEMP>/w11_2_bitemporal_proof/prior_art_pyramid.jsonl` (isolated temp directory; repository `.ops/` untouched).

### Seed Step (`no_jev=True`, deterministic hash seed from live `research_receipt.json`)
- Source URL: `https://arxiv.org/abs/2404.07972`
- Result: `added=1`, `unchanged=0`, `superseded=0`, `total_records=1`, `active_records=1`

```json
{
  "claim_id": "claim-779a6c6f2d3d55b6",
  "content_sha256": "67de0ec2a1cc10f1311e62cbb6994f82a2fa40bbfa331c8693f7b7288aa81057",
  "cost_provenance": "deterministic_hash_only",
  "invalid_at": null,
  "jev_call_id": null,
  "source_url": "https://arxiv.org/abs/2404.07972",
  "superseded_by": null,
  "title": "[2404.07972] OSWorld: Benchmarking Multimodal Agents for Open-Ended Tasks in Real Computer Environments",
  "valid_from": "2026-12-25T15:47:27.905232Z"
}
```

### Material Update Step (`no_jev=False`, live hosted `jev-1.16.0`)
- Result: `added=0`, `unchanged=0`, `superseded=1`, `cosmetic_only=0`, `total_records=2`, `active_records=1`
- `jev_call_ids`: `["01a2ade2-bf64-7000-a6fa-73cad9fca7a5"]`
- `estimated_cost_usd`: `$0.00002814` (`2.814e-05`)

```json
[
  {
    "claim_id": "claim-779a6c6f2d3d55b6",
    "content_sha256": "67de0ec2a1cc10f1311e62cbb6994f82a2fa40bbfa331c8693f7b7288aa81057",
    "cost_provenance": "hosted_api_receipt",
    "invalid_at": "2026-12-25T15:47:28.353238Z",
    "jev_call_id": "01a2ade2-bf64-7000-a6fa-73cad9fca7a5",
    "source_url": "https://arxiv.org/abs/2404.07972",
    "superseded_by": "claim-cc819b7bf9d05a61",
    "title": "[2404.07972] OSWorld: Benchmarking Multimodal Agents for Open-Ended Tasks in Real Computer Environments",
    "valid_from": "2026-12-25T15:47:27.905232Z"
  },
  {
    "claim_id": "claim-cc819b7bf9d05a61",
    "content_sha256": "a66f652b9194ebb9a161e63375b0666290bc8b63f967eeacbad39e1f6b330ca9",
    "cost_provenance": "hosted_api_receipt",
    "invalid_at": null,
    "jev_call_id": "01a2ade2-bf64-7000-a6fa-73cad9fca7a5",
    "source_url": "https://arxiv.org/abs/2404.07972",
    "superseded_by": null,
    "title": "[2404.07972] OSWorld: Benchmarking Multimodal Agents for Open-Ended Tasks in Real Computer Environments",
    "valid_from": "2026-12-25T15:47:28.353238Z"
  }
]
```

**Verification Checks:**
- Stale claim `invalid_at != null`: `PASS` (`2026-12-25T15:47:28.353238Z`)
- Stale claim `superseded_by == <new_claim_id>`: `PASS` (`claim-cc819b7bf9d05a61`)
- Non-empty `jev_call_id`: `PASS` (`01a2ade2-bf64-7000-a6fa-73cad9fca7a5`)
- `cost_provenance == "hosted_api_receipt"`: `PASS`

---

## Receipts vs. Deductions vs. Hypotheses

### Receipts (Directly Observed)
- All 28 primary URLs succeeded in `mode="browser"` (`browser_mode="persistent_profile"`, `allow_live_browser_attach=false`) in `46.3648s`.
- Hosted `jev-1.16.0` returned two batch receipts (`01a2ade2-4383-7000-8c33-418d0d63d9e4`, `01a2ade2-4420-7000-8508-e2f03e85601c`) totaling `$0.000325206`.
- Live bi-temporal refresh against `<TEMP>/w11_2_bitemporal_proof/prior_art_pyramid.jsonl` superseded `claim-779a6c6f2d3d55b6` with `claim-cc819b7bf9d05a61` under hosted call ID `01a2ade2-bf64-7000-a6fa-73cad9fca7a5` (`$0.00002814`).

### Deductions
- `prior_art_relevance` rose from `3.28 / 2.48` (`conf=0.64 / 0.52`) to `3.48 / 3.68` (`conf=0.57 / 0.73`), and batch-2 `box_z_ready` rose from `0.07` to `0.15`, while wall-clock time stayed flat (`46.303s` vs `46.3648s`) and hosted API cost stayed flat (`$0.000327894` vs `$0.000325206`).
- Because `tri_state` remains `escalate` (`box_z_ready` `< 0.5`), the swarm correctly avoids premature Box Z closure on a heterogeneous 28-source corpus.

### Hypotheses (Not Yet Verified)
- Emitting `extraction_stats` (`avg_nav_chrome_ratio`, `by_extractor_kind`, `total_raw_chars`, `total_extracted_chars`) directly on the browser-path `research_receipt.json` will improve observability of nav-chrome stripping on GitHub/arXiv pages.
- Deeper body extraction beyond the current snippet window on arXiv abstracts and GitHub READMEs could raise `box_z_ready` above `0.15` without exceeding the existing sub-millidollar hosted Jev cost envelope.
