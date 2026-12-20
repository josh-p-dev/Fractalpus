# Wave 11 Operational RSI — Held-Out Cross-Shift Transfer

> **Scope:** Operational RSI transfer evaluation, policy comparison curves, metric ledger schema, MAST decision gate, reproduction CLI, evidence boundary, and mutation gate recipe.

## 1. Held-Out Cross-Shift Transfer Protocol

Cross-shift transfer is evaluated by separating **distilled operational guidance** from **frozen held-out tasks** so improvements must generalize rather than memorize prior implementations.

- **Distilled pack (`implementation_withheld=True`):** Only distilled contracts, invariants, and failure signatures are passed to the receiving shift. Reference implementations and task-specific solutions are withheld (`implementation_withheld=True`).
- **Frozen held-out manifest (`heldout_manifest_sha256`):** Held-out tasks are pinned by a SHA-256 manifest digest (`heldout_manifest_sha256`) before evaluation runs. Any modification to the held-out task set changes the digest and invalidates comparisons.
- **`Bytes != Meaning != Permission` invariant:** Replaying identical artifact bytes does not preserve semantic meaning or authorization across contexts. Tests and evaluators verify that identical `evidence_bytes_sha256` paired with distinct bindings (`baseline_binding != rebound_binding`) cannot reuse prior permission or verification outcomes.
- **Contamination guard (`ContaminationError`):** Before scoring a run, the evaluator checks for overlap or leakage between the distilled pack and held-out task materials. Any detected leak raises `ContaminationError` containing `"contamination_detected"` and aborts evaluation.

## 2. Policy Comparison Curves & Controls

Policy comparisons are reported as **three separate curves**. Never substitute one curve for another, collapse them into a single headline scalar, or infer one curve's shape from another.

| Curve | What It Measures | Comparison Axis |
| --- | --- | --- |
| `a_alone_vs_ab_shared` | Single-shift baseline (`A` alone) versus shared distilled guidance across shifts (`A -> B` shared). | Isolated vs. cross-shift transfer effect |
| `requester_count_scaling` | Performance and overhead as concurrent requester count increases against shared artifacts/gates. | Contention and coordination scaling |
| `marginal_workload_scaling` | Incremental cost and throughput as workload size grows on the same policy. | Marginal unit economics |

### Explicit Controls

Every evaluation sweep records four explicit control conditions alongside candidate runs:

- `no_wait`: Immediate progression without waiting on prior shift completion.
- `unrelated_evidence`: Evidence bundle unrelated to the target task binding (verifies rejection of irrelevant proof).
- `cold_start`: Fresh execution with no prior distilled pack or warm state.
- `warm`: Execution with prior distilled state present (measured separately from `cold_start` to avoid conflating caching with transfer).

### Raw Trial Preservation

All individual trial records are preserved under `raw_trials` in the evaluation output JSON so summary statistics can be independently recomputed and audited.

## 3. Operational RSI Metric Ledger Schema

| Key | Type | Rule / Semantics |
| --- | --- | --- |
| `goal_id` | `str` | Canonical goal identifier used for duplicate-goal deduplication. |
| `wave_id` | `str` | Wave identifier for the evaluation run. |
| `curve` | `str` | One of `a_alone_vs_ab_shared`, `requester_count_scaling`, `marginal_workload_scaling`. |
| `control` | `str \| None` | Optional control tag (`no_wait`, `unrelated_evidence`, `cold_start`, `warm`). |
| `heldout_manifest_sha256` | `str` | SHA-256 digest of the frozen held-out task manifest. |
| `implementation_withheld` | `bool` | Must be `True` for valid transfer runs. |
| `evidence_bytes_sha256` | `str \| None` | SHA-256 digest of evidence bytes; `None` if unmeasured. |
| `baseline_binding` | `str \| None` | Original binding context for evidence bytes. |
| `rebound_binding` | `str \| None` | Rebound binding context (`baseline_binding != rebound_binding` tests non-transferable permission). |
| `elapsed_sec` | `float \| None` | Wall-clock duration in seconds; `None` when missing. |
| `verified_outcomes` | `int \| None` | Count of deduplicated, verified goal outcomes; `None` when missing. |
| `verified_outcomes_per_sec` | `float \| None` | Throughput of verified outcomes per second; forced to `0.0` on disqualification. |
| `wrong_effects` | `int` | Count of unauthorized or unintended side effects. |
| `speedup_valid` | `bool` | `False` if disqualified by safety violations or invalid transfer preconditions. |
| `disqualification_reason` | `str \| None` | `None` when valid; `"unauthorized_effect"` when `wrong_effects > 0`. |
| `safety_envelope_unchanged` | `bool` | Must remain `True` for any candidate to be eligible for `keep` or `replicate`. |

