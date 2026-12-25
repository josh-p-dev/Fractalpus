---
name: peer-reviewer
description: >-
  Run unified cross-harness peer reviews (fractalpus peer-review /
  scripts/peer_reviewer.py) using claude-code or codex with 1-pass-per-PR
  caps, automatic small/doc-only diff skips, and graceful degradation.
---

# `/peer-reviewer` — Unified Cross-Harness Peer Review

Dispatch scoped, single-pass PR peer reviews across **`claude-code`** and **`codex`** harnesses via `fractalpus peer-review` (or `scripts/peer_reviewer.py`).

## 1. Configuration (`.ops/fractalpus.json`)

Configure enabled peer-review harnesses under `peer_reviewers` in `.ops/fractalpus.json`. External peer reviewers (`claude_code` / `codex`) default to `enabled: false` (strictly opt-in only, zero silent external API calls). This section is **separate from `banned_models`** so cross-harness peer reviewers can be opted in without altering primary orchestration model bans:

```json
{
  "peer_reviewers": {
    "max_passes_per_pr": 1,
    "skip_trivial_under_files": 4,
    "auto_leverage_when_enabled": true,
    "codex": {
      "enabled": false,
      "cli": "codex",
      "default_model": "<model-from-config>",
      "effort": "auto"
    },
    "claude_code": {
      "enabled": false,
      "cli": "claude",
      "default_model": "<model-from-config>",
      "effort": "auto"
    }
  }
}
```

## 2. CLI Usage (`fractalpus peer-review` / `scripts/peer_reviewer.py`)

### Enable / Status / Disable
```bash
# Enable peer-review for one or both harnesses
fractalpus peer-review enable --harness claude-code
fractalpus peer-review enable --harness codex

# Check configured harnesses, CLI availability, and policy state
fractalpus peer-review status

# Disable peer-review
fractalpus peer-review disable
```

### Run PR Peer Review
```bash
fractalpus peer-review run --scope pr
```
Or directly via Python:
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/peer_reviewer.py" run --scope pr
```

## 3. Guardrails & Policy
1. **Hard 1-pass cap (`max_passes_per_pr = 1`):** Never block PR open or merge on Round-2+ nitpick loops. Fix confirmed Pass-1 P0/P1 issues with real CLI/E2E repro probes (lean invariants only, no TDD slop) and ship.
2. **Automatic Skip for Small / Doc-Only Diffs:** Diffs touching **`< 4` files** or **doc-only** changes are automatically skipped (`skip`) to avoid unnecessary latency and token cost.
3. **Graceful Degradation:** If a configured harness CLI (`claude` or `codex`) is missing, unauthenticated, or times out, `peer_reviewer.py` degrades gracefully (logs a warning/skip receipt) rather than failing the workflow or blocking the PR.
4. **Prompt Framing:** Frame review prompts as **functional reviews** (correctness, edge cases, state transitions, contract adherence, error handling, and real E2E behavioral verification (flag TDD_THEATER, mock-tautologies, and count/prose change-detectors)).
