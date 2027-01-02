---
name: setup
description: Configure this repo, API keys, model presets, and gear limits. (Fractalpus)
---

# setup — Repo Init, API Keys, Model Presets & Gear Limits

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run setup-and-heal`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Unified configuration hub for Fractalpus: check install state, initialize a repository cleanly, store optional API keys echo-free, and tune model tiers and gear presets with reversible dry-run diffs. Behavior follows `docs/guide/EMERGENT-ONBOARDING.md`.

Fractalpus builds itself continuously with real tests and safety checks, and can work on any project you point it at. All local orchestration and deterministic SmartScripts run offline at `$0` with zero API keys required. Hosted `jev-1.16.0` (TypeSafe AI) and OpenRouter `:floor` routing are optional paid or keyed enhancements.

## Install Check & Harness Awareness

1. Check install state first:
   ```bash
   fractalpus --version
   ```
2. If missing, install exclusively from **GitHub Releases** (`https://github.com/josh-p-dev/Fractalpus/releases/latest`) for the user's OS (Windows, macOS, or Linux). Do not direct users to clone the source repository or install from bare PyPI.
3. Adapt cleanly to the active coding harness (Antigravity, Claude Code, Codex, Cursor, Windsurf, or Gemini CLI) — use plain CLI commands outside Antigravity rather than harness-internal link syntax.

## Emergent Configuration Rules

1. **Inspect read-only first** (key presence returns booleans/sources only — never secret values):
   ```bash
   fractalpus skill-config get setup --repo-root . --json
   fractalpus keys status --json
   fractalpus gear show --json
   ```
2. **Configure from ordinary intent:** Derive only the configuration changes the user actually asked for or the repo concretely needs. Ask at most one meaningful question when genuine ambiguity matters.
3. **Keep permissions independent:**
   - `autonomy != spend`
   - `expertise != complexity`
   - `brevity != inexperience`
   - `available integrations != permission to enable`
4. **Never request secrets in chat.** Use echo-free local CLI prompts only.
5. **Dry-run diffs & explicit approval:** Show exact commands, scope (`repo`, `global`, or `all_enrolled`), affected files, and before/after diffs before writing anything. Wait for explicit scoped approval.

Persist non-secret defaults in `.ops/skill_prefs.json` only when requested:
```bash
fractalpus skill-config set setup --scope repo --mark-onboarded --set key=value
```

## 1. Repository Initialization (`fractalpus init`)

Agents run in non-TTY shells — **never** run `--interactive` commands.

```bash
# Default "balanced" profile (non-interactive)
fractalpus init --autonomy balanced --yes --auto

# Explicit profile + feature toggles
fractalpus init --autonomy high --yes --auto --autopilot --no-auto-upgrade --ghost-hands --adhoc-mode advisory
```

| Profile | Gear | Parallelism | Autopilot | Auto-Upgrade | Release Train | Ghost Hands | Adhoc Mode |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `careful` | `cruise` | conservative (`2` slots) | OFF | OFF | OFF | OFF | `off` |
| `balanced` *(default)* | `high` | `unlimited` | OFF | OFF | OFF | ON | `advisory` |
| `high` | `high` | `unlimited` | ON | OFF | OFF | ON | `advisory` |
| `ultra-aggro` | `overdrive` | `unlimited` | ON | ON | ON | ON | `off` |

Toggle flags: `--autopilot` / `--no-autopilot`, `--auto-upgrade` / `--no-auto-upgrade`, `--release-train` / `--no-release-train`, `--ghost-hands` / `--no-ghost-hands`, `--adhoc-mode {off,advisory,enforce}`, `--airgap`, `--auto`, `--codex-hooks`.

What init creates: `.git/info/exclude` entries (keeps `git status` clean), `.ops/fractalpus.json`, minimal `AGENTS.md` pointer, `.ops/CAPABILITY_PLAYBOOK.md`, `.ops/MISSION.json`, and `.ops/CURRENT.md`.

## 2. Echo-Free API Keys (`fractalpus keys`)

Keys are entered echo-free via `getpass.getpass()`, never echoed to chat, logs, or git.

```bash
# Check detection status (booleans/sources only)
fractalpus keys status --json

# Store both keys echo-free + recommended price-sorted routing + verify live
fractalpus keys set --both --prompt --whitelist-recommended --verify-live
fractalpus keys whitelist --recommended --routing-mode floor --json

# Single provider or verification
fractalpus keys set --openrouter --prompt --whitelist-recommended --verify-live
fractalpus keys set --jev --prompt --verify-live
fractalpus keys verify --provider all --json

# Clear stored keys
fractalpus keys clear --all   # or --openrouter / --jev
```

Routing & privacy notes:
- **OpenRouter default:** `deepseek/deepseek-v4.1-flash-1214:floor` with `provider.sort="price"` (avoid `:nitro` / `sort="throughput"` as a default).
- **Hosted Jev note:** `jev-1.16.0` calls the hosted TypeSafe System-1 API endpoint configured in `fractalpus.config.json` — never describe it as local-only or `$0`.
- **Offline / no keys:** Silence reminders with `fractalpus playbook dismiss-keys-nudge` (`reset-keys-nudge` to re-enable).
- **Key lookup order:** process env -> `*_API_KEY_FILE` -> `.ops/fractalpus.local.json` -> `.ops/.{jev,openrouter}.key` -> `~/.fractalpus/secrets.json` -> Windows `HKCU\Environment`.

## 3. Model Presets & Gear Limits (`fractalpus gear`)

Resolve live effective models via `fractalpus models status` (configured in `fractalpus.config.json` / `.ops/fractalpus.json`). Banned-model substrings are enforced fail-closed.

```bash
# Inspect preset payloads (read-only)
fractalpus gear interview --round 1 --ask-question-payload --json
fractalpus gear interview --answers-json '{"gearing_preset":"custom"}' --round 2 --ask-question-payload --json

# Build spec and preview diff before writing (zero writes)
fractalpus gear interview --answers-json '<answers_json>' --build-spec --json > .ops/model_gearing_spec.json
fractalpus gear apply-spec --spec-file .ops/model_gearing_spec.json --dry-run

# Apply only after explicit user approval (BOM-less UTF-8, LF)
fractalpus gear apply-spec --spec-file .ops/model_gearing_spec.json --json
fractalpus gear apply-spec --spec-file .ops/model_gearing_spec.json --scope all_enrolled --json
```

`--scope all_enrolled` is atomic all-or-nothing (aborts all writes if any repo fails validation).

## 4. Verification & Optional Cross-Family PR Reviewer

```bash
fractalpus status --repo .
fractalpus doctor --fix
fractalpus capabilities --verify-live
```

When a local Claude Code CLI (`claude`) is detected, cross-family PR review (`claude -p`) is **never** enabled silently and makes **zero API calls** when disabled:

```bash
fractalpus peer-review explain
fractalpus peer-review status
fractalpus peer-review enable claude-code    # explicit opt-in (or: fractalpus init --enable-claude-sniper)
```
