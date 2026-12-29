# Model Gearing & Mutable Ban Configuration (`v3.6.0`)

This guide documents Fractalpus `v3.6.0`'s layered configuration precedence, mutable `banned_models`, custom `gears` / `gear_state` / `gear_order`, and the `jev` block.

> **Zero repo edits required:** Personal and machine-local overrides live in `~/.fractalpus/config.json` (or `~/.config/fractalpus/config.json`) without modifying any repository file.

## 1. 7-Layer Config Precedence

Layers are loaded and merged from lowest to highest precedence (later layers override earlier layers):

1. **Plugin default** (`fractalpus.config.json`)
2. **XDG user config** (`~/.config/fractalpus/config.json`)
3. **Home user config** (`~/.fractalpus/config.json`)
4. **Org config** (`.ops/ORG_CONFIG.json`)
5. **Repo config** (`.ops/fractalpus.json`)
6. **Local repo override** (`.ops/fractalpus.local.json`)
7. **Explicit config path** (`$FRACTALPUS_CONFIG`)
8. **Environment variables** (`FRACTALPUS_MODEL_*`, `FRACTALPUS_BANNED_MODELS`, `FRACTALPUS_BANNED_MODELS_MODE`, `FRACTALPUS_UNBAN_MODELS`)

> **User config override:** Setting `$FRACTALPUS_USER_CONFIG` overrides the user config file paths (`~/.config/fractalpus/config.json` and `~/.fractalpus/config.json`).

## 2. Opt-In `peer_sniper`, Allowlists & Mutable `banned_models`

By default in `fractalpus.config.json` and `fractalpus/config_loader.py`, external peer-sniper and cross-family reviewers are **strictly opt-in and disabled**:

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `models.peer_sniper_enabled` | `boolean` | `false` | Master switch for `peer_sniper` escalation (`gpt-6.3-astra`). Disabled by default — zero silent external API calls. |
| `models.allowed_l0_models` | `string[]` | see `fractalpus.config.json` | Allowed model IDs for L0 portfolio coordination. |
| `models.allowed_child_models` | `string[]` | see `fractalpus.config.json` | Allowed model IDs for L1/L2/L3/worker child tiers (`gemini-4-neon-high/medium/low`, `gemini-helium-high/medium/low`). |
| `models.allowed_peer_sniper_models` | `string[]` | `["gpt-6.3-astra"]` | Allowed model IDs when `peer_sniper_enabled` is explicitly set to `true`. |
| `peer_reviewers.codex.enabled` | `boolean` | `false` | Opt-in toggle for external Codex CLI peer reviews. |
| `peer_reviewers.claude_code.enabled` | `boolean` | `false` | Opt-in toggle for external Claude Code CLI peer reviews. |

`banned_models` supports merge-or-replace semantics and explicit unban/override lists so operators can safely opt into restricted models without editing plugin defaults. Default `universal_substrings` include `flash_lite`, `flash-lite`, `claude`, `anthropic`, `opus`, `sonnet`, `haiku`, `hydrogen`; default `child_only_substrings` include `carbon`, `neon-xhigh`.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `mode` | `"merge" \| "replace"` | `"merge"` | `"merge"` unions substrings with lower layers; `"replace"` replaces the inherited ban lists entirely. |
| `universal_substrings` | `string[]` | `[]` | Substrings banned across all tiers (L0, L1, L2, L3, worker, Ghost Hands). |
| `child_only_substrings` | `string[]` | `[]` | Substrings banned only for child/sub-agent tiers. |
| `unban_substrings` | `string[]` | `[]` | Substrings removed from `universal_substrings` (case-insensitive substring match). |
| `child_only_unban_substrings` | `string[]` | `[]` | Substrings removed from `child_only_substrings`. |
| `allow_overrides` | `string[]` | `[]` | Exact model IDs explicitly allowed even when matching a ban substring. |

**Backward compatibility:**
- Legacy configs that omit `mode` default to `"merge"`.
- Existing `universal_substrings` and `child_only_substrings` arrays continue to work unchanged.
- `unban_substrings`, `child_only_unban_substrings`, and `allow_overrides` are optional and default to empty lists.

## 3. Custom `gears`, `gear_state`, and `gear_order`

Operators and repos can define custom gears alongside the built-in ladder (`eco`, `cruise`, `high`, `overdrive`) configured in `fractalpus.config.json` and `scripts/gear_shifting.py` (`MODEL_TIERS = ("l0", "l1", "l2", "l3", "worker", "peer_sniper")`). Canonical `v3.6.0` `gear_state` defaults in `fractalpus.config.json` are `"auto_transmission": true`, `"default": "cruise"`, `"min_gear": "eco"`, `"max_gear": "overdrive"`, with `"fanout_cap": null` across **all 4 gears** (`eco`, `cruise`, `high`, `overdrive`).

