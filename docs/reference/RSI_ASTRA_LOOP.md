# Operational RSI — Astra Borax Hunt & Challenger Tournament

> **Scope:** Additive `--astra-borax-hunt` / `--mode challenger` workflow on `scripts/rsi_propose.py`, disposable `git worktree` lifecycle, zero-leak cleanup guarantees, trust boundary, fail-closed receipt verification, exit codes, JSON schema, and offline/CI stubbing.
>
> **Strict Opt-In Default (`peer_sniper_enabled: false`):** External `peer_sniper`, Codex, and Claude Code invocations are **disabled by default** in `fractalpus.config.json` (`models.peer_sniper_enabled: false`, `peer_reviewers.codex.enabled: false`, `peer_reviewers.claude_code.enabled: false`). There are **zero silent external API calls** — `--astra-borax-hunt` / `--mode challenger` runs only when explicitly requested (or stubbed offline via `--challenger-cmd`).

## 1. Additive CLI Flags (`scripts/rsi_propose.py`)

All existing flags (`--ops-dir`, `--out-plan`, `--out-md`, `--out-scars`, `--min-frequency`, `--repo`, `--json`, `--self-test`) and default behavior remain unchanged. When neither `--astra-borax-hunt` nor `--mode challenger` is supplied, the report omits `borax_tournament` and exits `0`.

| Flag | Default | Validation / Semantics |
| --- | --- | --- |
| `--astra-borax-hunt` | `False` | Enables cross-harness counterexample/mutant hunt and challenger tournament on top mined finding(s). |
| `--mode {report,challenger}` | `report` | `challenger` implies and enables `--astra-borax-hunt`. |
| `--challenger-k` | `2` | Number of candidate worktrees (`cand-1`..`cand-k`). Must be `>= 1` (else stderr + exit `2`). |
| `--oracle-cmd` | `""` | Executable oracle command run inside each candidate worktree (`rc == 0` passes). Required for both `--astra-borax-hunt` and `--mode challenger`, failing fast with stderr and exit code `2` before creating any worktrees or running the tournament. Calling `run_borax_tournament(..., oracle_cmd="")` directly returns `verdict="error"` with `error="missing_oracle_cmd"` before creating any worktrees. |
| `--challenger-cmd` | `""` | Optional offline/CI stub override replacing the default portable Astra invocation. |
| `--worktree-root` | `<repo_root.parent>/<repo_root.name>-rsi-challenger-wt` | Directory holding disposable candidate worktrees (sibling to `repo_root`). |
| `--timeout` | `300.0` | Per-invocation timeout in seconds. Must be `> 0` (else stderr + exit `2`). |
| `--repo-root` | `""` | Optional git repository root override (defaults to `git rev-parse --show-toplevel`, falling back to the repository containing `scripts/rsi_propose.py`). |

When `report["borax_tournament"]` is present, Markdown brief rendering appends a concise `## Borax Hunt & Challenger Tournament` summary section.

## 2. Disposable `k=2` `git worktree` Lifecycle & Zero-Leak Cleanup

Each tournament run isolates candidates in detached worktrees pinned to the current `HEAD` commit (`base_sha` from `git rev-parse HEAD`):

1. **Run token:** Generated as `<utc_compact>_<pid>_<token_hex>` (UTC compact timestamp, PID, and 8 hex characters from `secrets.token_hex(4)`).
2. **Base resolution failure:** If `git rev-parse HEAD` fails in `repo_root`, the tournament fails closed with `verdict="error"`, `winner_id=None`, `leaked_worktrees=0`, `leaked_refs=0`, `cleanup_verified=True`, `cleanup_errors=[]`.
3. **Worktree creation:** Each candidate `i` (`1..k`) is created via:
   ```text
   git worktree add --detach <worktree_root>/<run_token>_cand-<i> <base_sha>
   ```
   Created worktree paths and any temporary refs are recorded immediately before entering execution. Dirty tracked or untracked files in `repo_root` are never modified.
4. **Cleanup safety rails:**
   - Wrapped in `try...finally` with temporary `SIGINT`/`SIGTERM` handlers (main-thread guarded) that invoke an idempotent cleanup helper and restore prior handlers in `finally`.
   - Removes every tracked worktree via `git worktree remove --force <wt_path>` (retrying once after `git worktree prune` if the first removal returns non-zero).
   - Runs `git worktree prune`.
   - Deletes any tracked temporary refs via `git update-ref -d <ref>`.
   - Removes `worktree_root` via non-recursive `rmdir()` only if created by the current run; cleans per-candidate temp files via `Path.unlink(missing_ok=True)` and `rmdir()`.
   - **NEVER uses `shutil.rmtree` or `rm -rf`.**
