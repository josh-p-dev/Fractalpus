---
name: peer-reviewer
description: Run unified cross-harness peer reviews (fractalpus peer-review /. Scripts/peer_reviewer.py) using claude-code or codex with 1-pass-per-PR caps, automatic small/doc-only diff skips, and graceful degradation. (Fractalpus)
disable-slash-command: true
---

# `[peer-reviewer](slashCommand;peer-reviewer)` — Cross-Family Verification, Rev-60 Cap & Auto-Scar Immunity

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Dispatch scoped, single-pass, cross-family (`gpt-6.3-astra` / Codex and `claude-code`) reviews at high-leverage decision boundaries — architectural planning, PR verification, security/concurrency audits, and root-cause forensics — via `fractalpus peer-review` (`scripts/peer_reviewer.py`), feeding confirmed catches directly into **Auto-Scar immune compilation** (`fractalpus verify-falsify --compile-graveyard`).

## 1. Configuration (`.ops/fractalpus.json`)
Configure cross-harness peer reviewers under `peer_reviewers` in `.ops/fractalpus.json` (cleanly separated from `banned_models`, so opting into cross-harness review never alters primary orchestration model bans). Models resolve dynamically via `scripts/config_loader.py` (never hardcode model slugs in callers):
```json
{
  "peer_reviewers": {
    "max_passes_per_pr": 1,
    "auto_leverage_when_enabled": true,
    "codex": {
      "enabled": true,
      "cli": "codex",
      "default_model": "<resolved-from-config_loader>",
      "effort": "auto"
    },
    "claude_code": {
      "enabled": false,
      "cli": "claude",
      "default_model": "<resolved-from-config_loader>",
      "effort": "auto"
    }
  }
}
```
External peer reviewers default to `enabled: false` in stock configs (zero silent external API calls); once enabled, leverage proactively at architectural, PR, security/concurrency, and forensics boundaries.

## 2. Verified CLI Usage (`fractalpus peer-review` / `scripts/peer_reviewer.py`)
```bash
# Enable / inspect / explain / disable configured peer-review harnesses
fractalpus peer-review enable codex
fractalpus peer-review enable claude-code
fractalpus peer-review explain
fractalpus peer-review status
fractalpus peer-review disable

# Run 1-pass PR peer review (enforces .ops/peer_review_ledger.jsonl 1-pass cap)
fractalpus peer-review run --scope pr

# Direct Python invocation with explicit PR/base/JSON receipt
python -X utf8 "<PLUGIN_ROOT>/scripts/peer_reviewer.py" --status --json
python -X utf8 "<PLUGIN_ROOT>/scripts/peer_reviewer.py" --scope pr --pr <PR_NUM> --base origin/main --json
```

## 3. Rev-82 Autonomic Triggering, Rev-60 Hard Policy & Cross-Organism Wiring
0. **Rev 82 Autonomic Brain (Zero Babysitting):** When enabled, peer review triggers automatically on non-doc / high-blast-radius Pre-PR diffs, architectural planning, concurrency/security diffs, and forensics signals via **Blood S0** diff/blast-radius checks + hosted **`jev-1.16.0` S1** `needs_astra_sniper` gating + **`$0.02/1M` DeepSeek `:floor` S2** triage — auto-enforcing the Rev-60 1-pass cap and Auto-Scar immune compilation without waiting for a human `[peer-reviewer](slashCommand;peer-reviewer)` command.
1. **Strict Rev-60 1-Pass-Per-PR Cap (`max_passes_per_pr = 1`, ledger `.ops/peer_review_ledger.jsonl`):**
   - Fix confirmed **P0** + **Pass-1 functional P1** findings with real CLI/E2E repros and **SHIP**.
   - **NEVER** block PR open or merge on Ali-round Pass-2..5 nitpick loops. Only re-invoke when a genuinely new **Bucket-A** security/safety/correctness boundary is introduced.
   - **Scar Invariant (`[scar-1b7282b02121]`):** A timed-out or skipped audit NEVER confirms a P0 fix; treat timeout as unverified, never as PASS.
2. **`E+ A- C+ N- O+` Adversarial Functional Lens:** Frame prompts as functional, high-conscientiousness, low-agreeableness (`E+ A- C+ N- O+`) reviews (avoid generic `"vulnerability hunt"` refusal triggers) that explicitly interrogate:
   - Correctness, concurrency races, state transitions, contract adherence, error handling, and Bucket-A boundaries.
   - **Live `SS-09..SS-11` perturbation compliance** (`fractalpus perturbation audit`) on any intelligent gate or Jev rubric.
   - **Anti-sandbagging & anti-hollowing** (`python -B -m fractalpus.anti_sandbag_auditor --repo . --strict`): cosmetic pass-throughs, shadow-mode neutering, invented numeric caps, `INTENT_META_SUBSTITUTION`, and `TDD_THEATER` / mock-tautologies / cement tests.
3. **Automatic Skip & Graceful Degradation (Blast-Radius & Doc-Only Gating):** Pure **docs-only** diffs auto-skip (`skip`). High-blast-radius and non-doc diffs (core runtime, `hooks/`, `bus/`, native Blood, safety, CI workflows, or other code changes) run Pass-1 cross-family review regardless of file count. Missing, unauthenticated, or timed-out harness CLIs degrade gracefully with a warning/skip receipt rather than crashing the workflow.
4. **Dual-Engine Escalation (Not Passive Review Only!):** When a peer review uncovers multi-slice fixes or needs an independent competing implementation, escalate directly to **`fractalpus astra-pool`** (`[astra-sniper](slashCommand;astra-sniper)`) to run parallel disjoint headless Codex worktree builders governed by RAM/CPU headroom.
5. **Auto-Scar Immune Compilation (`0%`-FP Guards):** Every confirmed P0/P1 peer catch compiles into a scoped, expiring immune guard (never executing findings as code!) so the entire bug family cannot recur:
   ```bash
   fractalpus verify-falsify --compile-graveyard --findings-json <review_output> --json
   fractalpus rubric-antibodies --help
   ```
   Pair with `fractalpus deliverable-qa verify` (`DeliverableQAReceiptV1`) for non-code deliverables and record `unit_verified != live_verified` honestly.
