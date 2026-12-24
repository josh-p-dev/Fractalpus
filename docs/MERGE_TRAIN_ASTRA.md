# Merge Train Astra Audit & Jev Cascade (`#260`)

Operational reference for the integrated System-1 Jev pre-screen and System-2 Astra audit gate in `scripts/merge_train.py`, dispatched via `scripts/invoke_astra_portable.py`.

> **Strict Opt-In Default (`peer_sniper_enabled: false`):** External `peer_sniper`, Codex, and Claude Code invocations are **disabled by default** in `fractalpus.config.json` (`models.peer_sniper_enabled: false`, `peer_reviewers.codex.enabled: false`, `peer_reviewers.claude_code.enabled: false`). Zero silent external API calls are made unless explicitly enabled or opted in via CLI flags (`--astra-audit`) or stubbed offline via `--astra-cmd`.

## CLI Flags

### `scripts/merge_train.py run`

| Flag | Default | Purpose |
| --- | --- | --- |
| `--astra-audit` | `false` | Manually opt in to the post-test/post-crosscheck Astra audit pass (even on gears below rank `30`). |
| `--astra-policy {gate,warn,off}` | unset (`None`) | Effective enforcement policy. Defaults to `gate` when auto-enabled by gear, `warn` when manually enabled via `--astra-audit`. `off` unconditionally disables the audit (`reason: "policy_off"`). |
| `--astra-cmd "<cmd>"` | `""` | Custom adversarial command override (bypasses default `invoke_astra_portable.py` invocation; used for offline/CI stubs). |
| `--risk-gate` | `false` | Enables the pre-merge high-risk path gate (`HIGH_RISK_EXACT_FILES` / `HIGH_RISK_PREFIXES`), which fails closed on non-zero exit or empty/whitespace output (`F-09`). |

### `scripts/invoke_astra_portable.py`

| Flag | Default | Purpose |
| --- | --- | --- |
| `--mode {audit,review,challenger}` | `audit` | Execution mode (`audit` runs read-only `-s read-only`; `challenger` runs `--worktree -s workspace-write`; `review` enforces a single mutually exclusive selector). |
| `--effort {low,medium,high,xhigh,max}` | `xhigh` (or `models.peer_sniper_effort`) | Reasoning effort passed to Codex (`F-06`: fallback default is `"xhigh"`). |
| `--codex-exe PATH` | auto-discover | Explicit path to the `codex` binary. Discovery order: `--codex-exe` -> `CODEX_CLI_PATH` -> `PATH` -> newest local Codex binary install. |
| `--meta-json PATH` | unset | Writes structured `PortableAstraReceipt` JSON (including optional `error` field on failure/timeout). |
| `-o, --output PATH` | unset | Stages output to a sibling temp file and atomically replaces `PATH` only on `exit_code == 0` with non-whitespace content. |
| `--timeout SECONDS` | `900` | Per-invocation timeout. Triggers process-group kill (`exit_code = 124`, `error = "timeout"`). When invoked from `merge_train.py`, an inner timeout (`_inner_astra_timeout`: `outer - 5` for `outer > 10`, `outer - 1` for `outer > 1`, else `1`) is passed so the inner dispatcher cleans up before the outer timeout fires. |
| `--policy-root PATH` | dispatcher repo root | Trusted policy/PCP root used for forbidden-pattern checks, model allowlists, default model/effort resolution, and PCP overlays — never the untrusted candidate `--cwd`. `merge_train.py` always passes `--policy-root <repo_root>`. |
| `--no-worktree` | `false` | In `--mode challenger`, omits `--worktree` while keeping `-s workspace-write`. Default challenger mode retains `--worktree -s workspace-write`. |
| `--skip-git-repo-check` | auto when `cwd/.git` missing | Included in `codex exec` argv (non-`review` modes) when `not (cwd / ".git").exists()`. |

## Gear Auto-On & Policy Matrix

Active gear is resolved from `gear_shifting` / `config_loader` with JSON fallback (`<repo>/.ops/fractalpus.json`, `<repo>/fractalpus.config.json`, `~/.config/fractalpus/config.json`). Default fallback gear is `("cruise", 20)`.