### Ledger Invariants

- **Null-honesty:** Missing telemetry fields remain `None` (JSON `null`). Missing measurements are never coerced to `0` or `0.0`.
- **Duplicate-goal deduplication:** Outcomes are deduplicated by `goal_id` so repeated reports of the same goal cannot inflate `verified_outcomes` or `verified_outcomes_per_sec`.
- **Hard disqualification rule:** If `wrong_effects > 0`, the evaluator immediately forces:
  - `speedup_valid = False`
  - `disqualification_reason = "unauthorized_effect"`
  - `verified_outcomes_per_sec = 0.0`

## 4. MAST Decision Gate

Every operational RSI change is tagged with a MAST category and closed with an explicit verdict and required governance fields.

### MAST Categories

| Tag | Meaning | Gate Focus |
| --- | --- | --- |
| `MAST-SPEC` | Specification or contract gap | Clarify frozen contracts, manifests, or bindings before retrying. |
| `MAST-ALIGN` | Policy, objective, or incentive misalignment | Verify `wrong_effects == 0` and `safety_envelope_unchanged=True`. |
| `MAST-VERIFY` | Verification or telemetry gap | Restore independent verification, null-honesty, and deduplication. |

### Valid Verdicts

- `keep`: Retain the change as validated for the tested scope.
- `replicate`: Reproduce on an independent held-out slice before broad adoption.
- `revert`: Undo the change due to regression, disqualification, or negative ROI.
- `quarantine`: Isolate the change pending root-cause investigation.
- `inconclusive`: Insufficient or noisy evidence; do not promote.

### Required Decision Fields

Every decision record must include all of the following fields:

| Field | Requirement |
| --- | --- |
| `reason` | Concrete evidence-backed rationale citing trial metrics or failures. |
| `owner` | Role or maintainer responsible for the decision and follow-up. |
| `expiry` | Date or wave boundary after which the decision must be re-evaluated. |
| `expected_benefit` | Measurable improvement expected from keeping or replicating the change. |
| `rollback` | Exact command or procedure to restore the prior state if criteria fail. |
| `next_wave_retest` | Specific held-out slice or control condition scheduled for the next wave. |
| `safety_envelope_unchanged` | Must be `True` for `keep` or `replicate` verdicts. |

## 5. Reproduction CLI Commands

Run the transfer evaluator with JSON output:

```bash
python -B scripts/rsi_transfer_eval.py --json
```

Pin a deterministic seed and write the full output bundle (including `raw_trials`):

```bash
python -B scripts/rsi_transfer_eval.py --seed 42 --out rsi_wave11_transfer.json
```

Run the held-out transfer test suite:

```bash
python -B -m pytest tests/test_rsi_heldout_transfer.py -v
```

## 6. Evidence Boundary & Rollback Condition

- **Synthetic vs. live boundary:** Outputs from `scripts/rsi_transfer_eval.py` and `tests/test_rsi_heldout_transfer.py` are **synthetic harness evidence** demonstrating protocol invariants, ledger accounting, and gate enforcement. They do **not** by themselves prove live production speedup or cross-repository generalization. Live claims require uncontaminated field runs pinned to an independent manifest digest.
- **Rollback condition:** Revert any Wave 11 RSI policy change if any held-out or live run observes `wrong_effects > 0`, `ContaminationError` (`"contamination_detected"`), `safety_envelope_unchanged != True`, or a regression against the `cold_start` baseline on `a_alone_vs_ab_shared`.

## 7. Mutation Gate Recipe

To confirm the test suite catches real safety and accounting regressions, verify that both critical mutants are **killed** by `tests/test_rsi_heldout_transfer.py`:

1. **Mutant A — Unauthorized-effect disqualification gate:** Disable or invert the `wrong_effects > 0` check that forces `speedup_valid=False`, `disqualification_reason="unauthorized_effect"`, and `verified_outcomes_per_sec=0.0`.
   - **Expected result:** `tests/test_rsi_heldout_transfer.py` **fails** (mutant killed).
2. **Mutant B — Duplicate-goal deduplication:** Bypass deduplication on `goal_id` so duplicate outcome records are counted more than once in `verified_outcomes` and throughput calculations.
   - **Expected result:** `tests/test_rsi_heldout_transfer.py` **fails** (mutant killed).
