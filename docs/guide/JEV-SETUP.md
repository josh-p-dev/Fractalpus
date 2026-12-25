# Jev System-1 Setup Guide (`v3.6.0`)

> **Single Source of Truth** for configuring, verifying, or cleanly skipping **Jev System-1** in Fractalpus `v3.6.0`.
> **Hosted-Jev Honesty:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`), strictly optional with deterministic offline parity. Only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local.

---

## What It Does & Why It's Powerful

**Jev System-1** is Fractalpus's sub-second reflex engine (`jev_gates.py`, `jev_watch.py`), powered by the **hosted Typesafe AI API** (`https://api.typesafe.ai`, model `jev-1.16.0`, with estimated per-call API cost logged as `cost_usd_est` in `.ops/jev_receipts.jsonl`). While your primary coding agents (L0–L3) handle deep reasoning and implementation, Jev runs lightweight, low-latency checks in the background:

- **Fast-Path Triage**: Classifies incoming issues, diffs, and alerts in under a second.
- **Deliverable Auditing**: Sanity-checks agent outputs against acceptance criteria before handoff.
- **Effort Routing**: Routes trivial tasks to fast/cheap tiers and escalates complex work.
- **PostToolUse Tile Filtering**: Filters noisy tool output into compact, high-signal tiles.

**Just Tell Your Agent...**
> *"Check if Jev System-1 is active in this environment, and verify my `JEV_API_KEY` with `fractalpus doctor --json`."*

---

## Step-by-Step: Getting & Setting `JEV_API_KEY`

Jev System-1 (`scripts/jev_adapter.py`) calls the **hosted Typesafe AI API** (`https://api.typesafe.ai`, model `jev-1.16.0`) using **`JEV_API_KEY`**, logging estimated per-call cost as `cost_usd_est` in `.ops/jev_receipts.jsonl` — it is **not** a local model and **not** a Gemini API / Google AI Studio service.

1. **Get a Jev API Key**:
   - Obtain a `JEV_API_KEY` for Typesafe AI (`https://api.typesafe.ai`).
2. **Set `JEV_API_KEY` Safely in Your Local Environment**:
   `scripts/jev_adapter.py` resolves `JEV_API_KEY` in the following order:
   1. `JEV_API_KEY` environment variable
   2. `JEV_API_KEY_FILE` (path to a local file containing the key)
   3. Untracked `.ops/fractalpus.local.json`
   4. Windows `HKCU\Environment` user environment variable

   Choose **one** of the following local-only methods (**NEVER** commit API keys to git):
   - **Shell environment variable (recommended)**:
     - **PowerShell (Windows)**:
       ```powershell
       $env:JEV_API_KEY = "your-api-key-here"
       ```
     - **macOS / Linux (bash/zsh)**:
       ```bash
       export JEV_API_KEY="your-api-key-here"
       ```
   - **Key file (`JEV_API_KEY_FILE`)**:
     ```bash
     export JEV_API_KEY_FILE="/path/to/jev_api_key"
     ```
   - **Local config**:
     Store it in your untracked `.ops/fractalpus.local.json` (which is gitignored).
   - **Windows user environment variable (`HKCU\Environment`)**:
     Set `JEV_API_KEY` via `[Environment]::SetEnvironmentVariable("JEV_API_KEY", "your-api-key-here", "User")` or System Properties.

---

## Verify or Cleanly Skip Jev

### Verify Jev is Active
Run:
```bash
fractalpus doctor --json
```
Confirm that `jev` reports `ready` (healthy/ready).

### Cleanly Skip Jev (Offline-Safe Fail-Open)
Jev System-1 is **strictly optional** and designed for **deterministic offline-safe fail-open** behavior:
- If `JEV_API_KEY` is not set (or you are offline / air-gapped), Jev gates cleanly skip without blocking your agents, hooks, or CI.
- No extra flags are required—Fractalpus automatically falls back to deterministic offline heuristics (`jev.adapter_offline` and `jev.gates_offline` probes in `fractalpus/live_probes.py`); `jev-1.16.0` is strictly a hosted HTTPS API and never runs on-device.

## Full Jeverage Receipts & Offline Parity

- Holdout evaluation receipts (`fractalpus/holdout_gate.py`) seal canonical payloads with SHA-256 (`receipt_sha256`) and HMAC-SHA256 (`hmac_signature`) verified via `hmac.compare_digest`.
- AutoPR promotion gates (`fractalpus/rsi/autopr.py`) collect canonical `payload_sha256` and `receipt_sha256s` digests across holdout and ColMAD receipts so downstream artifacts remain tamper-evident even when `JEV_API_KEY` is unset.
- Offline fallback heuristics live directly in `scripts/jev_gates.py` (for PR gates, `DONE.json` receipt auditing, and ticket topology), ensuring full parity without external network calls.
