---
name: astra-sniper
description: Dispatch scoped cross-harness peer sniper missions (models.peer_sniper) via. Codex CLI (scripts/invoke_astra_portable.py) for PR red-teaming, eval audits, root-cause forensics, and multimodal QA. (Fractalpus)
disable-slash-command: true
---

# `[astra-sniper](slashCommand;astra-sniper)` — Dual-Engine Cross-Family Builder, Forensics & Auto-Scar Sniper

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Pair Fractalpus's primary 4-tier orchestration (`L0 -> L1 -> L2 -> Mode A L3 -> Native [swarm](slashCommand;swarm)`) with cross-family **`gpt-6.3-astra`** via Codex CLI (`fractalpus astra-pool` + `scripts/invoke_astra_portable.py`) — not just as a passive reviewer, but as a **Dual-Engine parallel headless worktree builder**, `E+ A- C+ N- O+` adversarial interrogator, multimodal QA verifier, and **Auto-Scar immune compiler**. Canonical rules: `pcp/base.md`, `rules/AGENTS.md`.

> **Opt-In Config & Unified Parity:** `models.peer_sniper_enabled` defaults to `false` in stock configs (zero silent external API calls); when enabled, every run emits hash-chained receipts and respects Bucket-A `safety_rails.forbidden_path_patterns`. For unified `codex` + `claude-code` PR review policy, see `[peer-reviewer](slashCommand;peer-reviewer)` (`skills/peer-reviewer/SKILL.md`). MCP surface: unified `astra_sniper` tool.

## 1. Rev 82 Autonomic Brain & Dual-Engine Modes (Active Parallel Builders + Targeted Forensics)
- **Rev 82 Autonomic Triggering (Zero Babysitting):** Never sit idle on a shelf waiting for a human `[astra-sniper](slashCommand;astra-sniper)` invocation. Runtime/wave/tool signals — high blast-radius diffs, 4-System Inquisitor escalations, or disjoint parallel worktree slices — autonomously trigger 1-pass `audit-pr` or `astra-pool` builders via **Blood S0** diff/cone analysis + hosted **`jev-1.16.0` S1** proportional effort (`--effort auto`) + **`$0.02/1M` DeepSeek `:floor` S2** Vesper escalations, piping confirmed catches straight into Auto-Scar immune compilation.
1. **Parallel Headless Worktree Builders (`fractalpus astra-pool run`):** Dispatch concurrent disjoint `challenger` / implementation worktrees (each with strictly disjoint `owned_globs`, governed strictly by OS RAM/CPU headroom — **zero invented slot/concurrency caps!**).
2. **PR Functional Red-Team (`--mode audit|review` / `fractalpus astra-pool audit-pr`):** `E+ A- C+ N- O+` adversarial check for races, silent fallbacks, Bucket-A leaks, `SS-09..SS-11` perturbation violations, semantic sandbagging, and `TDD_THEATER` / cement tests.
3. **4-System Frontier Inquisitor Escalation (`UNCORK-03`):** Serves as the strictly 1-pass Frontier S2 tier inside `fractalpus.quality.frontier_sandbag_inquisitor` (`a_1 -> a_2` dyadic synthesis over Vesper S2 + Jev 7-Noul escalations).
4. **Multimodal QA (`--mode audit -i <image>`):** Independent cross-family eyes on UI/media artifacts (paired with `fractalpus hands` and `DeliverableQAGate`; `.ops/captures/` strictly out of git).

> **Scope Law:** ONE crisp falsifiable mission or strictly disjoint `owned_globs` slice per headless worker. No nested multi-wave orchestration inside headless `codex exec`.

## 2. Verified CLI Recipes

### A. Dual-Engine `astra-pool` (Parallel Headless Builders & PR Audits)
```bash
# Inspect Codex availability and adaptive RAM/CPU concurrency headroom (zero invented caps)
fractalpus astra-pool status --json

# Dispatch parallel disjoint headless missions (JSON array or {"missions": [...]})
# Writable challenger entries MUST specify disjoint owned_globs
fractalpus astra-pool run --manifest "<ops_dir>/astra_pool_manifest.json" --dry-run --json
fractalpus astra-pool run --manifest "<ops_dir>/astra_pool_manifest.json" --json

# Single-command read-only PR audit against origin/main
fractalpus astra-pool audit-pr --cwd "<repo_root>" --base origin/main --effort medium --json
```

