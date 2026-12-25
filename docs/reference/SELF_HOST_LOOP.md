# Self-Host Live Activation Loop

This operational guide documents the cryptographic 3-way live self-host activation verifier implemented in `scripts/live_activation_verify.py` (Issue #257 / Epic #254).

## 1. Why the Cryptographic 3-Way Verifier Exists

Merging a PR to `origin/main` does not prove that the live imported `fractalpus` runtime or the installed Antigravity plugin actually runs those bytes. Without byte-level verification across every live surface, self-host changes remain stuck in the `activated_live: false` dotted-loop gap: code is merged on disk or in git, while stale wheels, broken namespace packages, or un-synced plugin copies continue executing.

`scripts/live_activation_verify.py` closes this gap by hashing the exact raw bytes of every changed (or explicitly requested) file across the target git commit, the live runtime, and the live plugin directory, validating the active user configuration with strict secret redaction, and optionally running a canary command. It fails closed (`activated_live: false`, exit code `1`) on any mismatch, missing surface, invalid config, or unimportable runtime.

## 2. Four-Surface Path Mapping

The verifier compares and validates four surfaces:

| Surface | Source / Resolution | Notes |
| --- | --- | --- |
| **(A) Target git commit/ref** | `git show <commit_sha>:<rel_posix_path>` | Canonical reference bytes from the target ref (e.g., `HEAD` or `origin/main`). |
| **(B) Live imported `fractalpus` runtime** | `--runtime-root` or auto-detected via `import fractalpus; Path(fractalpus.__file__).resolve().parent.parent` | Works cleanly for editable installs. Wheel or non-existent runtime files ALWAYS fail closed as `missing_runtime` (there is no `not_applicable` waiver). |
| **(C) Live Antigravity plugin dir** | `--plugin-dir` (default `~/.gemini/config/plugins/fractalpus`) | Installed plugin copy loaded by Antigravity. |
| **(D) Active user config** | `--user-config` (default auto-probes `~/.config/fractalpus/config.json` and `~/.fractalpus/config.json`) | Validated for JSON syntax and schema without exposing secret values. Records `all_existing_paths` alongside `paths_probed`. |

### User Config Redaction & Fail-Closed Guarantee

Only the following metadata fields are ever recorded in the receipt for surface (D):

- `paths_probed`
- `all_existing_paths`
- `active_path`
- `exists`
- `sha256` (exact raw-byte SHA-256)
- `json_valid`
- `schema_status`
- `non_secret_top_level_keys` (filtered list of key names only)

Raw config contents and secret values (such as `JEV_API_KEY`, tokens, or passwords) are **never** written to the receipt. The verifier fails closed if an explicit `--user-config` path is missing, contains invalid JSON, or fails schema validation, or if an auto-probed config that exists on disk is invalid or fails schema validation.

## 3. Exact-Byte Hashing & Deletion Discovery

By default, every file comparison uses strict raw-byte SHA-256. Line-ending differences (such as CRLF vs LF, even a 1-byte difference) are **not** normalized or masked and will fail closed as `stale_runtime` or `stale_plugin`. This ensures the receipt reflects the true bytes on disk rather than a lossy text comparison.

Change discovery runs git diff with `--no-renames` so deletions (`D`) are never masked as renames:
- Deleted files (`D`) are checked against **both** `runtime_root` and `plugin_dir`.
- Leftover files still present on either surface fail closed as `stale_deleted_file`.
- Confirmed-absent files pass as `deleted_absent`.

Wheel or non-existent runtime files ALWAYS fail closed as `missing_runtime`.

## 4. CLI Usage Examples

Basic verification against `origin/main` using auto-detected runtime and plugin paths:

```bash
python scripts/live_activation_verify.py \
  --ref origin/main \
  --base-ref origin/main~1 \
  --json
```

`--out` defaults to `None`:
- `--json` without `--out` emits JSON to stdout only (no stray `ACTIVATION_RECEIPT.json` written to CWD).
- When `--out` is passed, the receipt is written atomically to `--out`.
- When neither `--json` nor `--out` is passed, output defaults to `ACTIVATION_RECEIPT.json`.

Explicit file list, runtime root, plugin directory, user config, binding metadata, and canary command:

```bash
python scripts/live_activation_verify.py \
  --ref origin/main \
  --repo-root D:\Fractalpus \
  --files scripts/jev_adapter.py \
  --runtime-root D:\Fractalpus-ops\worktrees\release-v153 \
  --plugin-dir C:\Users\<user>\.gemini\config\plugins\fractalpus \
  --user-config C:\Users\<user>\.fractalpus\config.json \
  --site-packages C:\Users\<user>\miniconda3\Lib\site-packages \
  --worker-generation l2_w11_rsi_v2_3_w2 \
  --canary-token <token> \
  --canary-cmd "python -c \"import fractalpus\"" \
  --timeout 30 \
  --out LIVE_ACTIVATION_RECEIPT.json \
  --json
```

Supported flags: `--ref`, `--base-ref`, `--repo-root`, `--files`, `--runtime-root`, `--plugin-dir`, `--user-config`, `--site-packages`, `--worker-generation`, `--canary-token`, `--canary-cmd`, `--out`, `--json`, `--timeout`.

## 5. `ACTIVATION_RECEIPT.json` Schema & Exit Codes

The verifier emits a JSON receipt with `schema_version: "1.0"`:

- `schema_version`: `"1.0"`
- `commit_sha`: resolved target git commit SHA
- `runtime_root`: resolved runtime root path, or `null` if unimportable
- `plugin_dir`: live plugin directory path
- `checked_files` / `matched_files`: integer counts
- `files`: list of per-file verification entries containing `repo_sha256`, `runtime_sha256`, `plugin_sha256`, and `status`
  - `status` enum: `matched | stale_runtime | stale_plugin | missing_runtime | missing_plugin | stale_deleted_file | deleted_absent`
- `user_config`: redacted metadata object (`paths_probed`, `all_existing_paths`, `active_path`, `exists`, `sha256`, `json_valid`, `schema_status`, `non_secret_top_level_keys`)
- `runtime_trace`: read-only probe capturing adapter/CLI isolated import resolution, editable finders, orphan PEP 420 namespace directories (e.g., `orphan_namespace_dirs`), and hook surface inspection
- `binding`: 5-point binding dictionary containing `commit_sha`, `loaded_module_sha256`, `user_config_sha256`, `worker_generation`, and `canary_token`
- `canary`: canary execution summary (`passed`, `exit_code`, `duration_ms`) plus echo & runtime path binding fields (`binding_verified`, `observed_token`, `observed_fractalpus_file`, `observed_fractalpus_cli_file`) when `--canary-cmd` is provided
- `failure_categories`: structured taxonomy classifying failures (`namespace_shadow_detected`, `wrong_verifier_root`, `stale_editable_runtime`, `stale_plugin_hooks`)
- `activated_live`: boolean (`true` only when all checks pass)
- `failure_reasons`: list of concrete failure strings

**Exit codes:**
- `0` if and only if `activated_live` is `true`
- `1` otherwise

## 6. Wave-2 Command Receipts (Read-Only Live Re-Run)

### Isolated Test Suite

- Wave-2 isolated pytest suite: `24` collected cases covering all P0/P1/P0-2 regressions (`python -m pytest tests/test_live_activation_verify.py -v`). Exact run confirmation is recorded at closeout.

### `LIVE_ACTIVATION_RECEIPT_W2_DEFAULT.json`

- `commit_sha`: `1c63880485d7d116a136de220d33cf171be7c20f`
- `runtime_root`: `null`
- `imported_runtime_root`: `D:\Fractalpus-ops\worktrees\release-v153`
- `fractalpus_file`: `null`
- `fractalpus_cli_file`: `D:\Fractalpus-ops\worktrees\release-v153\fractalpus\cli.py`
- `orphan_namespace_dirs`: `["<USER_HOME>\\miniconda3\\Lib\\site-packages\\fractalpus"]`
- `namespace_shadow_detected`: `true`
- `import_error`: `null`
- `activated_live`: `false`
- `exit_code`: `1`
- `failure_categories`: `["namespace_shadow_detected"]`
- `failure_reasons`: `["runtime_unimportable:fractalpus:__file__ is None", "namespace_shadow_detected"]`

### `LIVE_ACTIVATION_RECEIPT_W2_RELEASE.json`

- `commit_sha`: `1c63880485d7d116a136de220d33cf171be7c20f`
- `runtime_root`: `D:\Fractalpus-ops\worktrees\release-v153`
- `worker_generation`: `l2_w11_rsi_v2_3_w2`
- `root_matches_expected`: `true`
- `checked_files`: `2`, `matched_files`: `2` (`hooks.json`, `hooks/tool_output_spooled_filter.py`)
- `canary.passed`: `true`
- `canary.binding_verified`: `true`
- `canary.observed_fractalpus_file`: `null`
- `canary.observed_fractalpus_cli_file`: `D:\Fractalpus-ops\worktrees\release-v153\fractalpus\cli.py`
- `namespace_shadow_detected`: `true`
- `activated_live`: `false`
- `exit_code`: `1`
- `failure_categories`: `["namespace_shadow_detected"]`

## 7. Phase 1 Historical Receipts

### Isolated Unit Tests (`pytest`)

- **Command:** `python -m pytest tests/test_live_activation_verify.py -v`
- **Coverage:** isolated `tmp_path` fixtures including mutation gate, CRLF/LF exact-byte sensitivity, and user-config secret redaction
- **Result:** `14 passed in 14.43s` (`PYTEST_EXIT_CODE=0`)

### Live Read-Only Receipt #1 (Default Auto-Detected Runtime)

Saved to `D:\Fractalpus-ops\runs\20261220T024846Z_l0_shift9_acd9ceb8\lanes\l1_w11_rsi_v2\l2_w11_rsi_v2_3\LIVE_ACTIVATION_RECEIPT.json`:

- `commit_sha`: `3488758696d5a22baa5056282eb77f71073b6f63` (`origin/main`)
- `runtime_root`: `null`
- `plugin_dir`: `<USER_HOME>\.gemini\config\plugins\fractalpus`
- `user_config`:
  - `active_path`: `<USER_HOME>\.fractalpus\config.json`
  - `exists`: `true`
  - `sha256`: `603e949c375957b62d650fe71aad741023a06a8271050621241fd0fb396a6db1`
  - `json_valid`: `true`
  - `schema_status`: `"valid"`
  - `non_secret_top_level_keys`: `["banned_models", "gear_state", "gears"]`
- `activated_live`: `false`
- `exit_code`: `1`
- `failure_reasons`: `["runtime_unimportable:fractalpus:__file__ is None"]`
- **Diagnosis:** Outside `D:\Fractalpus`, `<USER_HOME>\miniconda3\Lib\site-packages\fractalpus` is a broken namespace package with no `__init__.py` (it contains only `_plugin_root` and tilde-prefixed directories such as `~-oks` and `~-pycache__`).

### Live Read-Only Receipt #2 (Explicit `--runtime-root D:\Fractalpus`)

Saved to `D:\Fractalpus-ops\runs\20261220T024846Z_l0_shift9_acd9ceb8\lanes\l1_w11_rsi_v2\l2_w11_rsi_v2_3\LIVE_ACTIVATION_RECEIPT_EXPLICIT_RUNTIME.json`:

- `commit_sha`: `3488758696d5a22baa5056282eb77f71073b6f63` (`origin/main`)
- `checked_files`: `1`, `matched_files`: `0`
- `files[0]`: `scripts/jev_adapter.py`
  - `repo_sha256`: `604b5046d6b8e1a907e662d5be734fbdd3a7a6dbf36497de09cec8b282a1293e`
  - `plugin_sha256`: `604b5046d6b8e1a907e662d5be734fbdd3a7a6dbf36497de09cec8b282a1293e`
  - `runtime_sha256`: `null`
  - `status`: `"missing_runtime"`
- `canary`: `passed: true`, `exit_code: 0`, `duration_ms: 174` (succeeded because command `cwd` was `D:\Fractalpus`, importing `D:\Fractalpus\fractalpus\__init__.py`)
- `activated_live`: `false`
- `exit_code`: `1`
- `failure_reasons`: `["missing_runtime:scripts/jev_adapter.py"]`