5. **Fail-closed leak verification:** After cleanup, inspects `git worktree list --porcelain` (matching the run token or tracked paths) and `git for-each-ref` (matching tracked ref names/prefix) and records `cleanup_verified` (boolean) and `cleanup_errors` (list of strings).
   - If `git worktree remove --force` fails on both attempts, it is recorded in `cleanup_errors`.
   - If `git worktree list --porcelain` or `git for-each-ref` returns non-zero, times out, or raises, the corresponding `leaked_worktrees` / `leaked_refs` field is set to `null` (never `0`) and the failure is recorded in `cleanup_errors`.
   - Any non-zero leak, `null` leak count, or `cleanup_verified == false` forces `verdict="error"`, `winner_id=null`, and exit code `1`.

## 3. Trust Boundary

The default challenger argv **always** resolves `<repo_root>/scripts/invoke_astra_portable.py` from the trusted `repo_root`—**never** from `wt_path`, even if a candidate worktree contains its own `scripts/invoke_astra_portable.py`.

Default argv shape:

```text
<repo_root>/scripts/invoke_astra_portable.py
  --mode challenger
  --effort xhigh
  --no-worktree
  --policy-root <resolved_repo_root>
  --cwd <wt_path>
  --meta-json <tmp_meta>
  -o <tmp_out>
  --timeout <inner_timeout>
  --prompt <prompt>
```

Nested timeout ownership sets `<inner_timeout>` to a strictly shorter integer than the outer `--timeout`: `max(1, int(timeout) - 5)` when `timeout > 10`, else `max(1, int(timeout) - 1)` when `int(timeout) > 1`, else `1`.

Model metadata resolves via `config_loader.resolve_model("peer_sniper", cwd=repo_root)` with fallback `"gpt-6.3-astra"`.

## 4. Fail-Closed Receipt Verification & Deterministic Tie-Break

Each candidate executes in its isolated worktree and is disqualified unless every verification gate passes:

| Condition | Result / Error |
| --- | --- |
| Process-group timeout | `challenger_exit = 124`, `error = "challenger_timeout"` |
| Missing/non-executable binary | `challenger_exit = 127`, `error = "missing_executable: ..."` |
| Non-zero challenger exit | `error = "challenger_exit_<code>"` |
| Empty/whitespace receipt output | `error = "empty_challenger_output"` |
| Malformed or non-dict JSON receipt | `error = "invalid_challenger_json"` |
| Empty JSON object `{}` | `error = "empty_challenger_receipt"` |
| Missing `exit_code` field in receipt | `error = "missing_receipt_exit_code"` |
| Explicit failure field (`status` in `{"error","fail","failed","timeout"}`, `verdict` in `{"fail","error"}`, `ok: false`, or truthy `error`) | Disqualified with a receipt failure error |
| Non-zero or non-int `exit_code` field in receipt | `error = "receipt_nonzero_exit"` |
| Invalid or mismatched `output_sha256` (when present and non-null) | Must be 64-char hex matching SHA-256 of `receipt["output_path"]` or UTF-8 bytes of `receipt["output"]`/`receipt["content"]`; else `error = "output_sha256_mismatch"` |
| Empty diff (`diff_lines <= 0`) | `error = "empty_diff"` (`diff_lines` counts `+`/`-` non-header lines from `git diff <base_sha>`—falling back to `HEAD` only if `base_sha` is empty/unset—plus line counts of non-binary untracked files from `git ls-files --others --exclude-standard`, so committed candidate changes inside the detached worktree are counted) |

The `--oracle-cmd` runs inside `wt_path` **only** when `error is None` (`oracle_exit = null` otherwise).

### Eligibility, Tie-Break & Winner Patch Recovery

- **Eligible:** `(error is None) and (challenger_exit == 0) and (oracle_exit == 0) and (diff_lines > 0)`.
- **Winner selection:** Eligible candidates are sorted deterministically by `(diff_lines, elapsed_s, id)` ascending (smallest diff, then shortest runtime, then lexicographic candidate ID).
- **Verdict rules:**
  - `winner`: at least one eligible candidate, with zero candidate infrastructure/receipt errors, `cleanup_verified == true`, `leaked_worktrees == 0`, and `leaked_refs == 0`.
  - `error`: if **any** candidate has an infrastructure/receipt/timeout/missing-executable/`output_sha256` error (anything other than `None` or `"empty_diff"`) or `oracle_exit in (124, 127)`, or if cleanup verification fails (`cleanup_verified == false` or any leaked/unverified worktree/ref), `verdict` is `"error"` and `winner_id` is `null` even if another candidate succeeded.
  - `no_winner`: no infrastructure or leak errors, and no candidate satisfied both challenger verification and the oracle.
