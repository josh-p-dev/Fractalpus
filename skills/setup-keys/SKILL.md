---
name: setup-keys
description: >-
  Cross-OS echo-free setup for OpenRouter (deepseek/deepseek-v4.1-flash-1214)
  and Jev System-1 (jev-1.16.0) API keys, recommended model whitelisting,
  auto-detected keyfiles, and 59-provider auto-routing verification.
---

# `/setup-keys` — Uncapped OpenRouter `:floor` & Hosted `jev-1.16.0` Setup

Configure **both** **OpenRouter** (`deepseek/deepseek-v4.1-flash-1214:floor`) and **hosted Jev System-1** (`jev-1.16.0`) — **`[HIGHLY RECOMMENDED]`** together — echo-free across Windows, macOS, and Linux, without leaking secrets into chat, git, or shell history.

Once configured (Rev 82 **Autonomic Brain — Zero Babysitting**), **Fractalpus autonomically self-triggers and routes** across all 6 hosted `jev-1.16.0` live hooks and uncapped OpenRouter `:floor` S2 organs — SmartScripts (`smartscript.v2`), Auto-Composer, `gh-portal`, `humanizer`, `podcast`, `DeliverableQAGate`, `HyperSquadRunner`, and sleep distillation — with zero per-command babysitting and zero-crash offline fail-open fallback if unkeyed or air-gapped.

## 10-Second Cross-OS Echo-Free Workflow

1. **Inspect current status (boolean/source only — NEVER prints key bytes):**
   ```bash
   fractalpus keys status --json
   ```
2. **Store both keys echo-free + whitelist `:floor` + verify live endpoints:**
   ```bash
   fractalpus keys set --both --prompt --whitelist-recommended --verify-live
   fractalpus keys whitelist --recommended --routing-mode floor --json
   ```
   - `--prompt` uses Python's `getpass.getpass()` (fail-closed if terminal cannot suppress echo), eliminating macOS `zsh` / Linux `bash` / Windows `PowerShell` `read -s` traps.
   - Single-provider commands: `fractalpus keys set --openrouter --prompt --whitelist-recommended --verify-live` and `fractalpus keys set --jev --prompt --verify-live`.
   - Windows user-env persistence: add `--persist-user-env` to write `HKCU\Environment` directly via `winreg` (secret never touches subprocess `argv`).
   - Non-interactive alternatives: `--from-file <path>` and `--stdin`.
3. **Zero-Nag Persistence (`~/.fractalpus/config.json`):**
   - Keys persist once globally in `~/.fractalpus/secrets.json` (`0o600` POSIX) and routing preferences persist in `~/.fractalpus/config.json`.
   - If intentionally operating offline/unkeyed, permanently silence onboarding nudges via `fractalpus playbook dismiss-keys-nudge` (re-enable anytime with `fractalpus playbook reset-keys-nudge`).
4. **Verify Live Endpoints & All 6 Jev Live Hooks + S2 `:floor` Light-Up:**
   ```bash
   fractalpus keys verify --provider jev --json    # live GET /v1/models + POST /v1/systemone 1-noul probe
   fractalpus keys verify --provider all --json    # verifies both OpenRouter + hosted jev-1.16.0
   fractalpus capabilities --verify-live           # confirms live organ receipts across hooks & S1/S2
   fractalpus doctor --json                        # verifies zero split-brain & healthy routing config
   ```

## Uncapped OpenRouter `:floor` Discipline (Zero Caps, Zero Cost Sabotage)
- **Recommended Embedded S2 Target:** `deepseek/deepseek-v4.1-flash-1214:floor` with **`provider.sort="price"`** (`~$0.02/1M` input listed, `~$0.00677/1M` effective cached input at 95%+ KV-cache hit rate, `$0.10/1M` output, `1.0M` context, parallel tool calling, `99.94%` availability across 59+ OpenRouter endpoints).
- **ZERO Artificial Caps:**
  - **ZERO `max_tokens` truncation** on reasoning/synthesis calls.
  - **ZERO `effort="none"` reasoning-choking caps** on planning, forensics, Auto-Composer, or investigative synthesis (`--reasoning` / high effort stays uncapped).
  - **ZERO artificial `$1`/`$25` USD budget spoons:** keep `daily_budget_usd` uncapped (`null` / `"unlimited"` via `normalize_budget_policy`) unless a human explicitly sets a hard financial ceiling.
