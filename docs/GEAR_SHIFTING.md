# Automatic Transmission Gear Shifting (`fractalpus gear`)

Wave 8.5 / Epic E / Sub-Issue `#181` introduces **automatic transmission gear shifting** so the human operator (or an autonomous agent within bounds) can tune model-tier buckets org-wide or per scope.

## 1. Gear Ladder (`gears` in `fractalpus.config.json` / `.ops/fractalpus.json`)

| Gear | Purpose | Default `intelligence_range` | `max_escalation_pct` |
|------|---------|------------------------------|----------------------|
| `eco` | Quota-stretch default; escalate only critical hooks/secrets/contracts | `["low", "medium"]` | `5` |
| `cruise` | Balanced default with auto-shift on elevated risk or repeated failures | `["low", "medium"]` | `15` |
| `high` | High-velocity complex work with upper buckets on L1/L2 | `["medium", "high"]` | `35` |
| `overdrive` | Max capability within `banned_models` (explicit human opt-in) | `["high", "high"]` | `100` |

Each gear defines:
- `models`: candidate lists for `l0`, `l1`, `l2`, `l3`, `worker`, `peer_sniper`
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
4. **Hard safety clamp** — `banned_models` (`universal_substrings` and `child_only_substrings`) always wins and drops any banned candidate. If banning empties a tier's primary bucket, `resolve_gear` guarantees a non-empty fallback to the highest allowed non-banned model across gears/tiers and records the reason in `fallback_reason` (both in `--json` output and in `gear show` CLI text).

## 4. Audit Receipt Logging

Every `gear set` call appends a compact JSONL entry to `.ops/routing_ledger.jsonl` containing:
- `timestamp`, `event`, `actor_slot`, `scope`, `from_gear`, `to_gear`, `reason`, `jev_status`, `confidence`.
