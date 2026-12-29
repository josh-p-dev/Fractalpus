# Automatic Transmission Gear Shifting (`fractalpus gear`, `v3.6.0`)

Wave 8.5 / Epic E / Sub-Issue `#181` introduces **automatic transmission gear shifting** so the human operator (or an autonomous agent within bounds) can tune model-tier buckets org-wide or per scope.

Canonical `v3.6.0` defaults in `fractalpus.config.json`:
- **`gear_state.auto_transmission`:** `true`
- **`gear_state.default`:** `"cruise"` (`min_gear: "eco"`, `max_gear: "overdrive"`)
- **`fanout_cap`:** `null` across **all 4 gears** (`eco`, `cruise`, `high`, `overdrive`)
- **Models:** `l0: gemini-4-neon-high`, `l1: gemini-helium-high`, `l2/l3: gemini-helium-medium`, `worker/subagent/l3_subagent: gemini-helium-low`, `peer_sniper: gpt-6.3-astra` (`peer_sniper_enabled: false`)

## 1. Gear Ladder (`gears` in `fractalpus.config.json` / `.ops/fractalpus.json`)

| Gear | Purpose | `fanout_cap` | Default `intelligence_range` | `max_escalation_pct` |
|------|---------|--------------|------------------------------|----------------------|
| `eco` | Quota-stretch tier; escalate only critical hooks/secrets/contracts | `null` | `["low", "medium"]` | `5` |
| `cruise` *(default)* | Balanced default with auto-shift on elevated risk or repeated failures | `null` | `["low", "medium"]` | `15` |
| `high` | High-velocity complex work with upper buckets on L1/L2 | `null` | `["medium", "high"]` | `35` |
| `overdrive` | Max capability within `banned_models` (explicit human opt-in) | `null` | `["high", "high"]` | `100` |
| `full-effort` *(custom)* | Wave 11 full-effort envelope (defined via user/repo `gears`, default `rank: 50`) | `null` | `["low", "high"]` | `100` |

### Rev-32 Shift Budgets (`shift_budgets` in `fractalpus.config.json`)

| Threshold | Yellow | Red |
|-----------|--------|-----|
| Steps | `75` | `100` |
| Turns (L1/L2/L3) | `15` | `20` |
| Turns (`by_level.L0`) | `50` | `60` |
| Context % | `0.25` (25%) | `0.4` (40%) |
| Age (hours) | `1.0` | `2.0` |
| Transcript (MB) | `1.0` | `2.5` |
| Compactions (`pcp_rotation_compactions` / `red_compactions`) | `1` | `2` |

Custom user/repo gears can be defined alongside the built-in ladder with explicit `rank` values (`eco: 10`, `cruise: 20`, `high: 30`, `overdrive: 40`, custom default `50`) or ordered via `gear_order`. See [MODEL_GEARING_CONFIG.md](../reference/MODEL_GEARING_CONFIG.md) for the full 7-layer config precedence, custom gear slug rules, and the canonical `full-effort` JSON example.

Each gear defines:
- `rank`: numeric sort rank used for `[min_gear, max_gear]` clamping (optional; defaults per tier above)
- `models`: candidate lists for `l0`, `l1`, `l2`, `l3`, `worker`, `ghost_hands`, `peer_sniper`
- `ratios`: named routing ratios (optional)
- `intelligence_range`: `[min_effort, max_effort]`
- `shift_up_when`: thresholds (`noul_min`, `score_min`, `risk_globs`, `repeated_errors_min`)
- `shift_down_when`: mechanical criteria (`mechanical_globs`, `confidence_min`)
- `max_escalation_pct`: budget guardrail
- `rationale`: human- and agent-readable explanation

## 2. CLI Usage

```bash
# Show the active gear and safe model buckets
fractalpus gear show
fractalpus gear show --scope epic:180 --json

# Set org-wide or scoped gear and envelope
fractalpus gear set cruise --scope org --min-gear eco --max-gear high
fractalpus gear set high --scope epic:180
fractalpus gear set eco --scope path:docs/**
fractalpus gear set overdrive --scope slot:l2_w85e_gears --override
```

## 3. Deterministic Precedence

1. **Explicit human/CLI override** (`--override`) — may expand `[min_gear, max_gear]`.
2. **Narrowest matching scope** — `slot:<name>` > `epic:<N>` > `path:<glob>` > `org`.
3. **Autonomous agent / Jev shift** — hard-clamped inside `[min_gear, max_gear]`.
4. **Hard safety clamp** — mutable `banned_models` (`mode`: `"merge"` | `"replace"`, `universal_substrings`, `child_only_substrings`, `unban_substrings`, `child_only_unban_substrings`, and `allow_overrides`) always wins and drops any banned candidate not explicitly allowed. If banning empties a tier's primary bucket, `resolve_gear` guarantees a non-empty fallback to the highest allowed non-banned model across gears/tiers and records the reason in `fallback_reason` (both in `--json` output and in `gear show` CLI text). See [MODEL_GEARING_CONFIG.md](../reference/MODEL_GEARING_CONFIG.md) for full configuration details.

## 4. Audit Receipt Logging

Every `gear set` call appends a compact JSONL entry to `.ops/routing_ledger.jsonl` containing:
- `timestamp`, `event`, `actor_slot`, `scope`, `from_gear`, `to_gear`, `reason`, `jev_status`, `confidence`.
