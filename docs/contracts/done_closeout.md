# `DONE.json` Closeout Contract

Canonical schema: [`schemas/done.schema.json`](../../schemas/done.schema.json)
Enforcer: [`scripts/org_bus.py`](../../scripts/org_bus.py) (`validate_json_packet(..., kind="done")`, `fractalpus bus validate --kind done`)

## Required Keys

Every strict v2 `DONE.json` closeout packet (`validate --kind done --strict` or `schema_version >= 2`) MUST contain all 9 required keys. Legacy callers without `--strict` remain backward-compatible with the 5-key subset (`slot`, `status`, `conversation_id`, `deliverable_path`, `completed_utc`).

| Key | Type | Constraint |
| --- | --- | --- |
| `slot` | `string` | Non-empty slot identifier |
| `role` | `string` | Non-empty role name (e.g., `builder`, `verifier`) |
| `level` | `string` | Non-empty tier level (`L0`, `L1`, `L2`, `L3`) |
| `model` | `string` | Non-empty model identifier |
| `status` | `string` | One of `completed`, `blocked`, `handoff_requested` |
| `conversation_id` | `string` | Non-empty ID matching `pcp_card.json` / manifest |
| `deliverable_path` | `string` | Path to an existing, non-empty file |
| `completed_utc` | `string` | Valid ISO-8601 UTC timestamp |
| `gh_issue_updated` | `boolean` | Explicit `true` or `false` (`true` required when a ticket is bound) |

## Bounded `status` Inspection

- `org_bus.call_cs(method, payload, timeout=30.0)` accepts an explicit per-call `timeout`.
- `org_bus.get_conv_state(cid, timeout=...)` uses a bounded timeout controlled by `FRACTALPUS_CS_STATUS_TIMEOUT_S` (default `2.0` seconds).
- `cmd_status` skips live `GetConversation` RPC calls for cards that already have a valid `DONE.json` or an explicit `status` field, preventing `>3 minute` sequential hangs when ConversationService is slow or unreachable.