### B. Portable Functional Audit / Review (`scripts/invoke_astra_portable.py`)
Auto-discovers `codex` on `PATH`/standard dirs, preserves rollout persistence, and publishes `-o` atomically ONLY on `exit_code == 0`:
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/invoke_astra_portable.py" \
  --mode audit --effort auto --pass-index 1 --cwd "<repo_root>" \
  --prompt "Apply an E+ A- C+ N- O+ functional review to git diff main...HEAD: verify correctness, concurrency/state transitions, Bucket-A safety rails, SS-09..SS-11 3-outcome perturbation compliance, anti-sandbagging (flag shadow defaults, invented caps, proxy substitution), and real E2E behavioral verification (flag TDD_THEATER, mock-tautologies, and cement tests). Report PASS/FAIL, exact file:line, and smallest fix." \
  --output "<ops_runtime_dir>/sniper_audit.md" \
  --meta-json "<ops_runtime_dir>/sniper_audit.meta.json"
```
> **Prompt Framing Law (Avoid False Refusals):** Frame prompts as **functional reviews** (correctness, edge cases, state transitions, contract adherence, error handling, behavioral verification). Avoid generic `"vulnerability hunt"` trigger phrasing that causes false `NOT ASSESSED` refusals.

Diff selector form (mutually exclusive `--base`, `--commit`, or `--uncommitted`):
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/invoke_astra_portable.py" \
  --mode review --effort auto --pass-index 1 --cwd "<repo_root>" --base origin/main \
  --title "Functional PR Diff Review" \
  --output "<ops_runtime_dir>/sniper_review.md"
```
For parallel read-only audits, launch background tasks and wake reactively — **never poll** `~/.codex/`.

## 3. Rev-60 Guardrails, Proportional Effort & Auto-Scar Immune Compilation
1. **Strict Rev-60 1-Pass-Per-PR Cap (`max_astra_audits_per_pr = 1`):**
   - Fix confirmed **P0** + **Pass-1 functional P1s** with real CLI/E2E repros and **SHIP**.
   - **NEVER** enter Ali-round Pass-2..5 nitpick loops (`--pass-index 2 --deterministic-green` auto-skips; only re-audit at `low` effort on a genuinely new Bucket-A boundary or P0 rewrite).
   - **Scar Invariant (`[scar-1b7282b02121]`):** A timed-out audit NEVER confirms a P0 fix (`exit_code != 0` never overwrites clean output; treat timeout as unverified).
2. **Jev Proportional Effort (`--effort auto` default — never hardcode `xhigh`):** Let `jev_gates.py` (hosted `jev-1.16.0` S1 `noul`, uncertainty, blast radius) + `gear_shifting.py` select:
   - `skip` (`0s`): docs-only/mechanical diffs (`needs_astra_sniper < 0.30`) or `pass_index >= 2` with deterministic tests green.
   - `low` (`~35s`): localized non-core diffs.
   - `medium` (`~90s`): **Pass-1 core-diff floor (`>= medium`)** on `scripts/`, `hooks/`, `ghost_hands`, and `bus` diffs.
   - `high` (`~3m`): core state/hook/bus diffs (`0.75–0.90` risk).
   - `xhigh` (`~8m`): **Pass-1 ONLY** on critical security/secret/concurrency forensics (`has_secret_or_leak >= 0.70` or `needs_astra_sniper >= 0.90` in `high`/`overdrive`, or explicit human `--force-effort xhigh`).
3. **No Full Suites in Read-Only Audit:** Pass local test receipts and inspect diffs directly; verify every `file:line` citation locally before editing.
4. **Bucket-A Privacy:** Exclude credentials, PII, private `.ops/captures/`, and `safety_rails.forbidden_path_patterns`.
5. **Auto-Scar Immune Compilation (`0%`-FP Guards):** Feed confirmed Astra catches into `fractalpus.rsi.scar_compiler` / `fractalpus.graveyard_cells.astra_antibody_compiler` (never executing findings as code!) to compile scoped, expiring immune guards:
   ```bash
   fractalpus verify-falsify --compile-graveyard --findings-json "<ops_runtime_dir>/sniper_audit.md" --json
   ```
6. **`astra_pass1` Receipt Surfacing:** Record Pass-1 outcome (`pass` / `skip` / `fail` + meta path) as `astra_pass1` in `DONE.json` so `SessionStart` prevents redundant Round-2+ re-audits.
