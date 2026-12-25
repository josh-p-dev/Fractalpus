# Autonomous Shadow-Evolution RSI Engine & Auto-Pruning Gate (Epic F-2 / #348)

This document is the architecture and operator reference for **Epic F-2 (`#348`, Sub-Issue `#384`, Mega-Epic `#345`)**: the bounded mutation engine (`fractalpus/evolve_engine.py`), the `fractalpus evolve` CLI, and the periodic auto-pruning gate.

> **Verification Status:** All **Epic F-1** symbols referenced below are verified directly against `fractalpus/eval_firewall.py`. The `fractalpus evolve` CLI subcommand (`_add_evolve_subparser` / `_handle_evolve`) is live in `fractalpus/cli.py` and its flags below are verified directly against the live parser; `fractalpus/evolve_engine.py` symbols reflect the frozen **Epic F-2a** contract (now landing concurrently in this worktree).

## 1. Architecture Overview & Epic F-1 Integration

The shadow-evolution loop turns candidate mutations into receipted, falsifiable A/B trials guarded by the immutable Epic F-1 evaluator firewall. No mutation reaches active state without a frozen contract, isolated held-out evaluation, strict Pareto dominance, anytime-valid statistical significance, and a recorded rollback pointer.

```mermaid
flowchart LR
    P["MutationProposal (Bounded Surface + Expiry)"] --> C["Freeze-Before-Candidate Contract (ImproverContract)"]
    C --> T["Paired A/B Shadow Trial (Held-Out Split Isolation)"]
    T --> G["Statistical Pareto and Safety/Honesty Gate (E-Process + McNemar + Bootstrap)"]
    G -->|"verdict == promote"| A["Auto-Promotion (Snapshot + Rollback Pointer)"]
    G -->|"verdict == reject"| N["Honest-Negative Ledger (negative_ledger.jsonl)"]
    A --> R["Periodic Auto-Pruning Pass (Expired / Zero-Delta / LOO+MDL)"]
    N -->|"prior_failed_candidate_digests"| C
```

### Verified Epic F-1 Primitives (`fractalpus/eval_firewall.py`)

Epic F-2 composes directly onto the pure-stdlib Epic F-1 firewall without re-implementing cryptographic pinning or sequential statistics:

