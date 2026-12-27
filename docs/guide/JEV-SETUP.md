# Unified OpenRouter + Jev Keys & Auto-Routing Onboarding Guide (`v4.0.0+`)

> **Single Source of Truth** for configuring **OpenRouter** (`deepseek/deepseek-v4.1-flash-1214`) and **Jev System-1** (`jev-1.16.0`) in any Fractalpus or downstream repository.
> **Hosted-Jev Honesty:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`), strictly optional with deterministic offline parity. Only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local.

---

## 10-Second Quickstart (Windows / macOS / Linux — Echo-Free)

Store your keys securely in `~/.fractalpus/secrets.json` (POSIX `0o600`, atomic write, **never** committed to git, **never** echoed to stdout/logs) and whitelist the recommended model family in one command:

```bash
# 1. Set your OpenRouter key (hidden prompt) + whitelist recommended DeepSeek v4.1 Flash 1214 + verify live
fractalpus keys set --openrouter --prompt --whitelist-recommended --verify-live

# 2. Set your optional Jev System-1 key (hidden prompt) + verify live
fractalpus keys set --jev --prompt --verify-live

# 3. Check non-sensitive status at any time
fractalpus keys status
```

On Windows, add `--persist-user-env` to also write directly to `HKCU\Environment` via `winreg` (your secret never touches a subprocess `argv`):

```powershell
fractalpus keys set --openrouter --prompt --persist-user-env --whitelist-recommended
fractalpus keys set --jev --prompt --persist-user-env
```

You can also pipe from a local secret file or stdin:

```bash
fractalpus keys set --openrouter --from-file ~/.secrets/openrouter.key
cat ~/.secrets/jev.key | fractalpus keys set --jev --stdin
```

### Resolution Precedence (Identical for OpenRouter & Jev)
1. Process environment variable (`OPENROUTER_API_KEY` / `JEV_API_KEY`)
2. Key-file environment variable (`OPENROUTER_API_KEY_FILE` / `JEV_API_KEY_FILE`)
3. Untracked repo-local `.ops/fractalpus.local.json` (`openrouter_key_file` / `jev_key_file`)
4. Global machine store `~/.fractalpus/secrets.json` (`0o600` on POSIX)
5. Windows user environment registry (`HKCU\Environment` via `winreg`)

---

## Why We Recommend `deepseek/deepseek-v4.1-flash-1214` (Recommended) + `jev-1.16.0`

When onboarding a downstream repository, `fractalpus keys whitelist --recommended` sets **`deepseek/deepseek-v4.1-flash-1214`** as the default embedded LLM with automatic 59-provider routing:

- **Dec 14, 2026 CED Sparse MoE Architecture:** `1.0M` context window, native **parallel tool calling**, and shorter completion times than Flash 1017.
- **Unbeatable Effective Cost:** Listed at **`$0.02 / 1M` input** and **`$0.10 / 1M` output** — and with **95%+ KV-cache hits** on repetitive agent/repo prefixes, weighted-average effective input drops to **`~$0.00677 / 1M`**.
- **59-Provider Reliability:** **`100.00%` 3-day uptime** and **`99.94%` availability** across 59+ OpenRouter endpoints (vs `98.94%` without auto-routing).
- **Frontier Agentic Benchmarks:**
  - **AutomationBench-AA:** `75.8%` (`#13/68`)
  - **Terminal-Bench 4.1:** `55.6%` (`#20/166`)
  - **Coding Agent Index:** `49.0`
  - **Intelligence Index:** `40.0` (`#16/46`)
- **Companion System-1 Reflex (`jev-1.16.0`):** Hosted Typesafe AI reflex engine (`$0.021 / 1M` input promo through `2026-12-31 UTC`, **`$0` output**) for sub-second triage, deliverable auditing, and PostToolUse tile filtering.

---

## OpenRouter 59-Provider Auto-Routing Modes

Preview any routing decision with `fractalpus keys route --task <kind> --explain`:

| Mode | Triggered By (`--task` / Flags) | OpenRouter `provider` Policy | `reasoning` | Purpose & Target Profile |
| :--- | :--- | :--- | :--- | :--- |
| **`floor`** | `bulk_logs`, `sleep_consolidation`, `trace_mining`, `batch_summarize` | `sort: "price"`, `allow_fallbacks: true`, `max_price: {prompt: 0.05, completion: 0.30}` | `effort: "none"` | Cheapest KV-cache winners (`Fireworks SpotFlex`, `ModelRun`, `Pareto Inference`, `PrimaLabs`, `Cloudflare`). |
| **`balanced`** *(default)* | `general`, `humanizer`, `dialogue`, `gh_portal`, `context_membrane`, `smartscript_json` | `allow_fallbacks: true`, `require_parameters: true`, `max_price: {prompt: 0.16, completion: 0.65}` | `effort: "none"` | `183–215 tok/s`, `0.38–0.50s`, `100%` uptime while blocking `$0.90/$3.65` Ultrafast spikes. |
| **`nitro`** | `interactive_hook`, `pre_tool_use`, `live_triage`, or `--latency-ms <= 600` | `sort: "throughput"`, `allow_fallbacks: true` | `effort: "none"` | Ultra-low latency (`0.19–0.27s` TTFT, `222–808 tok/s`) for interactive hooks. |
| **`deep_reasoning`** | `auto_composer`, `decision_compiler`, `root_cause_forensics`, or `--reasoning` | `require_parameters: true`, `allow_fallbacks: true` | `effort: "high"` | High-effort reasoning for complex synthesis and root-cause forensics. |
| **`privacy_strict` / `eu_in_region`** | `--privacy privacy_strict` or `--privacy eu_in_region` | `data_collection: "deny"`, `allow_fallbacks: true` | `none` (or `high`) | Zero-data-retention; `eu_in_region` fail-closes to `https://eu.openrouter.ai/api/v1`. |

---

## Verify or Cleanly Skip Jev (Offline-Safe Fail-Open)

- **Verify both providers:** `fractalpus keys verify --provider all` (or `fractalpus doctor --json`).
- **Cleanly skip Jev:** Jev System-1 is **strictly optional** and fail-open. When `JEV_API_KEY` is unset or you are offline/air-gapped, Fractalpus automatically falls back to deterministic offline heuristics (`scripts/jev_gates.py`, `fractalpus/live_probes.py`) without blocking agents, hooks, or CI.
- **Clear stored keys:** `fractalpus keys clear --all` (or `--openrouter` / `--jev`).
