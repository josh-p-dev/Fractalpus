---
name: astra-sniper
description: >-
  Dispatch scoped cross-harness peer sniper missions (model configured via
  models.peer_sniper in fractalpus.config.json) using local Codex CLI
  (scripts/invoke_astra_portable.py) for adversarial PR red-teaming, eval/data
  leakage audits, root-cause forensics, and independent multimodal QA.
---

# `/astra-sniper` — Portable Cross-Harness Peer Sniper Protocol

Pair your primary `L0`/`L1`/`L2`/`L3` `/swarm` orchestration with independent **cross-harness peer verification** (`models.peer_sniper` in `fractalpus.config.json`, invoked via `codex exec`) to catch blind spots, confirmation bias, and monkey's-paw shortcuts across model families.

---

## 1. When to Call the Peer Sniper (Scoped Missions Only)
1. **Adversarial PR / Diff Red-Team (`--mode audit` or `--mode review`):** Catch races, silent fallbacks, capability-cutting shortcuts, schema mismatches, and untested error branches.
2. **Benchmark / Eval-Leakage & Graveyard Re-Audit (`--mode audit`):** Catch split overlap, target leakage, proxy metrics, and prematurely buried hypotheses.
3. **Second-Opinion Native Multimodal QA (`--mode audit` with `-i <image>` or media path):** Obtain an independent model family's eyes/ears alongside your primary multimodal reader.
4. **Competing Design Challenger (`--mode challenger`):** Strictly when testing an alternate implementation inside an isolated managed git worktree (`--worktree -s workspace-write`).

> **Scope Law:** Give the sniper ONE falsifiable question, exact file/diff/artifact paths, and a `<= 60-80` line output budget. Never ask headless `codex exec` to orchestrate multi-wave campaigns.

---

## 2. Canonical Dispatch Recipes (`scripts/invoke_astra_portable.py`)

Always invoke through `invoke_astra_portable.py` (auto-discovers `codex` on `PATH` and standard install dirs — zero hardcoded machine paths!):

### A. Read-Only Forensic / Custom-Rubric Diff Audit (`--mode audit`, default)
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/invoke_astra_portable.py" \
  --mode audit \
  --effort high \
  --cwd "<repo_root>" \
  --prompt "Run git diff main...HEAD and audit for races, silent fallbacks, anti-lobotomy shortcuts, and missing tests. Lead with PASS/FAIL, numbered file:line receipts, strongest blind spot, and smallest fix (<= 60 lines)." \
  --output "<ops_runtime_dir>/sniper_audit.md" \
  --meta-json "<ops_runtime_dir>/sniper_audit.meta.json"
```

### B. Standard Branch/Commit Diff Review (`--mode review`)
`codex exec review` accepts **strictly ONE** mutually exclusive target selector (`--base`, `--commit`, `--uncommitted`, OR a custom prompt alone):
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/invoke_astra_portable.py" \
  --mode review \
  --effort high \
  --cwd "<repo_root>" \
  --base main \
  --title "Adversarial PR Red-Team" \
  --output "<ops_runtime_dir>/sniper_review.md"
```

### C. Parallel Fan-Out & Zero Polling
- Run 2-3 independent audits concurrently via separate background tasks (`WaitMsBeforeAsync=500`, `NotificationTimeoutSeconds=600`). Wait reactively for completion — never poll `~/.codex/`.

---

## 3. Hard Guardrails & Anti-Mud Velocity Cap
1. **Hard 1-Round Audit Cap:** Run **at most ONE** red-team pass per PR (re-audit only when a genuine P0 security/crash/data-loss fix rewrote core architecture). Fix real P0/P1 ship-blockers with a targeted unit test and merge immediately; track P2/P3 polish as non-blocking follow-ups.
2. **No Full Test Suites Inside `-s read-only`:** Tell the sniper explicitly: *"Tests already passed locally (<receipt>). Do NOT run full test suites; inspect the `git diff` and source directly for P0/P1 runtime bugs."*
3. **Privacy & Forbidden Paths:** Never pass credentials, customer PII, or paths matching `safety_rails.forbidden_path_patterns`.
4. **Verify Every Citation:** Verify every cited `file:line` and rerun targeted local tests before accepting or rejecting a finding.
5. **Effort Tiering:** `--effort low` for quick sanity checks, `--effort medium`/`high` for PR diff red-team & multimodal QA, `--effort xhigh` strictly for deep concurrency/math/eval forensics.
