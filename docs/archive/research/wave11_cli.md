# Wave 11 CLI Reference (Contract C.3 & M-WATCH)

This document specifies the Wave 11 CLI surface, exit-code contract, receipt schema, config-gated live Jev PR gate hook, and post-`W11-CFG` additive ergonomics for `fractalpus`.

> **Cross-epic serialization note:** `README.md`, `llms.txt`, and `docs/AGENT-SETUP.md` are intentionally **not** modified by this wave. They will be updated in a single rebase commit after `W11-LORE` (`#242`) merges to `main` (per Skeptic P1-M2 / `check_public_hygiene.py`).

---

## 1. `fractalpus watch <subcmd>`

Standing evidence watch and idempotent wake CLI backed by `jev_watch`.

```text
fractalpus watch <subcmd> [options]
```

- Monitors standing evidence conditions and emits idempotent wake signals when tracked state changes.
- Designed to be safe under repeated polling and deterministic replay.
- If `jev_watch` is unavailable in the environment, the CLI exits cleanly with return code `1` and a diagnostic message.

## 2. `fractalpus crosscheck`

4-variant behavioral crosscheck CLI backed by `behavioral_crosscheck`.

```text
fractalpus crosscheck --base <sha> --a <sha> --b <sha> [options]
```

- Evaluates the interaction between candidate commits `--a` and `--b` relative to `--base` across the four variants (base, A, B, merged A+B).
- Emits structured JSON conforming to the `crosscheck_result` schema below.
- If `behavioral_crosscheck` is absent, the CLI exits with return code `3` and emits JSON with verdict `inconclusive_env_error`.

## 3. `fractalpus train run --crosscheck`

Merge-train integration for running behavioral crosschecks as part of train execution.

```text
fractalpus train run [options] --crosscheck [--crosscheck-policy {advisory,gate}] [--crosscheck-cmd <cmd>]
```

- `--crosscheck`: Enables the 4-variant behavioral crosscheck step and attaches `crosscheck_result` to the train receipt without altering existing receipt keys.
- `--crosscheck-policy {advisory,gate}`:
  - `advisory` (non-blocking): Records `interaction_found`, `branch_already_broken`, `inconclusive_merge_conflict`, and `inconclusive_env_error` in `crosscheck_result` and does **not** fail the train.
  - `gate` (blocking): Passes only on `no_interaction_in_probes` (`passed == true`, exit `0`). Any other verdict (`interaction_found`, `branch_already_broken`, `inconclusive_merge_conflict`, `inconclusive_env_error`) fails the train with `failure_stage = "behavioral_crosscheck"` and exit `1`.
- `--crosscheck-cmd <cmd>`: Overrides the default crosscheck command invoked by the merge train.

---

## 4. Frozen Exit Code Table (Contract C.3)

| Command | Exit `0` | Exit `1` | Exit `2` | Exit `3` |
| --- | --- | --- | --- | --- |
| `fractalpus watch <subcmd>` | Clean completion | Error, `jev_watch` unavailable, or `budget_exhausted` | Invalid arguments | — |
| `fractalpus crosscheck` | `no_interaction_in_probes` | `interaction_found` or `branch_already_broken` | Invalid arguments | `inconclusive_merge_conflict` or `inconclusive_env_error` (including absent `behavioral_crosscheck`) |
| `fractalpus train run --crosscheck` | Train passed (`advisory`: any crosscheck verdict; `gate`: `no_interaction_in_probes`) | Train failed (under `gate`, any non-passing verdict sets `failure_stage = "behavioral_crosscheck"`) | Invalid arguments | — |

---

## 5. `crosscheck_result` Receipt Schema

When `--crosscheck` is enabled, the merge-train receipt includes a `crosscheck_result` object while preserving all existing receipt keys unchanged.

### Verdict Enum

- `no_interaction_in_probes` — No behavioral interaction detected across the four variants.
- `interaction_found` — Combined merge exhibits behavior not explained by either branch alone.
- `branch_already_broken` — One or both candidate branches already fail relative to `--base`.
- `inconclusive_merge_conflict` — Merge conflict prevented evaluating the combined variant.
- `inconclusive_env_error` — Environment, missing dependency (`behavioral_crosscheck`), or probe execution error prevented a conclusive result.

### Example Payload

```json
{
  "crosscheck_result": {
    "verdict": "no_interaction_in_probes",
    "base": "<base-sha>",
    "a": "<a-sha>",
    "b": "<b-sha>",
    "policy": "gate",
    "cmd": "<optional-crosscheck-cmd>",
    "exit_code": 0,
    "summary": "<concise-diagnostic-summary>",
    "probes": []
  },
  "failure_stage": "behavioral_crosscheck"
}
```

> `failure_stage = "behavioral_crosscheck"` is set on the train receipt only when `--crosscheck-policy gate` fails on a non-`no_interaction_in_probes` verdict.

---

## 6. Config-Gated Live Jev PR Gate Hook

The live Jev PR gate hook is controlled by `jev.live_hooks.merge_train_pr_gate`:

- **Default:** Off (`false`).
- **Requirements:** Requires both `W105-J` (`compute_judgment_cache_key`) and `is_configured()` to be satisfied before executing.
- **Safety invariant:** Strictly **fail-open** and **advisory**. Errors or missing configuration never block a train, and a passing Jev judgment **never** bypasses deterministic test suites or `--crosscheck-policy gate` failures.

---

## 7. Post-`W11-CFG` Additive CLI Ergonomics

- `fractalpus models set --ban-mode {merge,replace} --unban <model>`:
  - `--ban-mode merge` merges new entries with the existing ban list; `--ban-mode replace` replaces the list.
  - `--unban` removes specified model(s) from the ban list.
  - Delegates ban checks to `config_loader.is_model_banned(..., cfg=...)` when available.
- `fractalpus gear show`:
  - Reads the effective merged configuration, including user-level custom gears (e.g., via `FRACTALPUS_USER_CONFIG` or user config file).
- `fractalpus gear set <name>`:
  - Accepts custom gear names (such as `full-effort`) without hardcoded argparse `choices` rejection; names are validated via `validate_gear_name`.
