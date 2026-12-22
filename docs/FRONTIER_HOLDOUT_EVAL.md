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