- **Ban `:nitro` / `sort="throughput"` Cost Sabotage as Default:** Do NOT default general workloads to `:nitro` or `sort="throughput"` (which routes onto `$0.90/$3.65` Ultrafast price spikes for marginal latency gain). Preview routing explicitly with:
  ```bash
  fractalpus keys route --task bulk_logs --explain --json
  fractalpus keys route --task auto_composer --reasoning --explain --json
  fractalpus keys route --task general --privacy privacy_strict --json
  ```

## Hosted `jev-1.16.0` S1 & Instant 6-Hook Verification
- **Hosted-Jev Honesty:** `jev-1.16.0` runs over Typesafe AI's **hosted HTTPS API** (`https://api.typesafe.ai`; never claim local-only or `$0` Jev execution — only local deterministic Blood S0/UIA/DXGI/DOM/SmartScripts tiers are `$0`).
- **All 6 Live Jev S1 Hooks That Light Up Immediately:**
  1. `route_model`: Calibrated 3-outcome (`act`/`escalate`/`hold`) model-tier gear shifting (`fractalpus/bus_cells/role_routing_cell.py`).
  2. `done_audit`: Post-completion `DONE.json` vs. receipt honesty verification (`fractalpus/bus_cells/done_cmd_cell.py`).
  3. `tool_output_filter` / `post_tool_use_filter`: Context-membrane tile filtering on large spooled tool outputs (`hooks/tool_output_spooled_filter.py`).
  4. `deliverable_qa`: Full-episode chunked factual grounding & anti-hallucination Noul checks inside `DeliverableQAGate` (`fractalpus/quality/deliverable_qa_gate.py`).
  5. `gh_portal`: Duplicate screening (`Noul` fan-out) + cyclically-permuted `Choice` priority & atomicity scoring (`fractalpus/board/gh_portal.py`).
  6. `triage_reflex` & `SS-09..SS-11` Perturbation Checks: Calibrated sub-second reflex triage and judgment-perturbation verification (`fractalpus/jev_triage_reflex.py`).

## Resolution Precedence (Identical for OpenRouter & Jev)
1. Process env (`OPENROUTER_API_KEY` / `JEV_API_KEY`)
2. Key-file env (`OPENROUTER_API_KEY_FILE` / `JEV_API_KEY_FILE`)
3. Untracked `.ops/fractalpus.local.json` (`openrouter_key_file` / `jev_key_file`)
4. Auto-detected repo-local keyfiles (`local_ops_keyfile:<filename>`): `<repo>/.ops/.jev.key`, `<repo>/.ops/jev.key`, `<repo>/.ops/.openrouter.key`, `<repo>/.ops/openrouter.key`
5. Global machine store `~/.fractalpus/secrets.json` (`0o600` on POSIX)
6. Windows user registry (`HKCU\Environment` via `winreg`)

## Immutable Bucket-A Safety Rails
- **NEVER** ask a human to paste raw API keys into chat when `--prompt`, `--from-file`, or `--stdin` is available.
- **NEVER** echo, log, or commit `~/.fractalpus/secrets.json`, `.ops/fractalpus.local.json`, or `.ops/*key*` / `.ops/.*key*` (protected by `.gitignore` and `.git/info/exclude`).
- Clear stored keys cleanly with `fractalpus keys clear --all` (or `--openrouter` / `--jev`). See [JEV-SETUP.md](../../docs/guide/JEV-SETUP.md) for extended reference.
