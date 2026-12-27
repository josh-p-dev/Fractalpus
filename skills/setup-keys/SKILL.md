---
name: setup-keys
description: >-
  Echo-free setup for OpenRouter and Jev System-1 API keys, recommended
  deepseek/deepseek-v4.1-flash-1214 model whitelisting, and 59-provider
  OpenRouter auto-routing verification.
---

# `/setup-keys` — Unified Downstream Keys & Auto-Routing Setup

Use this skill to help any user or downstream repository configure **OpenRouter** and **Jev System-1** (`jev-1.16.0`) keys safely without ever leaking secrets into chat, git, or shell history.

## 10-Second Workflow

1. **Check current status (never prints key bytes):**
   ```bash
   fractalpus keys status
   ```
2. **Store keys echo-free + whitelist recommended model:**
   ```bash
   fractalpus keys set --openrouter --prompt --whitelist-recommended --verify-live
   fractalpus keys set --jev --prompt --verify-live
   ```
   *(On Windows, add `--persist-user-env` to also write `HKCU\Environment` directly via `winreg`.)*
3. **Preview task- & cost-aware OpenRouter auto-routing:**
   ```bash
   fractalpus keys route --task general --explain
   fractalpus keys route --task bulk_logs
   fractalpus keys route --task interactive_hook --latency-ms 400
   ```

## Why We Recommend `deepseek/deepseek-v4.1-flash-1214` (Recommended)
- **Cost:** `$0.02/1M` in, `$0.10/1M` out listed (`~$0.00677/1M` effective input with 95%+ KV-cache hits).
- **Reliability:** `100.00%` 3-day uptime and `99.94%` availability across 59+ OpenRouter endpoints.
- **Capabilities:** Dec 14, 2026 CED sparse MoE, `1.0M` context, parallel tool calling, `75.8%` AutomationBench-AA (`#13/68`), `55.6%` Terminal-Bench 4.1 (`#20/166`).
- **Companion System-1:** `jev-1.16.0` (`$0.021/1M` promo thru `2026-12-31 UTC`, `$0` output), strictly optional with deterministic offline fallback.

## Safety Rails
- **NEVER** ask the user to paste raw API keys into chat if `--prompt` or `--from-file` can be used.
- **NEVER** commit `~/.fractalpus/secrets.json` or `.ops/fractalpus.local.json`.
- See [JEV-SETUP.md](../../docs/guide/JEV-SETUP.md) for full details.