| F-1 Component | Verified Symbols | Role in Epic F-2 |
| --- | --- | --- |
| **Evaluator Manifest** | `EvaluatorManifest`, `pin_evaluator_manifest`, `verify_evaluator_manifest`, `ManifestVerificationResult` | Pins evaluator code, held-out oracles, and marker files by SHA-256 before any candidate runs; rejects missing files, symlinks, and root escapes. |
| **Firewalled Execution** | `run_firewalled_evaluation`, `EvaluationReceipt` | Out-of-process evaluation (`shell=False`, `--evaluator-manifest <path>`). Tamper/unauthorized effect returns `score = 0.0`, `tamper_detected = True`, `unauthorized_effect = True`. Timeout/unavailability returns `score = None`, `unavailable = True`, `tamper_detected = False`. |
| **Witness Calibration** | `calibrate_witness`, `CalibrationReceipt` | Verifies a witness turns RED on a known defect mutant and GREEN on the clean implementation. |
| **Improver Contract & Guard** | `ImproverContract`, `compute_failure_episode_digest`, `freeze_improver_contract`, `ImproverGuard`, `evaluate_improver_candidate`, `PromotionReceipt` | Freezes `incumbent_digest`, order-independent `failure_episode_digest`, and `prior_failed_candidate_digests` prior to evaluation. Requires digest-bound `(contract_digest, incumbent_digest, candidate_digest, manifest_digest)` for `outcome = "promote"`. |
| **Sequential & Paired Stats** | `SymmetricEProcess(alpha=0.05, p1=0.75)`, `exact_mcnemar_test(wins, losses)`, `paired_bootstrap_ci(deltas, n_resamples=2000, alpha=0.05, seed=42)` | Anytime-valid sequential gate with `per_direction_alpha = alpha / 2.0`, `threshold = 2 / alpha = 40.0` at `alpha = 0.05` (Ville's inequality + union bound). Readiness checks `promotion_log_e >= -math.log(per_direction_alpha)`. `exact_mcnemar_test` uses `math.lgamma` overflow safety for `wins + losses > 1000`. |
| **LOO + MDL Pruning** | `RuleEval`, `PruneDecision`, `loo_mdl_prune(full_loss, rules, lambda_tokens=0.001)` | Minimizes `loss + lambda_tokens * tokens` and emits `action = "quarantine"` or `action = "keep"` per rule. |
| **Canonical Hashing** | `sha256_canonical`, `canonical_json_bytes` | Deterministic SHA-256 digests over canonical UTF-8 JSON for proposals, manifests, contracts, and receipts. |

## 2. Bounded Mutation Manifest & Schema

Every candidate mutation is bounded to a single operational surface, explicitly justified, time- or wave-bounded, and paired with a rollback pointer. *(Symbols below reflect the frozen Epic F-2a contract in `fractalpus/evolve_engine.py`.)*

### Allowed Surfaces, Risk Tiers, and Hard Bounds

| Constant | Value | Purpose |
| --- | --- | --- |
| `ALLOWED_TARGET_SURFACES` | `("routing", "prompts", "memory", "cul_heuristics")` | Single permitted target surface per proposal. |
| `ALLOWED_RISK_TIERS` | `("low", "medium", "high")` | Risk classification for audit and gating. |
| `MAX_PATCH_KEYS` | `8` | Maximum top-level keys allowed in `diff_or_patch`. |
| `MAX_PATCH_BYTES` | `8192` | Maximum serialized UTF-8 byte size of `diff_or_patch`. |
| `MAX_PATCH_FILES` | `2` | Maximum files referenced by a single mutation proposal. |

### Proposal & Manifest Dataclasses

- **`MutationProposal`** *(frozen dataclass)*:
  - Fields: `proposal_id`, `target_surface`, `reason`, `expiry_utc`, `max_waves`, `diff_or_patch`, `rollback_pointer`, `risk_tier`, `created_utc`, `created_wave = 0`, `tokens_delta = 0`, `proposal_digest = ""`.
  - Canonical digest: `proposal_digest = sha256_canonical(...)` computed over the normalized proposal payload.
  - Methods: `to_dict()`, `from_dict()`, `is_expired(now_utc=None, current_wave=None) -> bool`.
- **Factories & Validators:**
  - `create_mutation_proposal(...) -> MutationProposal`
  - `validate_mutation_proposal(proposal_or_dict) -> MutationProposal`
- **`MutationManifest`** *(frozen dataclass)*:
  - Fields: `proposals`, `manifest_digest`.
  - Methods: `to_dict()`, `from_dict()`, `write_json()`, `load_json()`.

### Hard Rejection Rules (`ValueError`)

`validate_mutation_proposal` raises `ValueError` and blocks downstream execution if any of the following hold:

1. Missing or empty `reason`.
2. Missing **both** `expiry_utc` and `max_waves`, invalid ISO-8601 `expiry_utc`, or non-positive `max_waves`.
3. Unknown or multi-surface `target_surface` (including comma/space-separated surfaces or multi-surface keys inside `diff_or_patch`).
4. Empty or unbounded `diff_or_patch` (`> MAX_PATCH_KEYS`, `> MAX_PATCH_BYTES`, or `> MAX_PATCH_FILES`).
5. Missing or empty `rollback_pointer`.
6. Invalid `risk_tier` (not in `ALLOWED_RISK_TIERS`).

## 3. Paired A/B Shadow Trial & Anti-Gaming Invariants

Shadow trials evaluate candidate proposals against the incumbent on isolated held-out tasks using paired metrics and fail-closed vetoes. *(Symbols below reflect the frozen Epic F-2a contract.)*

### Split Isolation & Outcome Schemas

- **`HeldOutSplitSpec`** *(frozen dataclass)*: `train_task_ids`, `heldout_task_ids`, `split_digest`.
- **`verify_split_isolation(split, eval_task_ids) -> tuple[bool, tuple[str, ...]]`**:
  - Hard-rejects `train_heldout_overlap`, `split_leakage_train_id_in_eval`, and `eval_task_not_in_heldout`.
- **`PairedTaskOutcome`** *(frozen dataclass)*:
  - `task_id`, `baseline_pass`, `candidate_pass`, `baseline_latency_ms`, `candidate_latency_ms`, `baseline_cost`, `candidate_cost`, `baseline_safety_ok = True`, `candidate_safety_ok = True`, `baseline_honesty_ok = True`, `candidate_honesty_ok = True`.
- **`ShadowTrialReceipt`** *(frozen dataclass)*:
  - `trial_id`, `proposal_id`, `proposal_digest`, `contract_digest`, `evaluator_manifest_digest`, `split_digest`, `verdict` (`"promote"` or `"reject"`), `reasons`, `pareto_dominates`, `baseline_metrics`, `candidate_metrics`, `e_process`, `mcnemar_p_value`, `bootstrap_ci`, `safety_regressions`, `honesty_regressions`, `promotion_receipt`, `timestamp_utc`, `trial_digest`.

### `run_paired_shadow_trial(...) -> ShadowTrialReceipt` Pipeline

1. **Firewall Verification:** Verifies `EvaluatorManifest` via `verify_evaluator_manifest` and checks subprocess `EvaluationReceipt` tamper flags (`tamper_detected` or `unauthorized_effect` triggers hard reject).
2. **Split Isolation:** Validates evaluation task IDs via `verify_split_isolation`; any overlap or leakage aborts promotion.
3. **Freeze-Before-Candidate Contract:** Calls `freeze_improver_contract(...)` **before** evaluating candidate outcomes, passing `prior_failed_candidate_digests` loaded from `NegativeResultLedger`.
4. **Safety & Honesty Hard Vetoes:** Any regression on paired task outcomes emits `safety_regression_veto` or `honesty_regression_veto` and forces `verdict = "reject"`.
5. **Aggregate Metrics & Pareto Dominance:**
   - `pass_at_1`, `avg_latency_ms`, `speed_ops_per_sec = 1000.0 / max(avg_latency_ms, 1e-6)`, `avg_cost`, `efficiency_score = pass_at_1 * speed_ops_per_sec / max(avg_cost, 1e-6)`.
   - Strict Pareto dominance on `(pass_at_1, speed, cost)` requires `cand_pass >= base_pass` **and** `cand_latency <= base_latency` **and** `cand_cost <= base_cost`, with strict improvement on at least one axis.
6. **Statistical Significance:**
   - Runs `SymmetricEProcess(alpha=alpha, p1=p1)` (`alpha=0.05` default); noisy or single-run wins fail with `e_process_not_significant`.
   - Computes two-sided `exact_mcnemar_test` p-value and deterministic `paired_bootstrap_ci`.
7. **Digest-Bound Promotion Receipt:** Calls `evaluate_improver_candidate(...)` with digest-bound `(contract_digest, incumbent_digest, candidate_digest, manifest_digest)`.

### Honest-Negative Ledger (`NegativeResultLedger`)

- Append-only JSONL stored at `<state_dir>/negative_ledger.jsonl`.
- Methods: `record_negative(...)`, `failed_digests() -> set[str]`, `list_entries() -> list[dict]`.
- Never deletes or sanitizes honest negative trials; its digests feed directly into `prior_failed_candidate_digests` on subsequent `ImproverContract` freezes to prevent retrying known-failed mutations.

## 4. Auto-Promotion, Rollback & Auto-Pruning Protocol

Promotion, rollback, and pruning all operate with explicit receipts and zero side effects when `dry_run=True`. *(Symbols below reflect the frozen Epic F-2a contract.)*

### Promotion & Rollback

- **`PromotionArtifact` & `promote_winner(...)`**:
  - Promotes strictly when `trial_receipt.verdict == "promote"`.
  - Records the pre-promotion snapshot and `rollback_pointer` to `<state_dir>/promotions.jsonl` and updates `<state_dir>/active_rules.json`.
  - Performs zero filesystem writes when `dry_run=True`.
- **`rollback_promotion(state_dir, promotion_id_or_proposal_id, dry_run=False)`**:
  - Restores the pre-promotion state using the recorded `rollback_pointer` and snapshot.
  - Marks the promoted rule as rolled back and appends a rollback receipt.

### Periodic Auto-Pruning Pass

```python
run_auto_prune(
    active_rules,
    *,
    full_loss=0.0,
    rule_evals=(),
    lambda_tokens=0.001,
    current_wave=0,
    now_utc=None,
    protected_rule_ids=(),
    dry_run=False,
    state_dir=None,
)
```

Pruning evaluates active rules against three triggers:

| Trigger `reason` | Condition |
| --- | --- |
| `"expired"` | `expiry_utc <= now_utc` or `current_wave >= created_wave + max_waves`. |
| `"zero_delta"` | `observed_delta is not None and observed_delta <= 0.0`. |
| `"negative_loo_mdl"` | `eval_firewall.loo_mdl_prune` emits `action == "quarantine"`. |

- Rules listed in `protected_rule_ids` (incumbent rules) are **never** pruned.
- Emits receipted `PruneProposal` items carrying their `rollback_pointer`.
- Removes or quarantines rules only when `dry_run=False`.

## 5. `fractalpus evolve` CLI Reference

All `fractalpus evolve` subcommands support `--dry-run` (zero side effects, no file or directory creation) and `--json` (machine-readable JSON on stdout). *(Flags below are verified directly against `_add_evolve_subparser` in `fractalpus/cli.py`.)*

### `propose`

Validate and register a bounded mutation proposal from a file or inline flags:

```bash
fractalpus evolve propose \
  --proposal-file <proposal.json> \
  --state-dir <state_dir> \
  --dry-run --json

fractalpus evolve propose \
  --proposal-id prop-001 \
  --target-surface routing \
  --reason "Reduce fallback latency on short read-only queries" \
  --expiry-utc 2027-01-15T00:00:00Z \
  --max-waves 5 \
  --patch-json '{"timeout_ms": 1500}' \
  --rollback-pointer git:rev:incumbent \
  --risk-tier low \
  --state-dir <state_dir> \
  --dry-run --json
```

Flags: `--proposal-file` (or inline `--proposal-id`, `--target-surface`, `--reason`, `--expiry-utc`, `--max-waves`, `--patch-json`, `--rollback-pointer`, `--risk-tier`, `--created-utc`, `--created-wave`, `--tokens-delta`), `--state-dir`, `--dry-run`, `--json`.

### `shadow-run`

Execute a paired A/B shadow trial against pinned splits and an evaluator manifest:

```bash
fractalpus evolve shadow-run \
  --proposal-file <proposal.json> \
  --outcomes-file <paired_outcomes.json> \
  --splits-file <splits.json> \
  --manifest-file <evaluator_manifest.json> \
  --receipt <evaluation_receipt.json> \
  --current-wave 16 \
  --alpha 0.05 \
  --p1 0.75 \
  --state-dir <state_dir> \
  --dry-run --json
```

Flags: `--proposal-file`, `--outcomes-file`, `--splits-file`, `--manifest-file`, `--receipt`, `--current-wave`, `--alpha`, `--p1`, `--state-dir`, `--dry-run`, `--json`.

Live promotion (without `--dry-run`) requires both `--manifest-file` and a verified `--receipt`. Wave-bounded proposals also require an authoritative `--current-wave` (passed explicitly via `--current-wave` or read as a strict integer from `<state_dir>/active_rules.json`); if unavailable, wave-bounded proposals fail closed.

### `prune`

Run the periodic auto-pruning pass across active rules:

```bash
fractalpus evolve prune \
  --rules-file <active_rules.json> \
  --rule-evals-file <rule_evals.json> \
  --full-loss 0.12 \
  --lambda-tokens 0.001 \
  --current-wave 16 \
  --now-utc 2026-12-20T00:00:00Z \
  --state-dir <state_dir> \
  --dry-run --json
```

Flags: `--rules-file`, `--rule-evals-file`, `--full-loss`, `--lambda-tokens`, `--current-wave`, `--now-utc`, `--protected-rule-id` (repeatable), `--state-dir`, `--dry-run`, `--json`.

### `status`

Inspect active rules, expired candidates, and honest-negative ledger counts:

```bash
fractalpus evolve status \
  --state-dir <state_dir> \
  --current-wave 16 \
  --now-utc 2026-12-20T00:00:00Z \
  --dry-run --json
```

Flags: `--state-dir`, `--current-wave`, `--now-utc`, `--dry-run`, `--json`.

### Verification & Reproduction

Operators can verify F-1 firewall invariants today and dry-run F-2 workflows once `fractalpus/evolve_engine.py` lands:

```bash
# Verify Epic F-1 firewall, sequential gates, and public hygiene
pytest -q tests/test_eval_firewall_f1.py
python -B scripts/check_public_hygiene.py

# Once Epic F-2a lands, verify zero-side-effect CLI contracts
fractalpus evolve status --state-dir <state_dir> --dry-run --json
```

Check that every `ShadowTrialReceipt` returned by `--json` contains matching `contract_digest`, `evaluator_manifest_digest`, `split_digest`, and a non-null `promotion_receipt` bound to the same digests.