Canonical default model tiers in `fractalpus.config.json`:
- `l0`: `gemini-4-neon-high`
- `l1`: `gemini-helium-high`
- `l2` / `l3`: `gemini-helium-medium`
- `worker` / `subagent` / `l3_subagent`: `gemini-helium-low`
- `peer_sniper`: `gpt-6.3-astra` (`peer_sniper_enabled: false`, opt-in only)

### Slug Rules & Rank Defaults

- **Slug pattern:** `^[a-z0-9][a-z0-9_-]{0,63}$` (lowercase alphanumeric start, up to 64 chars of `a-z`, `0-9`, `_`, `-`).
- **Default `rank` values:**
  - `eco`: `10`
  - `cruise`: `20`
  - `high`: `30`
  - `overdrive`: `40`
  - Custom gears (default when `rank` is omitted): `50`
- **`gear_order`:** Optional explicit ordering list of gear slugs. When omitted, gears are ordered by ascending `rank`.

### Gear Fields

- `rank`: numeric sort rank used to evaluate `[min_gear, max_gear]` clamps.
- `models`: per-tier candidate lists (`l0`, `l1`, `l2`, `l3`, `worker`, `ghost_hands`, `peer_sniper`).
- `ratios`: named routing ratios (e.g., `l1_routine`, `l1_critical`, `l2_critical`, `l3_complex`, `ghost_hands`).
- `intelligence_range`: `[min_effort, max_effort]`.
- `max_escalation_pct`: budget guardrail (`0`–`100`).
- `rationale`: human- and agent-readable description.

### Canonical `full-effort` Example

```json
{
  "banned_models": {
    "mode": "merge",
    "allow_overrides": ["gemini-4-carbon-high", "gemini-4-neon-high"]
  },
  "gear_state": {
    "default": "full-effort",
    "min_gear": "eco",
    "max_gear": "full-effort",
    "scopes": {}
  },
  "gears": {
    "full-effort": {
      "rank": 50,
      "models": {
        "l0": ["gemini-4-carbon-high", "gemini-4-neon-high"],
        "l1": ["gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-neon-low"],
        "l2": ["gemini-helium-high", "gemini-helium-medium", "gemini-helium-low"],
        "l3": ["gemini-helium-medium", "gemini-helium-low"],
        "worker": ["gemini-helium-low"],
        "ghost_hands": ["gemini-helium-low"],
        "peer_sniper": ["gpt-6.3-astra"]
      },
      "ratios": {
        "l1_routine": "gemini-4-neon-low",
        "l1_critical": "gemini-4-neon-high",
        "l2_critical": "gemini-helium-high",
        "l3_complex": "gemini-helium-medium",
        "ghost_hands": "gemini-helium-low"
      },
      "intelligence_range": ["low", "high"],
      "max_escalation_pct": 100,
      "rationale": "Full-effort Wave 11 envelope: Carbon High L0, Neon Low..High L1, Helium Low..High L2, Helium Low..Medium L3, Helium Low L4/Ghost Hands."
    }
  }
}
```

## 4. `jev` Block & Rev-32 Shift Budgets

`jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`), strictly optional with deterministic offline parity. In `fractalpus.config.json`, `jev.enabled` is `true` with `live_hooks: { "route_model": true, "done_audit": true }` (and fails open deterministically when `JEV_API_KEY` is unset).

Rev-32 `shift_budgets` defaults in `fractalpus.config.json`:
- `yellow_steps`: `75` · `red_steps`: `100`
- `yellow_turns`: `15` · `red_turns`: `20` (L1/L2/L3) · `by_level.L0`: `yellow_turns: 50`, `red_turns: 60`
- `yellow_context_pct`: `0.25` · `red_context_pct`: `0.4`
- `yellow_age_hours`: `1.0` · `red_age_hours`: `2.0`
- `yellow_transcript_mb`: `1.0` · `red_transcript_mb`: `2.5`
- `pcp_rotation_compactions`: `1` · `red_compactions`: `2`

```json
{
  "jev": {
    "enabled": true,
    "model": "jev-1.16.0",
    "live_hooks": {
      "route_model": true,
      "done_audit": true
    }
  }
}
```

> **Secrets live outside config:** Never commit or store API keys in any config file. Credentials are resolved strictly at runtime by `jev_adapter.resolve_api_key()`.

## 5. Related Documentation

- [GEAR_SHIFTING.md](../guide/GEAR_SHIFTING.md) — CLI usage, deterministic precedence, and routing ledger audit receipts.
