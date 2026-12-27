# Unified OpenRouter + Jev Keys & Auto-Routing Onboarding Guide (`v4.0.0+`)

> **Single Source of Truth** for configuring **OpenRouter** (`deepseek/deepseek-v4.1-flash-1214`) **`[HIGHLY RECOMMENDED]`** and **Jev System-1** (`jev-1.16.0`) **`[HIGHLY RECOMMENDED]`** in any Fractalpus or downstream repository.
> **Automatic Orchestration:** Once configured, **Fractalpus automatically decides where, when, and how to invoke them** across hooks, SmartScripts, Auto-Composer, 1,000-mind Squads (`HyperSquadRunner`), log compaction, routing, and sleep distillation — with zero-crash offline fail-open fallback if skipped.
> **Hosted-Jev Honesty:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`), never local-only or zero-cost execution. Only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local.

---

## 10-Second Quickstart (Windows / macOS / Linux — Echo-Free)

Configure **both** **`[HIGHLY RECOMMENDED]`** providers securely in `~/.fractalpus/secrets.json` (POSIX `0o600`, atomic write, **never** committed to git, **never** echoed to stdout/logs), whitelist the recommended model family, and verify live in **one cross-OS command**:

```bash
# 1. Set both OpenRouter + Jev (hidden cross-OS prompt) + whitelist recommended model + verify live
fractalpus keys set --both --prompt --whitelist-recommended --verify-live

# 2. Check non-sensitive status at any time
fractalpus keys status
```

`--prompt` uses Python's cross-OS `getpass.getpass()`, so macOS `zsh`, Linux `bash`, and Windows `PowerShell` behave identically with **zero shell `read -s` portability traps**.

### Single-Provider, Windows Registry & Non-Interactive Options

Set a single provider if needed:

```bash
fractalpus keys set --openrouter --prompt --whitelist-recommended --verify-live
fractalpus keys set --jev --prompt --verify-live
```

On Windows, add `--persist-user-env` to also write directly to `HKCU\Environment` via `winreg` (your secret never touches a subprocess `argv`):

```powershell
fractalpus keys set --both --prompt --persist-user-env --whitelist-recommended --verify-live
fractalpus keys set --openrouter --prompt --persist-user-env --whitelist-recommended
fractalpus keys set --jev --prompt --persist-user-env
```

You can also load from a local secret file or stdin:

```bash
fractalpus keys set --openrouter --from-file ~/.secrets/openrouter.key
cat ~/.secrets/jev.key | fractalpus keys set --jev --stdin
```

### Resolution Precedence (Identical for OpenRouter & Jev)
1. Process environment variable (`OPENROUTER_API_KEY` / `JEV_API_KEY`)
2. Key-file environment variable (`OPENROUTER_API_KEY_FILE` / `JEV_API_KEY_FILE`)
3. Untracked repo-local `.ops/fractalpus.local.json` (`openrouter_key_file` / `jev_key_file`)
4. Untracked repo-local `.ops/` keyfiles — auto-detected and reported by `fractalpus keys status` as `local_ops_keyfile:<filename>`:
   - `<repo>/.ops/.jev.key`, `<repo>/.ops/jev.key`
   - `<repo>/.ops/.openrouter.key`, `<repo>/.ops/openrouter.key`
5. Global machine store `~/.fractalpus/secrets.json` (`0o600` on POSIX)
6. Windows user environment registry (`HKCU\Environment` via `winreg`)

> **Secret Protection:** `.gitignore` protects `.ops/`, `.ops/*key*`, and `.ops/.*key*`, alongside `.ops/fractalpus.local.json` and global `~/.fractalpus/secrets.json` outside git. Never commit keyfiles or paste raw API keys into chat.

---

## `[HIGHLY RECOMMENDED]` Pair: `deepseek/deepseek-v4.1-flash-1214` + `jev-1.16.0`

Configuring **both** OpenRouter and Jev together unlocks Fractalpus's full automated runtime. **Once configured, Fractalpus automatically decides where, when, and how to invoke them** across hooks, SmartScripts, Auto-Composer, 1,000-mind Squads (`HyperSquadRunner`), log compaction, routing, and sleep distillation — with zero-crash offline fail-open fallback if either key is skipped.

### OpenRouter: `deepseek/deepseek-v4.1-flash-1214` `[HIGHLY RECOMMENDED]`

`fractalpus keys whitelist --recommended` sets **`deepseek/deepseek-v4.1-flash-1214`** as the default embedded LLM with automatic 59-provider routing:

- **Dec 14, 2026 CED Sparse MoE Architecture:** `1.0M` context window, native **parallel tool calling**, and shorter completion times than Flash 1017.
- **Unbeatable Effective Cost:** Listed at **`$0.02 / 1M` input** and **`$0.10 / 1M` output** — and with **95%+ KV-cache hits** on repetitive agent/repo prefixes, weighted-average effective input drops to **`~$0.00677 / 1M`**.
- **59-Provider Reliability:** **`100.00%` 3-day uptime** and **`99.94%` availability** across 59+ OpenRouter endpoints (vs `98.94%` without auto-routing).
- **Frontier Agentic Benchmarks:**
  - **AutomationBench-AA:** `75.8%` (`#13/68`)
  - **Terminal-Bench 4.1:** `55.6%` (`#20/166`)
  - **Coding Agent Index:** `49.0`
  - **Intelligence Index:** `40.0` (`#16/46`)

### Jev System-1: `jev-1.16.0` `[HIGHLY RECOMMENDED]`

- **Hosted Typesafe AI Reflex Engine (`https://api.typesafe.ai`):** `$0.021 / 1M` input promo through `2026-12-31 UTC`, **`$0` output**, for sub-second triage, deliverable auditing, and PostToolUse tile filtering.
- **Hosted-Jev Honesty:** Jev calls go over HTTPS to Typesafe's hosted API (never claim local-only or zero-cost Jev execution); local deterministic tiers (UIA/DXGI/DOM/SmartScripts) remain `$0` local.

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

## Verify Live Endpoints & Offline Fail-Open Behavior

- **Verify Jev against Typesafe's real endpoints:** `fractalpus keys verify --provider jev` performs `GET /v1/models` plus a minimal `POST /v1/systemone` 1-noul check.
- **Verify both providers:** `fractalpus keys verify --provider all` (or `fractalpus doctor --json`).
- **Zero-crash offline fail-open fallback:** Both providers are `[HIGHLY RECOMMENDED]`, yet if a key is unset or you are offline/air-gapped, Fractalpus cleanly fails open to deterministic offline heuristics (`scripts/jev_gates.py`, `fractalpus/live_probes.py`) without crashing or blocking agents, hooks, or CI.
- **Clear stored keys:** `fractalpus keys clear --all` (or `--openrouter` / `--jev`).
