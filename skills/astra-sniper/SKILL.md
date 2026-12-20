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
  --mode audit --effort auto --cwd "<repo_root>" \
  --prompt "Audit git diff main...HEAD for races, fallbacks, shortcuts, missing tests. PASS/FAIL, file:line, smallest fix (<= 60 lines)." \
  --output "<ops_runtime_dir>/sniper_audit.md" \
  --meta-json "<ops_runtime_dir>/sniper_audit.meta.json"
```

### B. Diff Review (`--mode review`)
Use **one** selector (`--base`, `--commit`, `--uncommitted`, or custom prompt):
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/invoke_astra_portable.py" \
  --mode review --effort auto --cwd "<repo_root>" --base main \
  --title "Adversarial PR Red-Team" \
  --output "<ops_runtime_dir>/sniper_review.md"
```

### C. Parallel Fan-Out
Run 2-3 audits as background tasks (`WaitMsBeforeAsync=500`, `NotificationTimeoutSeconds=600`). Wait reactively; never poll `~/.codex/`.

## 3. Guardrails
1. **1-pass cap:** Pass `--pass-index <n>` and `--deterministic-green` when applicable; pass-decay skips redundant passes and writes `[SKIPPED BY JEV PROPORTIONAL EFFORT GATE]`. Fix P0/P1 with tests, defer P2/P3.
2. **No full suites** in `-s read-only`; pass local receipt, inspect diffs directly.
3. **Privacy:** Exclude credentials, PII, `safety_rails.forbidden_path_patterns`.
4. **Verify citations:** Check `file:line` and rerun targeted local tests.
5. **Effort Routing (`--effort auto`):** Jev System-1 routes proportionally (`skip`/`low`/`medium`/`high`/`xhigh`), clamped by active gear (`eco` max `medium`, `cruise` max `high`, `high`/`overdrive` max `xhigh`). Override with `--force-effort <low|medium|high|xhigh|max>` to bypass pass-decay and gear clamp.
