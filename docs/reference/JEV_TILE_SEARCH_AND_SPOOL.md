# Jev Tile Search & Spooled Tool-Output Keep-Filter

Pure-stdlib components for agent-native semantic search over oversized tool outputs, diffs, logs, and spools while keeping hot context compact.

## 1. `scripts/jev_tile_search.py`

Semantic needle-in-a-haystack search built on top of `scripts/jev_adapter.py`:

- **Boundary-aware tiling (`tile_text`):** Splits on structural boundaries (`diff --git `, `=== `, `--- `, JSON records, `Traceback (most recent call last):`, blank lines) with configurable overlap and exact 1-based line numbers. Default tile caps stay safely inside `jev-1.16.0`'s **32k per-question / 64k per-request** context (never enables the `262k` long-context danger zone by default).
- **Atomic `SearchBudget`:** Thread-safe `max_requests`, `max_tokens`, and `max_seconds` guard checked before every Jev call. Exhaustion fails closed to deterministic token-overlap receipt extraction.
- **Two-stage search (`search_haystack`):**
  1. Stage-1 parallel `noul` screening across tiles with companion `has_relevant_match` abstention.
  2. Stage-2 targeted zoom into top hits returning exact `path:Lstart-Lend` citations.
- **Abstention:** Empty or irrelevant haystacks fail closed with `status="no_match"` and `abstained=True`.

### CLI Example

```bash
python scripts/jev_tile_search.py .ops/tool_spools/<sha256>.txt --query "AssertionError root cause" --json
python scripts/jev_tile_search.py build.log --query "exit code" --offline
```

## 2. `hooks/tool_output_spooled_filter.py`

Lossless disk spool + two-stage keep-filter for oversized tool outputs (`> 4KB` default):

1. **Content-addressed spool (`write_spool`):** Writes raw UTF-8 output to `.ops/tool_spools/<sha256>.txt` (deduplicated by SHA-256).
2. **Deterministic receipt extractor (`extract_deterministic_receipts`):** Pulls exit codes, file paths, git SHAs, PR URLs, failing assertion lines, and secret-risk hints.
3. **Two-stage keep-filter:**
   - Stage-1 Jev System-1 (`~100ms`) reuses `jev_tile_search` with `failure_root_cause`, `binding_decision_or_sha`, `is_dead_end_noise`, and `security_or_secret_risk`.
   - Stage-2 Fast LLM summarizer (`gemini-helium-low`) runs **only** on spans flagged `compress_to_receipt` (evicted noise costs 0 summarization tokens; offline/fallback uses deterministic summaries).
4. **Compact receipt card:** Returns a `~600B` summary card (`<= 650B`) + spool path so operators and agents keep ground truth on disk without polluting active context.

### CLI Example

```bash
python hooks/tool_output_spooled_filter.py --file build.log --offline
```

## 3. Zero-Human-Label Brier Calibration

`record_spool_reread_label` logs implicit ground truth to `.ops/routing_ledger.jsonl`:

- Spool **never** re-read -> `correct = 1`
- Spool re-read -> `correct = 0` (needed detail was dropped)
- When `predicted_prob` is supplied, `brier_error = (p - correct)^2` is recorded alongside the label.
