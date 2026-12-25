# Mutation Gate (`scripts/mutation_check.py`)

The Mutation Gate verifies that tests actually catch failures in the capabilities a PR claims to implement, rather than passing silently through fallbacks or swallowed exceptions.

## Principle

> Every claimed capability must have a test that fails when that capability is deliberately removed or bypassed. Graceful fallbacks must emit explicit telemetry (`invoked`, `status`, `fallback_reason`), and assertions must always sit **outside** production `except Exception` handlers.

## Origin — Wave 8.5 Audit Catches

Two independent `v1.5.0` audit catches motivated this gate:

1. **Silent `unavailable` fallback:** `routing_bandit.py` and `jev_adapter.py` silently returned `unavailable` (exit `0`, `0` network calls) because the expected adapter functions were missing.
2. **Swallowed `AssertionError`:** `tests/test_done_schema_rsi.py` raised `AssertionError` inside a mock that was swallowed by `get_conv_state`'s `except Exception` handler, returning `"ERR(AssertionError)"` (exit `0`) and passing the test.

## CLI Usage

```bash
python scripts/mutation_check.py \
  --file <path> \
  --find "<original snippet>" \
  --replace "<mutated snippet>" \
  --cmd "<test command>" \
  [--json]
```

### Flags

| Flag | Required | Description |
| --- | --- | --- |
| `--file` | Yes | Path to the source file to mutate temporarily. |
| `--find` | Yes | Exact substring to locate in `--file`. |
| `--replace` | Yes | Replacement substring that deliberately breaks or bypasses the claimed path. |
| `--cmd` | Yes | Test command to execute against the mutated file. |
| `--json` | No | Emit a structured JSON receipt to stdout. |

### Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | **Mutation killed** — the test command failed (non-zero exit) against the mutant, confirming the test detects the fault. |
| Non-zero | **Mutation survived** (tests still exited `0`) or an error occurred (e.g., missing file, `--find` not matched, or restore failure). |

### SHA-256 Restore Guarantee

Before applying the mutation, `scripts/mutation_check.py` records the original file's SHA-256 digest and contents. In a `finally` block (including on test failure, timeout, or interrupt), it restores the original bytes and verifies that the post-run SHA-256 matches the pre-run digest.

## Examples

Verify a capability test fails when the return path is bypassed:

```bash
python scripts/mutation_check.py \
  --file src/example.py \
  --find "return compute_result(payload)" \
  --replace "return None" \
  --cmd "pytest tests/test_example.py -q"
```

Emit machine-readable JSON for CI or PR verification receipts:

```bash
python scripts/mutation_check.py \
  --file src/example.py \
  --find "if not valid:" \
  --replace "if False:" \
  --cmd "pytest tests/test_example.py -q" \
  --json
```

## PR Workflow & Escalation

Run the `mutation_verifier` role (`pcp/roles/mutation_verifier.md`) as a lightweight parallel `gemini-helium-low` lane on PRs. Escalate to `peer_sniper` only when mutation results are ambiguous (for example, flaky tests or unclear coverage boundaries).

## W105-J Jev Adapter Mutation Gate

This gate verifies that the Jev adapter's cache isolation, mapping criteria rotation, and second-pass verification failure handling are actively enforced by both `adapter_probe.py` and the pytest suites.

### Disposable Isolated Worktree Setup & Cleanup

Run all mutations inside a disposable detached worktree located outside the main checkout:

```bash
git worktree add --detach <disposable_path> <ref>
```

After all mutants are verified and restored, remove the disposable worktree and prune stale metadata:

```bash
git worktree remove --force <disposable_path>
git worktree prune
```

### Clean Green Control Requirement

Run both control checks **before** applying each mutant and **after** restoring each mutant:

- `python <probe_path>/adapter_probe.py <repo_root>` -> exit `0` (`judgment_cache.pass == true`, `judgment_cache.requests == 3`, `mapping_rotation.pass == true` across `biased`, `stable`, and `lost`).
- `python -m pytest -v tests/test_jev_order_verification.py tests/test_jev_cache_isolation.py` -> pass.

### Mandatory Mutants (Applied One at a Time)

| Mutant | Fault Injection | Required `adapter_probe.py` Failure (Exit `1`) | Required Pytest Failure |
| --- | --- | --- | --- |
| **Mutant 1 (State-Only Cache Reuse)** | Revert cache lookup/store to `state_digest` only, bypassing the `jev:judgment:v2:` key and `caller_scope` isolation. | `judgment_cache.pass == false`, `new_id == false`, `same_id_new_question == false`, `requests < 3` | `tests/test_jev_cache_isolation.py` |
| **Mutant 2 (Disable Mapping Criteria Rotation)** | Skip `Mapping` in `_rotate_choice_questions` (or serialize `criteria` with `sort_keys=True`). | `mapping_rotation.pass == false`, `wire_orders` no longer `[["z", "a", "m"], ["a", "m", "z"]]` | `tests/test_jev_order_verification.py` |
| **Mutant 3 (Swallow Failed Second Verification Response)** | Ignore `rot_status != "ok"` on pass 2 (for example, when `TimeoutError("fixture loss")` occurs on call 2). | `mapping_rotation.lost.pass == false`, `mapping_rotation.pass == false` | `tests/test_jev_order_verification.py` |

### Strict Killed-Mutant Rule

- Exit `2` (`{"error": "<ExcType>", "status": "incompatible_harness"}`), compile failures, `SyntaxError`, or unrelated broken tests **never** count as killed mutants.
- Only a clean exit `1` failure from the matching probe check and pytest module counts as killed.

### Live Canary Discipline

- **Three separate receipts:** Record (1) **transport count** (HTTP calls sent), (2) **returned result** (raw parsed response), and (3) **consumed decision** (post-verification/fallback decision actually acted on).
- **Offline gap honesty:** Record the offline gap honestly when no authorized synthetic canary key is configured; never claim `live_verified` from offline fixture probes.