| Gear | Rank | Auto-On | Default Policy (if enabled) | Notes |
| --- | --- | --- | --- | --- |
| `eco` | `10` | No (opt-in via `--astra-audit`) | `warn` | Disabled (`gear_below_threshold` / `disabled`) unless opted in |
| `cruise` | `20` | No (opt-in via `--astra-audit`) | `warn` | Default fallback gear |
| `high` | `30` | Yes | `gate` | Auto-enables Astra audit |
| `overdrive` | `40` | Yes | `gate` | Auto-enables Astra audit |
| Custom (`rank >= 30`) | `>= 30` | Yes | `gate` | Auto-enabled by rank threshold (also `full-effort`) |
| Custom (`rank < 30`) | `< 30` | No (opt-in via `--astra-audit`) | `warn` | Opt-in only |

Passing `--astra-policy off` overrides both auto-on gears and `--astra-audit`, setting `enabled: false`, `verdict: "skipped"`, `policy: "off"`, and `reason: "policy_off"`.

## Trust Boundary Fix (`F-01`)

When `--astra-cmd` is not supplied, `merge_train.py` **always** invokes:

```text
<repo_root>/scripts/invoke_astra_portable.py
```

It **never** executes `<wt_path>/scripts/invoke_astra_portable.py` from the untrusted candidate worktree. Candidate code is passed strictly as the target `--cwd <wt_path>` under read-only audit mode (`--mode audit`).

## Execution Ordering (`F-16`) & 1-Pass/PR Dedup (`F-07`)

1. Speculative merge, AST drift check, and high-risk path evaluation (`--risk-gate`, which also covers `scripts/invoke_astra_portable.py`, `scripts/merge_train.py`, and `scripts/rsi_propose.py` per `F-17`).
2. `test_cmd` runs inside the ephemeral worktree.
3. Behavioral `crosscheck` runs (if enabled).
4. **Only after both `test_cmd` and `crosscheck` pass** (and not under `--dry-run`) does the Astra audit stage run (`F-16`).

An in-memory `astra_dedup_cache` keyed by canonical sorted subset `tuple(sorted((branch, head_sha), ...))` enforces a **1-pass-per-subset cap** across bisect retries (`F-07`) without poisoning individual `(branch, head_sha)` keys. When the exact same subset is re-evaluated, Astra is not re-invoked (`passes_used: 0`, `reason: "dedup_hit"`), and the cached verdict and severity counts are reused. When a multi-branch batch fails `astra_audit` under `gate`, `merge_train.py` does **not** bisect into individual branches or falsely blame clean branches: it records `culprit_branches: []`, `clean_branches: []`, `bisect_steps: 0`, and notes `unresolved batch attribution` in `error_summary`.

When **both** `--risk-gate` and `--astra-audit` are enabled on a high-risk subset and `--risk-gate` succeeds, its parsed result, elapsed time, session metadata, and `stubbed` flag are reused directly for the `astra_audit` stage so Astra runs only **once** per subset.

## System-1 Jev -> System-2 Astra Cascade (`Gap #3`)

Before invoking System-2 Astra, `merge_train.py` resolves `jev.enabled` and `jev.live_hooks.{pr_risk,merge_train_pr_gate}` via `config_loader.resolve_jev_config` (with raw JSON precedence fallback).

