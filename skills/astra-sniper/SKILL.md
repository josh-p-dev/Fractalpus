---
name: astra-sniper
description: >-
  Dispatch scoped cross-harness peer sniper missions (models.peer_sniper) via
  Codex CLI (scripts/invoke_astra_portable.py) for PR red-teaming, eval audits,
  root-cause forensics, and multimodal QA.
---

# `/astra-sniper` — Cross-Harness Peer Sniper

> **v3.0.0 Opt-In Default:** `peer_sniper_enabled: false` by default — zero silent external Claude/Codex API calls. `/astra-sniper` is strictly opt-in, and every run emits Full Jeverage hash-chained receipts.

Pair strict 4-tier orchestration (`L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`) with cross-harness verification (`models.peer_sniper` via `codex exec`). Canonical rules: `pcp/base.md`, `rules/AGENTS.md`.

> **Unified Peer-Review Parity:** For unified `claude-code` + `codex` PR peer reviews (`fractalpus peer-review` / `scripts/peer_reviewer.py`, `peer_reviewers` config in `.ops/fractalpus.json`, `< 4`-file / doc-only auto-skip, and graceful degradation), see `/peer-reviewer` (`skills/peer-reviewer/SKILL.md`). Use `/astra-sniper` for Codex-specific deep forensics, multimodal QA (`-i <image>`), and isolated `--mode challenger` worktrees.

## 1. When to Call
1. **PR Red-Team (`--mode audit|review`):** Races, silent fallbacks, shortcuts, untested paths.
2. **Eval/Graveyard Audit (`--mode audit`):** Leakage, proxy metrics, buried ideas.
3. **Multimodal QA (`--mode audit -i <image>`):** Independent eyes/ears on media/UI.
4. **Challenger (`--mode challenger`):** Alternate impl in isolated worktree (`--worktree -s workspace-write`).

> **Scope Law:** ONE falsifiable question, exact paths, `<= 60-80` lines. No multi-wave orchestration in headless `codex exec`.

## 2. Recipes (`scripts/invoke_astra_portable.py`)
Auto-discovers `codex` on `PATH`/standard dirs (zero hardcoded paths).

### A. Functional Review / Audit (`--mode audit`)
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/invoke_astra_portable.py" \
  --mode audit --effort auto --pass-index 1 --cwd "<repo_root>" \
  --prompt "Review git diff main...HEAD for correctness, edge cases, state transitions, contract adherence, error handling, and real E2E behavioral verification (flag TDD_THEATER, mock-tautologies, and count/prose change-detectors). PASS/FAIL, file:line, smallest fix (<= 60 lines)." \
  --output "<ops_runtime_dir>/sniper_audit.md" \
  --meta-json "<ops_runtime_dir>/sniper_audit.meta.json"
```

> **Prompt Framing Law (Avoid False Refusals):** Frame prompts as **functional reviews** (correctness, edge cases, state transitions, contract adherence, error handling, and real E2E behavioral verification (flag TDD_THEATER, mock-tautologies, and count/prose change-detectors)). Avoid generic `"vulnerability hunt"` / `"SSRF/origin validation"` adversarial trigger phrasing, which caused false `NOT ASSESSED` refusals on PR `#1320` v1.

### B. Diff Review (`--mode review`)
Use **one** selector (`--base`, `--commit`, `--uncommitted`, or custom prompt):
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/invoke_astra_portable.py" \
  --mode review --effort auto --pass-index 1 --cwd "<repo_root>" --base main \
  --title "Functional PR Diff Review" \
  --output "<ops_runtime_dir>/sniper_review.md"
```

### C. Parallel Fan-Out
Run 2-3 audits as background tasks (`WaitMsBeforeAsync=500`, `NotificationTimeoutSeconds=600`). Wait reactively; never poll `~/.codex/`.

## 3. Guardrails
1. **Hard 1-pass cap (`max_astra_audits_per_pr = 1`):** Fix confirmed Pass-1 P0/P1s with real CLI/E2E repro probes (lean invariants only, no TDD slop) and ship. **NEVER** block PR open/merge on Round-2+ nitpick loops (`--pass-index 2 --deterministic-green` auto-skips; re-audit at `low` effort only on a P0 rewrite).
2. **No full suites** in `-s read-only`; pass local receipt, inspect diffs directly.
3. **Privacy:** Exclude credentials, PII, `safety_rails.forbidden_path_patterns`.
4. **Verify citations:** Check `file:line` and rerun targeted local tests.
5. **Jev Proportional Effort (`--effort auto` default — never hardcode `xhigh`):** Let `jev_gates.py` (`jev-1.16.0` System-1 `noul`, uncertainty, blast radius) + active Gear (`gear_shifting.py`) choose:
   - `skip` (`0s`): docs-only/SVG/mechanical diffs (`needs_astra_sniper < 0.30`) or `pass_index >= 2` anti-nitpick decay with deterministic tests green (`max_astra_audits_per_pr = 1`).
   - `low` (`~35s`): localized non-core diffs.
   - `medium` (`~90s`): **Pass-1 core-diff effort floor (`>= medium`)** on `scripts/`, `hooks/`, `cul`, and `bus` diffs, or `eco`/`cruise` ceiling.
   - `high` (`~3m`): core state/hook/bus diffs (`0.75–0.90` risk).
   - `xhigh` (`~8m`): **Pass-1 ONLY** on critical security/secret/concurrency forensics (`has_secret_or_leak >= 0.70` or `needs_astra_sniper >= 0.90` in `high`/`overdrive`, or explicit human `--force-effort xhigh`).
6. **`astra_pass1` Receipt Surfacing:** Record the Pass-1 audit outcome (`pass` / `skip` / `fail` + meta path) as `astra_pass1` in `DONE.json` so `SessionStart` surfaces prior-pass receipts and prevents redundant Round-2+ re-audits.
