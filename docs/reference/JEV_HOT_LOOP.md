# JEV Hot Loop (`PostToolUse` Spooled Output Filtering)

Operator guide for wiring `PostToolUse` `run_command` spooled output filtering to `jev-1.16.0` under **Frozen Contract E**.

## Purpose

When `run_command` produces large output that is spooled to disk, the `PostToolUse` hook filters and ranks output tiles before returning context to the agent. Under Frozen Contract E, the hook can optionally delegate tile selection to `jev-1.16.0` while preserving deterministic local fallback and zero-network defaults in CI and clean checkouts.

## Configuration Schema (`jev` block)

Configure the `jev` block in `~/.fractalpus/config.json` (user-level) or `.ops/fractalpus.local.json` (repo-local override). Clean repositories default `jev.live_hooks.tool_output_filter` to `false` so CI stays zero-network.

```json
{
  "jev": {
    "enabled": false,
    "model": "jev-1.16.0",
    "live_hooks": {
      "tool_output_filter": false
    },
    "budget": {
      "max_tiles_per_call": 16,
      "max_input_bytes": 131072,
      "timeout_s": 4.0,
      "max_retries": 1,
      "verify_order": true
    },
    "fail_open": true,
    "allow_shared_cache": false
  }
}
```

| Field | Type | Default / Constraint | Description |
| --- | --- | --- | --- |
| `jev.enabled` | bool | `false` | Master switch for JEV live calls. |
| `jev.model` | string | `"jev-1.16.0"` | Target judgment model identifier. |
| `jev.live_hooks.tool_output_filter` | bool | `false` | Enables live JEV filtering on `PostToolUse` `run_command` spooled output. Must remain `false` in clean repos for zero-network CI. |
| `jev.budget.max_tiles_per_call` | int | `<= 16` | Maximum output tiles sent per judgment call. |
| `jev.budget.max_input_bytes` | int | `<= 131072` | Maximum serialized input payload size (128 KiB). |
| `jev.budget.timeout_s` | float | `<= 4.0` | Per-call timeout budget in seconds. |
| `jev.budget.max_retries` | int | `>= 0` | Retry ceiling for transient errors before fail-open fallback. |
| `jev.budget.verify_order` | bool | `true` | Enables choice-rotation order verification on live judgments. |
| `jev.fail_open` | bool | `true` | Returns deterministic local spooled output on any error or timeout. |
| `jev.allow_shared_cache` | bool | `false` | Controls whether judgment cache entries may be shared across runs. |

## W105-J Activation Gate

Production live calls require `jev_adapter.compute_judgment_cache_key` before dispatching to `jev-1.16.0`.

- **Evidence digest vs. judgment cache key:** The raw evidence digest identifies the spooled content alone. The judgment cache key incorporates model version, prompt/schema parameters, and budget settings so stale or cross-version judgments cannot collide with new evaluations.
- **Choice rotation verification:** When `verify_order` is enabled, tile choice order is rotated and cross-checked to guard against positional bias before a live result is accepted.

## Fail-Open Behavior & Zero-Secret Key Resolution

- **Key resolution order:** API keys are resolved exclusively via `jev_adapter.resolve_api_key()` in strict precedence:
  `env > env_file > local_config > winreg > none`
- **Zero-secret handling:** Keys are never stored in repo configuration files, never serialized into cache keys, and never logged or emitted in hook output.
- **Deterministic fail-open:** If the host is offline, no key is found, or the provider returns `429`, `529`, or exceeds `timeout_s`, the hook fails open and returns deterministic local spooled output without blocking the agent loop.

## Rollback Instructions

No code changes are required to disable live JEV filtering:

1. Open `~/.fractalpus/config.json` or `.ops/fractalpus.local.json`.
2. Set `"tool_output_filter": false` under `jev.live_hooks` (or set `"enabled": false` under `jev`).
3. Re-run the affected command; the hook immediately reverts to deterministic local spooled output.

## Verification & Mutation Gate Recipes

Run unit tests for the spooled output filter:

```bash
pytest tests/test_tool_output_spooled_filter.py
```

Run the public hygiene check to confirm zero local paths, secrets, or RFC1918 IPs:

```bash
python scripts/check_public_hygiene.py
```

### 4-Stage Mutation Gate

Verify that tests genuinely enforce live-path wiring instead of passing trivially:

1. **Baseline green:** Run `pytest tests/test_tool_output_spooled_filter.py` and confirm all tests pass.
2. **Mutate:** Temporarily restore hardcoded `live=False` at the `PostToolUse` filter call site.
3. **Assert red:** Run `pytest tests/test_tool_output_spooled_filter.py` and confirm the live-hook test fails.
4. **Restore green:** Revert the mutation and re-run `pytest tests/test_tool_output_spooled_filter.py` to confirm green.

## Hygiene Checklist

- Zero local absolute paths (no Windows drive paths or user home directories).
- Zero secrets, tokens, or API keys.
- Zero RFC1918 private IP addresses.