- **Master disable switch & strict booleans:** `jev.enabled === false` (or any non-`True` value, including strings like `"true"` / `"false"`) unconditionally disables both hooks and produces zero HTTP calls. Hook flags likewise require strict boolean `True`, and higher-precedence `false` overrides lower-precedence `true`.
- When enabled, it calls `jev_gates.evaluate_pr_gate(files=..., diff_text=..., issue_contract=..., live=True)` (reusing the subset's existing Jev advisory result when already executed).
- `risk_gate_result["jev_advisory"]` is preserved for backward compatibility when `merge_train_pr_gate` runs before early returns.
- **Fail-open to System-2 Astra:** if the Jev adapter is unconfigured, times out, or raises an exception, execution proceeds to System-2 Astra and records `jev_pr_risk_result` with `"status": "unavailable"`, `"enabled": true`, and `"reason"`.

## Fail-Closed Gate Semantics (`F-09`)

Under `policy == "gate"`, any of the following blocks the batch (`failure_stage = "astra_audit"`):

| Condition | Parsed `verdict` | `reason` | Behavior under `gate` / `warn` |
| --- | --- | --- | --- |
| `P0 > 0` or `P1 > 0` | `blocked` (`gate`) / `warn` (`warn`) | severity finding | `would_block: true`; fails batch under `gate`, passes under `warn` |
| Non-zero exit code | `error` (`gate`) / `warn` (`warn`) | `exit_<rc>` | `would_block: true`; fails batch under `gate`, passes under `warn` |
| Timeout (process-group kill) | `error` (`gate`) / `warn` (`warn`) | `timeout` | `exit_code: 124`, `would_block: true`; kills full process group (`taskkill /T /F /PID` on Windows, `os.killpg(..., SIGKILL)` on POSIX) |
| Empty or whitespace output | `error` (`gate`) / `warn` (`warn`) | `empty_output` | `would_block: true` (both stdout and `-o` empty) |
| Malformed JSON or unrecognized text | `error` (`gate`) / `warn` (`warn`) | `unparseable_output` | `would_block: true` |
| Explicit failure verdict/status/text (e.g., `{"verdict": "fail"}`, `{"status": "error"}`, `verdict: fail`) | `error` (`gate`) / `warn` (`warn`) | `explicit_verdict:<v>` / `explicit_status:<s>` / `explicit_text_failure` | `would_block: true`; fails closed even alongside `"no issues found"` |
| Invalid `severity_counts` (non-int, bool, negative, or non-dict) | `error` (`gate`) / `warn` (`warn`) | `invalid_severity_counts` | `would_block: true` |
| Contradictory receipt (`findings` count exceeds reported `severity_counts`) | `error` (`gate`) / `warn` (`warn`) | `contradictory_receipt` | `would_block: true` |
| Missing `codex` binary (`F-04`) | `error` (`gate`) / `warn` (`warn`) | `exit_1` (`codex_not_found`) | Structured JSON receipt returned with `exit_code: 1` (no raw traceback) |
| `exit_code == 0`, parseable, `P0 == 0` and `P1 == 0` | `pass` | — | `would_block: false`; batch passes |

`--risk-gate` likewise fails closed (`failure_stage = "risk_gate"`, `status = "fail"`) on non-zero exit code, empty/whitespace stdout, invalid/contradictory/unparseable output, or blocking findings (`P0 > 0` or `P1 > 0`), reusing `_parse_astra_output`.

## Receipt Schemas (Additive)

All 21 base receipt keys are preserved unchanged:
`status`, `base`, `branches`, `culprit_branches`, `clean_branches`, `failure_stage`, `ast_findings`, `conflict_files`, `risk_score`, `high_risk_files`, `risk_gate_result`, `crosscheck_result`, `test_returncode`, `test_stdout_tail`, `test_stderr_tail`, `error_summary`, `leaked_worktrees`, `leaked_refs`, `bisect_steps`, `bisect_trace`, `timestamp_utc`.

Two additive keys are appended:

### `astra_audit_result`

```json
{
  "enabled": true,
  "auto_on_gear": "high",
  "policy": "gate",
  "model": "gpt-6.3-astra",
  "effort": "xhigh",
  "passes_used": 1,
  "pass_cap": 1,
  "dedup_key": [["branch-a", "<head_sha>"]],
  "exit_code": 0,
  "elapsed_s": 12.34,
  "severity_counts": { "P0": 0, "P1": 0, "P2": 1, "P3": 0 },
  "verdict": "pass",
  "would_block": false,
  "reason": "",
  "output_sha256": "<sha256_or_null>",
  "session_id": "<uuid_or_null>",
  "stubbed": false
}
```

### `jev_pr_risk_result`

Either `null` (when Jev PR risk is disabled/not evaluated) or a status object:

```json
{
  "status": "unavailable",
  "enabled": true,
  "reason": "unconfigured"
}
```

## Offline & CI Stubbing

- **Stub at the merge train layer:** pass `--astra-cmd "<stub command>"` to `merge_train.py run`. Both `astra_audit_result.stubbed` and `risk_gate_result.stubbed` record `true` when `--astra-cmd` is supplied (or when receipt/meta JSON declares `"stubbed": true`), and stdout/output is still parsed with full fail-closed semantics.
- **Stub at the Codex binary layer:** pass `--codex-exe <path>` to `invoke_astra_portable.py` or set `CODEX_CLI_PATH=<path>` in the environment.
- **Offline wrapper health check:** run:

```bash
python scripts/invoke_astra_portable.py --self-test
```

This verifies PCP overlay + forbidden-pattern rejection, argv construction, `--dangerously-bypass-hook-trust` gating, and mutually exclusive `review` selector enforcement with zero network calls.
