# Frontier Holdout Evaluation (`benchmarks/frontier_holdout_pack.json`)

## 1. Purpose and Overview

`benchmarks/frontier_holdout_pack.json` defines **10 unseen holdout tasks** spanning **6 categories** designed to measure out-of-sample generalization across core reliability, portability, and safety invariants:

- `cli_safety_flags` — Safe CLI flag handling, confirmation guards, and dry-run/destructive protections.
- `schema_fail_closed` — Strict validation that rejects malformed, missing, or unknown fields rather than silently defaulting.
- `stdlib_portability` — Cross-platform, standard-library-first behavior without fragile platform-specific assumptions.
- `worktree_process_cleanup` — Clean teardown of temporary git worktrees, background processes, and transient artifacts.
- `doc_code_parity` — Exact alignment between documented contracts, flags, and actual runtime behavior.
- `error_surface_honesty` — Clear, non-fabricated error reporting with accurate exit codes and root-cause visibility.

Unlike regression packs derived from previously observed failures, this holdout pack stays frozen during iteration so improvements are tested against unseen cases rather than memorized symptoms.

## 2. Schema Reference

Every task entry in `benchmarks/frontier_holdout_pack.json` must include all **9 required fields**:

| Field | Description |
| :--- | :--- |
| `id` | Unique task identifier (must not overlap with scar-derived packs). |
| `title` | Concise summary of the holdout task (must not overlap with scar-derived packs). |
| `category` | One of the 6 categories: `cli_safety_flags`, `schema_fail_closed`, `stdlib_portability`, `worktree_process_cleanup`, `doc_code_parity`, or `error_surface_honesty`. |
| `severity` | Impact level of a failure on this invariant. |
| `expected_behavior` | Observable behavior required to pass the task. |
| `counterexample` | Concrete failure mode or anti-pattern the task guards against. |
| `scoring_criteria` | Objective pass/fail conditions used to grade evaluation output. |
| `affected_paths` | Repository paths relevant to the task's contract or verification. |
| `status` | Lifecycle status; must be `"holdout"`. |

## 3. Validation Usage

Run the schema and portability test suite to verify the holdout pack:

```bash
python -m pytest tests/test_frontier_holdout_pack.py tests/test_no_sys_path_mutations.py -q
```

## 4. Anti-Overfitting Rules

- **Never patch or weaken the holdout pack to chase a score.** Fix underlying code, contracts, or docs instead of editing task expectations.
- **Maintain zero overlap with `benchmarks/astra_scar_eval_pack.json` IDs and titles.** Holdout tasks must remain distinct from known scar-derived regression entries.
- **Keep zero PII, secrets, or machine-local paths.** All task definitions and fixtures must remain sanitized and portable.

## 5. Pairing with `closed_loop_org_benchmark.py`

In closed-loop evaluation runs driven by `closed_loop_org_benchmark.py`, the holdout pack acts as an **unseen generalization gate** alongside scar-derived regression packs (such as `benchmarks/astra_scar_eval_pack.json`):

1. **Scar-derived regression packs** verify that previously observed failures stay fixed.
2. **`benchmarks/frontier_holdout_pack.json`** checks whether those same fixes generalize to unseen tasks without introducing regressions or overfitting to known prompts.
3. A candidate change should only be treated as broadly validated when it passes both the regression suite and the holdout gate.

## 6. Hard Auto-Revert Promotion Gate

`fractalpus/holdout_gate.py` enforces a read-only, fail-closed promotion gate before winning proposals are promoted:

- **`evaluate_holdout_gate(...)`** compares `candidate_score` against `baseline_score` against the frozen holdout pack, checks Pass-1 Astra (`astra_passed`), verifies `expected_holdout_sha256` when supplied, and emits a `HoldoutGateReceipt` (`action="allow"` or `"auto_revert"`/`"blocked"`).
- **Receipt binding & integrity (`HoldoutGateReceipt`):** binds each receipt to `proposal_id`, `proposal_digest`, and `trial_digest`, plus integrity hash `receipt_sha256` (with `from_dict()` and `compute_receipt_sha256()`).
- **`verify_holdout_receipt(...)` fails closed** on missing, disallowed, tampered (`holdout_receipt_tampered`), mismatched (`holdout_receipt_proposal_id_mismatch`, `holdout_receipt_proposal_digest_mismatch`, `holdout_receipt_trial_digest_mismatch`), or stale (`holdout_receipt_stale_pack_sha256`) receipts.
- **Live promotion enforcement:** `evolve_engine.promote_winner(..., holdout_receipt=..., holdout_pack_path=...)`, `ExperimentScientist.promote_winner(...)`, `AnytimeScientist.evaluate_stream(...)`, and CLI `evolve shadow-run --holdout-receipt <path>` enforce receipt binding fail-closed, raising `ValueError` on verification failure and writing the JSON receipt when `holdout_receipt_path` is provided.
- **JSON receipt fields (`HoldoutGateReceipt.to_dict()`):** `schema_version`, `action`, `allowed`, `baseline_score`, `candidate_score`, `regression_delta`, `holdout_regressed`, `astra_status`, `holdout_sha256`, `holdout_pack_path`, `proposal_id`, `proposal_digest`, `trial_digest`, `receipt_sha256`, `reasons`, and `evaluated_utc`.
- **Read-only & anti-leak guarantees:** `load_holdout_pack_readonly()` and `compute_holdout_sha256()` never mutate the holdout pack, any `expected_holdout_sha256` mismatch fails closed with `"holdout_sha256_mismatch"`, and `sanitize_tasks_for_candidate()` strips `expected_behavior`, `counterexample`, and `scoring_criteria` before candidate generation.
