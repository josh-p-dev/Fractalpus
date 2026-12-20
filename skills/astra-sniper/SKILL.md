---
name: astra-sniper
description: >-
  Dispatch scoped cross-harness peer sniper missions (models.peer_sniper) via
  Codex CLI (scripts/invoke_astra_portable.py) for PR red-teaming, eval audits,
  root-cause forensics, and multimodal QA.
---

# `/astra-sniper` — Cross-Harness Peer Sniper

Pair strict 4-tier orchestration (`L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`) with cross-harness verification (`models.peer_sniper` via `codex exec`). Canonical rules: `pcp/base.md`, `rules/AGENTS.md`.

## 1. When to Call
1. **PR Red-Team (`--mode audit|review`):** Races, silent fallbacks, shortcuts, untested paths.
2. **Eval/Graveyard Audit (`--mode audit`):** Leakage, proxy metrics, buried ideas.
3. **Multimodal QA (`--mode audit -i <image>`):** Independent eyes/ears on media/UI.
4. **Challenger (`--mode challenger`):** Alternate impl in isolated worktree (`--worktree -s workspace-write`).

> **Scope Law:** ONE falsifiable question, exact paths, `<= 60-80` lines. No multi-wave orchestration in headless `codex exec`.

## 2. Recipes (`scripts/invoke_astra_portable.py`)
Auto-discovers `codex` on `PATH`/standard dirs (zero hardcoded paths).

### A. Forensic Audit (`--mode audit`)
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/invoke_astra_portable.py" \
  --mode audit --effort auto --pass-index 1 --cwd "<repo_root>" \
  --prompt "Audit git diff main...HEAD for races, fallbacks, shortcuts, missing tests. PASS/FAIL, file:line, smallest fix (<= 60 lines)." \
  --output "<ops_runtime_dir>/sniper_audit.md" \
  --meta-json "<ops_runtime_dir>/sniper_audit.meta.json"
```

### B. Diff Review (`--mode review`)
Use **one** selector (`--base`, `--commit`, `--uncommitted`, or custom prompt):
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/invoke_astra_portable.py" \
  --mode review --effort auto --pass-index 1 --cwd "<repo_root>" --base main \
  --title "Adversarial PR Red-Team" \
  --output "<ops_runtime_dir>/sniper_review.md"
```

### C. Parallel Fan-Out
Run 2-3 audits as background tasks (`WaitMsBeforeAsync=500`, `NotificationTimeoutSeconds=600`). Wait reactively; never poll `~/.codex/`.

## 3. Guardrails
1. **Hard 1-pass cap (`max_astra_audits_per_pr = 1`):** Fix confirmed Pass-1 P0/P1s with deterministic regression tests + executable probes and ship. **NEVER** block PR open/merge on Round-2+ nitpick loops (`--pass-index 2 --deterministic-green` auto-skips; re-audit at `low` effort only on a P0 rewrite).
2. **No full suites** in `-s read-only`; pass local receipt, inspect diffs directly.
3. **Privacy:** Exclude credentials, PII, `safety_rails.forbidden_path_patterns`.
4. **Verify citations:** Check `file:line` and rerun targeted local tests.
5. **Jev Proportional Effort (`--effort auto` default — never hardcode `xhigh`):** Let `jev_gates.py` (`jev-1.16.0` System-1 `noul`, uncertainty, blast radius) + active Gear (`gear_shifting.py`) choose:
   - `skip` (`0s`): docs/SVG/mechanical diffs (`needs_astra_sniper < 0.30`) or `pass_index >= 2` with deterministic tests green.
   - `low` (`~35s`) / `medium` (`~90s`): localized diffs or `eco`/`cruise` ceiling.
   - `high` (`~3m`): core state/hook/bus diffs (`0.75–0.90` risk).
   - `xhigh` (`~8m`): **Pass-1 ONLY** on critical security/secret/concurrency forensics (`has_secret_or_leak >= 0.70` or `needs_astra_sniper >= 0.90` in `high`/`overdrive`, or explicit human `--force-effort xhigh`).