- **Winner patch recovery:** For a verified winner (`verdict == "winner"` and `cleanup_verified == true`), the winning patch is captured before cleanup and persisted as `winner_patch`, `winner_patch_path` (in a dedicated temp directory outside `worktree_root` and `repo_root`), and `winner_patch_sha256`. All three fields are `null` when there is no winner.

## 5. Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Normal report mode (no tournament), or tournament completed with `verdict == "winner"`, `cleanup_verified == true`, `leaked_worktrees == 0`, and `leaked_refs == 0`. |
| `1` | Tournament finished with `verdict == "no_winner"`, `verdict == "error"`, `cleanup_verified == false`, or any leaked/unverified worktree/ref. |
| `2` | Invalid CLI input (e.g., `--astra-borax-hunt` or `--mode challenger` without `--oracle-cmd`, failing fast before creating any worktrees; `--challenger-k < 1`; or `--timeout <= 0`). |

## 6. `report["borax_tournament"]` JSON Schema

```json
{
  "enabled": true,
  "mode": "challenger",
  "model": "<resolved peer_sniper model>",
  "effort": "xhigh",
  "k": 2,
  "base_sha": "<sha>",
  "oracle_cmd": "<cmd>",
  "candidates": [
    {
      "id": "cand-1",
      "worktree": "<path>",
      "challenger_exit": 0,
      "oracle_exit": 0,
      "diff_lines": 12,
      "elapsed_s": 1.4,
      "eligible": true,
      "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
      "error": null
    }
  ],
  "winner_id": "cand-1",
  "winner_patch": "<unified diff>",
  "winner_patch_path": "<tmp_dir>/winner.patch",
  "winner_patch_sha256": "<64-char sha256>",
  "verdict": "winner|no_winner|error",
  "leaked_worktrees": 0,
  "leaked_refs": 0,
  "cleanup_verified": true,
  "cleanup_errors": []
}
```

## 7. Offline / CI Stubbing Recipe

Use `--challenger-cmd` and `--oracle-cmd` together to run deterministic, zero-network CI checks without invoking an external model runner. `rsi_propose.py` passes the following environment variables to each challenger invocation:

| Variable | Purpose |
| --- | --- |
| `RSI_CANDIDATE_ID` | Candidate identifier (e.g., `cand-1`, `cand-2`). |
| `RSI_WORKTREE` | Path to the candidate's detached `git worktree`. |
| `RSI_BASE_SHA` | Commit SHA pinned for the tournament run. |
| `RSI_META_JSON` | Path where the challenger should write its JSON receipt dictionary. |
| `RSI_OUTPUT_PATH` | Path where the challenger may write its output artifact for SHA-256 verification. |
| `RSI_PROMPT_FILE` | Temp file (outside `repo_root`) containing up to the top 5 findings from `report["findings"]`. |

Example invocation:

```bash
python scripts/rsi_propose.py \
  --ops-dir .ops \
  --mode challenger \
  --challenger-k 2 \
  --challenger-cmd "python tests/fixtures/stub_challenger.py" \
  --oracle-cmd "python tests/fixtures/stub_oracle.py" \
  --timeout 60 \
  --json
```

A minimal stub challenger reads `RSI_WORKTREE`, `RSI_OUTPUT_PATH`, and `RSI_META_JSON`, applies a targeted edit inside `RSI_WORKTREE`, writes the output artifact, computes its SHA-256 digest, and writes a JSON receipt:

```python
import hashlib
import json
import os
from pathlib import Path

wt = Path(os.environ["RSI_WORKTREE"])
out_path = Path(os.environ["RSI_OUTPUT_PATH"])
meta_path = Path(os.environ["RSI_META_JSON"])

(wt / "candidate_note.txt").write_text(
    f"patch from {os.environ['RSI_CANDIDATE_ID']}\n",
    encoding="utf-8",
)
payload = b"ok\n"
out_path.write_bytes(payload)
meta_path.write_text(
    json.dumps({
        "exit_code": 0,
        "output_path": str(out_path),
        "output_sha256": hashlib.sha256(payload).hexdigest(),
        "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
    }),
    encoding="utf-8",
)
```
