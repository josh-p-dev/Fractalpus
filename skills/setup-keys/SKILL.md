---
name: setup-keys
description: Configure OpenRouter and Jev API keys securely without echoing secrets to your. Terminal, shell history, or git. (Fractalpus)
disable-slash-command: true
---

# `setup-keys` — Secure Local API Key Setup

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run setup-and-heal`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [setup](slashCommand;setup) instead. Kept for hook and agent references.

Store API keys for **OpenRouter** (`deepseek/deepseek-v4.1-flash-1214:floor`) and **Jev** (`jev-1.16.0`) safely on Windows, macOS, and Linux. Keys are entered echo-free via Python's `getpass.getpass()` and are never printed to chat, logs, or git.

Once saved, Fractalpus automatically uses them for fast triage, routing, verification, and synthesis — and falls back cleanly without crashing if you work offline or unkeyed.

## 0. Context Inspection, Emergent Interview & Durable Preferences

1. Check saved preferences and parse any natural-language request:
   ```bash
   fractalpus skill-config get setup-keys --repo-root . --json
   fractalpus skill-config parse-nl setup-keys --prompt "<user text>" --repo-root . --json
   ```
2. Inspect live key/environment context and run an emergent adaptive interview (zero static menus) using `fractalpus/skill_prefs/emergent_interview.py`:
   - Call `inspect_project_context` to detect OS platform, existing key presence (boolean/source only—never secret values), and `.ops/` configuration.
   - When `onboarded == false`, provider/storage choices are unspecified, or the user asks to reconfigure, call `generate_emergent_interview` to synthesize only the high-signal questions grounded in live environment state (for example: OpenRouter and/or hosted `jev-1.16.0` vs. offline/unkeyed mode, and preferred local storage scope).
   - Call `render_ask_question_payload` and present the adaptive choices via Antigravity's native **`ask_question`** tool.
   - Call `build_parameterized_execution_spec` to lock the selected key-setup plan into an executable spec.
3. Persist durable non-secret defaults when onboarding or reconfiguring (never storing raw secrets in `skill_prefs.json`!):
   ```bash
   fractalpus skill-config set setup-keys --scope repo --mark-onboarded --set key=value
   ```
   *(On repeat runs, apply saved defaults seamlessly and honor one-off natural-language overrides without nagging.)*

## 1. Quick Setup

Check whether keys are already detected (prints boolean/source status only — never key values):

```bash
fractalpus keys status --json
```

Store both keys echo-free, apply recommended price-sorted routing, and verify live connectivity:

```bash
fractalpus keys set --both --prompt --whitelist-recommended --verify-live
fractalpus keys whitelist --recommended --routing-mode floor --json
```

Common variations:

- **Single provider:** `fractalpus keys set --openrouter --prompt --whitelist-recommended --verify-live` or `fractalpus keys set --jev --prompt --verify-live`
- **Windows user environment:** add `--persist-user-env` to save in `HKCU\Environment` directly via `winreg`
- **Non-interactive:** use `--from-file <path>` or `--stdin`
- **Offline / no keys:** silence onboarding reminders with `fractalpus playbook dismiss-keys-nudge` (re-enable anytime with `fractalpus playbook reset-keys-nudge`)

## 2. Verify Live Connectivity

```bash
fractalpus keys verify --provider jev --json   # checks GET /v1/models + POST /v1/systemone
fractalpus keys verify --provider all --json   # checks OpenRouter and hosted jev-1.16.0
fractalpus capabilities --verify-live
fractalpus doctor --json
```

## 3. Routing & Cost Defaults

- **OpenRouter default:** `deepseek/deepseek-v4.1-flash-1214:floor` with `provider.sort="price"` for low-cost, high-context synthesis without artificial `max_tokens` truncation or `$1`/`$25` caps.
- **Avoid `:nitro` / `sort="throughput"` as a default** — it routes to pricier endpoints for minimal latency gain. Preview routing decisions anytime:
  ```bash
  fractalpus keys route --task bulk_logs --explain --json
  fractalpus keys route --task general --privacy privacy_strict --json
  ```
- **Hosted Jev note:** `jev-1.16.0` calls Typesafe AI's hosted HTTPS API (`JEV_API_BASE` from `fractalpus.config.json`). It is never local-only or `$0` — only local deterministic checks run offline at `$0`.

## 4. Key Lookup Order

Both providers check the same locations in order:

1. Process environment (`OPENROUTER_API_KEY` / `JEV_API_KEY`)
2. Key-file environment variable (`OPENROUTER_API_KEY_FILE` / `JEV_API_KEY_FILE`)
3. Untracked `.ops/fractalpus.local.json` (`openrouter_key_file` / `jev_key_file`)
4. Repo-local keyfiles: `.ops/.jev.key`, `.ops/jev.key`, `.ops/.openrouter.key`, `.ops/openrouter.key`
5. Global store `~/.fractalpus/secrets.json` (`0o600` on POSIX)
6. Windows user registry (`HKCU\Environment`)

## Safety Rules

- **Plain English by Default:** Keep setup instructions and key status summaries in crisp, plain human English. Never leak raw secrets or internal jargon (`cid=`, `slot=`, `conflict-cone`, `S0/S1/S2`, `MAST-tagged`, raw UUIDs, or internal hook names) in user replies unless the user explicitly asks for verbose or debug details.
- Never paste raw API keys into chat when `--prompt`, `--from-file`, or `--stdin` is available.
- Never log or commit `~/.fractalpus/secrets.json`, `.ops/fractalpus.local.json`, or `.ops/*key*` files.
- Remove stored keys anytime with `fractalpus keys clear --all` (or `--openrouter` / `--jev`).
- Extended guide: [JEV-SETUP.md](../../docs/guide/JEV-SETUP.md).

## Advanced / Power-User Options
- **Non-Interactive & OS-Level Storage:** Pass `--from-file <path>` or `--stdin` for scripted setups, or add `--persist-user-env` on Windows to save directly to `HKCU\Environment` via `winreg`.
- **Routing Inspection:** Preview live routing decisions with `fractalpus keys route --task bulk_logs --explain --json` or `fractalpus keys route --task general --privacy privacy_strict --json`.
- **Offline / Unkeyed Mode:** Silence onboarding reminders with `fractalpus playbook dismiss-keys-nudge` (re-enable anytime with `fractalpus playbook reset-keys-nudge`).

## 1-Tap Contextual Handoffs
Offer only the next steps relevant to the outcome using native auto-invoke syntax:
- [swarm-status](slashCommand;swarm-status) — Confirm live health, capabilities, and `doctor` status after configuring keys.
- [ghost-hands](slashCommand;ghost-hands) — Put hosted `jev-1.16.0` visual grounding and OpenRouter synthesis to work on real desktop/browser tasks.
- [guide](slashCommand;guide) — Choose your next Fractalpus workflow now that keys and routing are configured.
- [feedback](slashCommand;feedback) — Log local-only key setup or routing friction notes.
