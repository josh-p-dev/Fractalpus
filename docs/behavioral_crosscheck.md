# Behavioral Cross-Check (`behavioral_crosscheck`)

## Purpose

`behavioral_crosscheck` detects behavioral interactions between two candidate branches (`A` and `B`) relative to a common `Base` commit before either branch is merged. Rather than relying solely on textual mergeability, it evaluates a 4-variant matrix:

- **`Base`**: The baseline commit (`base_sha`).
- **`Base+A`**: `Base` merged with candidate `A` (`a_sha`).
- **`Base+B`**: `Base` merged with candidate `B` (`b_sha`).
- **`Base+A+B`**: `Base` merged with both `A` and `B` in the specified `merge_order`.

Comparing probe outcomes across all four variants distinguishes pre-existing branch failures from emergent interactions that appear only when `A` and `B` are combined.

## Exact Verdict Enum

| Verdict | Classification Rule |
| --- | --- |
| `interaction_found` | At least one probe passes on `Base`, `Base+A`, and `Base+B`, but fails on `Base+A+B` (or exhibits a combined-only divergence witnessed by the probe). |
| `no_interaction_in_probes` | All required probes executed cleanly (`skipped == 0`) with no combined-only failure witnessed across the 4-variant matrix. |
| `inconclusive_merge_conflict` | Constructing `Base+A`, `Base+B`, or `Base+A+B` encounters a git merge conflict; probes cannot run on the conflicted tree. |
| `inconclusive_env_error` | Execution failed due to environment, tooling, timeout, or infrastructure errors rather than a clean probe outcome. |
| `branch_already_broken` | A probe fails on `Base`, `Base+A`, or `Base+B` individually before `A` and `B` are combined. |

## CLI Usage & Options

Run via the Fractalpus CLI or directly via the script:

```bash
fractalpus crosscheck --base <ref> --a <ref> --b <ref> [options]
python scripts/behavioral_crosscheck.py --base <ref> --a <ref> --b <ref> [options]
```

Common options:

- `--base <ref>`: Base revision (branch, tag, or SHA), resolved to an immutable commit SHA.
- `--a <ref>`: First candidate branch/revision.
- `--b <ref>`: Second candidate branch/revision.
- `--merge-order <order>`: Order to merge candidates for `Base+A+B` (e.g., `ab` or `ba`).
- `--probes <path>`: Path to probe suite definition.
- `--ranking-source <fixture|jev_live|jev_file>`: Source for optional probe ordering.
- `--advisory`: Report the full verdict JSON while forcing exit code `0`.
- `--json-out <path>`: Write the structured JSON verdict to disk.

### Exit Code Table

| Exit Code | Meaning |
| --- | --- |
| `0` | `no_interaction_in_probes`, or any verdict when `--advisory` is set. |
| `1` | `interaction_found` or `branch_already_broken`. |
| `2` | Invalid CLI arguments. |
| `3` | `inconclusive_merge_conflict` or `inconclusive_env_error`. |

## JSON Verdict Schema Summary

Every run emits a JSON verdict with `schema_version: "1.0"`:

| Field | Type | Description |
| --- | --- | --- |
| `schema_version` | string | Fixed value `"1.0"`. |
| `verdict` | string | One of the exact Verdict Enum values above. |
| `revisions` | object | `{ "base_sha", "a_sha", "b_sha" }` resolved immutable commit SHAs. |
| `merge_order` | string | Order used when constructing the combined variant tree. |
| `variant_trees` | object | `{ "base", "a", "b", "ab" }` identifiers/paths for each evaluated variant tree. |
| `ranking_source` | string | `fixture`, `jev_live`, or `jev_file`. |
| `probes_coverage` | object | `{ "total", "executed", "skipped" }` probe execution counts. |
| `witnesses` | array | Minimal witness records for detected interactions or broken-branch failures. |
| `probes` | array | Per-probe execution records and outcomes across variants. |
| `inconclusive_reason` | string \| null | Reason string when verdict is `inconclusive_merge_conflict` or `inconclusive_env_error`. |
| `env_errors` | array | Captured environment/infrastructure error details. |
| `leaked_worktrees` | array | Any temporary worktrees not removed during cleanup (expected empty). |
| `leaked_refs` | array | Any temporary git refs not deleted during cleanup (expected empty). |
| `timestamp_utc` | string | ISO-8601 UTC timestamp of the verdict. |

## Isolation & Security Guarantees

- **Immutable SHA resolution:** `--base`, `--a`, and `--b` are resolved to full commit SHAs before creating any worktree so moving refs cannot skew variants mid-run.
- **Detached temp worktrees:** All four variants are materialized in detached temporary worktrees outside the protected checkout.
- **Credential env scrubbing:** Probe subprocess environments strip sensitive credentials (including `JEV_API_KEY`, `GITHUB_TOKEN`, `GH_TOKEN`, `OPENAI_API_KEY`, and similar token/key variables).
- **Git author identity injection:** Merge operations inject deterministic git author/committer identity environment variables so runs do not depend on host global git config.
- **PID-tree timeout termination:** Timed-out probes terminate the full subprocess PID tree to prevent orphaned child processes.
- **Guaranteed `finally:` cleanup:** On both success and error paths, cleanup runs `git worktree remove` and `git update-ref -d` for temporary refs, recording any leftovers in `leaked_worktrees` and `leaked_refs`.

## Jev Ranking Contract

Optional Jev ranking (`fixture`, `jev_live`, or `jev_file`) **only reorders** probe execution priority to surface likely witnesses earlier. It never drops or filters required probes: every required probe always executes (`probes_coverage.skipped == 0` for any conclusive run).

## Scope Caveat

A verdict of `no_interaction_in_probes` guarantees only that **none of the executed probes** witnessed an interaction between `A` and `B`. It is **not** a global proof that zero behavioral interactions exist outside the probe suite.
