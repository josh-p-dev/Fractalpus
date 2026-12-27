---
name: setup-keys
description: >-
  Cross-OS echo-free setup for OpenRouter (deepseek/deepseek-v4.1-flash-1214)
  and Jev System-1 (jev-1.16.0) API keys, recommended model whitelisting,
  auto-detected keyfiles, and 59-provider auto-routing verification.
---

# `/setup-keys` — Unified Downstream Keys & Auto-Routing Setup

Use this skill to configure **both** **OpenRouter** (`deepseek/deepseek-v4.1-flash-1214`) and **Jev System-1** (`jev-1.16.0`) — **`[HIGHLY RECOMMENDED]`** together — safely without leaking secrets into chat, git, or shell history.

Once configured, **Fractalpus automatically decides where, when, and how to invoke them** across hooks, SmartScripts, Auto-Composer, 1,000-mind Squads (`HyperSquadRunner`), log compaction, routing, and sleep distillation — with zero-crash offline fail-open fallback if either key is skipped.

## 10-Second Workflow

1. **Check current status (never prints key bytes):**
   ```bash
   fractalpus keys status
   ```
2. **Store both keys echo-free in one cross-OS command + whitelist + verify live:**
   ```bash
   fractalpus keys set --both --prompt --whitelist-recommended --verify-live
   ```
   - `--prompt` uses Python's cross-OS `getpass.getpass()`, so macOS `zsh`, Linux `bash`, and Windows `PowerShell` behave identically with zero shell `read -s` portability traps.
   - Single-provider commands: `fractalpus keys set --openrouter --prompt --whitelist-recommended --verify-live` and `fractalpus keys set --jev --prompt --verify-live`.
   - On Windows, add `--persist-user-env` to also write `HKCU\Environment` directly via `winreg`.
   - Non-interactive alternatives: `--from-file <path>` and `--stdin`.
3. **Verify live endpoints:**
   ```bash
   fractalpus keys verify --provider jev   # GET /v1/models + minimal POST /v1/systemone 1-noul check
   fractalpus keys verify --provider all   # or: fractalpus doctor --json
   ```
4. **Preview task- & cost-aware OpenRouter auto-routing:**
   ```bash
   fractalpus keys route --task general --explain
   fractalpus keys route --task bulk_logs
   fractalpus keys route --task interactive_hook --latency-ms 400
   ```

## `[HIGHLY RECOMMENDED]` Pair: OpenRouter + Jev System-1
- **OpenRouter (`deepseek/deepseek-v4.1-flash-1214`) `[HIGHLY RECOMMENDED]`:**
  - **Cost:** `$0.02/1M` in, `$0.10/1M` out listed (`~$0.00677/1M` effective input with 95%+ KV-cache hits).
  - **Reliability:** `100.00%` 3-day uptime and `99.94%` availability across 59+ OpenRouter endpoints.
  - **Capabilities:** Dec 14, 2026 CED sparse MoE, `1.0M` context, parallel tool calling, `75.8%` AutomationBench-AA (`#13/68`), `55.6%` Terminal-Bench 4.1 (`#20/166`).
- **Jev System-1 (`jev-1.16.0`) `[HIGHLY RECOMMENDED]`:**
  - Hosted Typesafe AI HTTPS API (`https://api.typesafe.ai`; `$0.021/1M` input promo thru `2026-12-31 UTC`, `$0` output) for sub-second triage, deliverable auditing, and PostToolUse tile filtering.
  - Zero-crash offline fail-open fallback if skipped; only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local.

## Resolution Precedence (Summary)
1. Process env (`OPENROUTER_API_KEY` / `JEV_API_KEY`)
2. Key-file env (`OPENROUTER_API_KEY_FILE` / `JEV_API_KEY_FILE`)
3. `.ops/fractalpus.local.json` (`openrouter_key_file` / `jev_key_file`)
4. Auto-detected repo-local keyfiles: `<repo>/.ops/.jev.key`, `<repo>/.ops/jev.key`, `<repo>/.ops/.openrouter.key`, `<repo>/.ops/openrouter.key` (reported as `local_ops_keyfile:<filename>`)
5. Global machine store `~/.fractalpus/secrets.json` (`0o600` on POSIX)
6. Windows user registry (`HKCU\Environment` via `winreg`)

## Safety Rails
- **NEVER** ask the user to paste raw API keys into chat if `--prompt`, `--from-file`, or `--stdin` can be used.
- **NEVER** commit `~/.fractalpus/secrets.json`, `.ops/fractalpus.local.json`, or repo-local keyfiles (`.ops/`, `.ops/*key*`, and `.ops/.*key*` are protected by `.gitignore`).
- See [JEV-SETUP.md](../../docs/guide/JEV-SETUP.md) for full details, routing modes, and Hosted-Jev honesty notes.
