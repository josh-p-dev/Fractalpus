# Experiment Scientist (`fractalpus.experiment_scientist`)

`ExperimentScientist` provides pre-registered, paired randomized blind evaluation for Fractalpus policies and benchmarks using anytime-valid `SymmetricEProcess` betting martingales. All text fields are sanitized via `TelemetryMiner.sanitize_text` and committed with deterministic SHA-256 hashes.

## Core Components

### `PreRegisteredHypothesis`
Frozen dataclass representing a pre-registered experimental hypothesis:
- `hypothesis_id: str` (sanitized)
- `title: str` (sanitized)
- `null_hypothesis: str` (sanitized)
- `alternative_hypothesis: str` (sanitized)
- `alpha: float = 0.05` (must be in `(0, 1)`)
- `p1: float = 0.75` (must be in `(0.5, 1)`)
- `seed: int = 42` (deterministic randomization seed)
- `pre_registered_utc: str` (ISO-8601 UTC timestamp)
- `hypothesis_hash: str` (SHA-256 of canonical hypothesis payload)
- `sanitized: bool = True` (must be `True`)

Methods:
- `compute_hash() -> str`
- `to_dict() -> dict[str, Any]`
- `from_dict(data) -> PreRegisteredHypothesis`

### `ExperimentScientist`
- `pre_register(*, hypothesis_id, title, null_hypothesis, alternative_hypothesis, alpha=0.05, p1=0.75, seed=42, pre_registered_utc=None) -> PreRegisteredHypothesis`
- `evaluate_paired_blind(hypothesis, baseline, candidate, *, scorer=None, blind_assignments=True, notes="", evaluated_utc=None) -> ExperimentReceipt`
  - Pairs `TraceBundle` records (by `trace_id` when available, otherwise positionally) or arbitrary sequences.
  - Shuffles pair order deterministically using `hypothesis.seed` and optionally blinds baseline/candidate assignment order.
  - Updates `SymmetricEProcess(alpha=hypothesis.alpha, p1=hypothesis.p1)` sequentially, recording `betting_martingale_trajectory`.
  - Computes final `EProcessVerdict` via `evaluate_paired_eprocess`.
- `emit_receipt(receipt, output_path) -> Path`
  - Writes `experiment_receipt.json` with `indent=2, sort_keys=True`.

## `experiment_receipt.json` Schema (`ExperimentReceipt`)

- `hypothesis_id: str`
- `hypothesis_hash: str`
- `pre_registered_utc: str`
- `evaluated_utc: str`
- `seed: int`
- `num_pairs: int`
- `wins: int`
- `losses: int`
- `ties: int`
- `betting_martingale_trajectory: list[float]` (starts at `1.0`, one entry per evaluated pair)
- `final_e_value: float`
- `demotion_e_value: float`
- `p_anytime: float`
- `effect_size: float`
- `ci_95: list[float]` (2-element `[low, high]` Wilson 95% CI)
- `verdict: str` (`"PROMOTE" | "REJECT" | "INCONCLUSIVE"`)
- `provenance_sha256: str` (SHA-256 of canonical receipt payload)
- `sanitized: bool` (always `true`)
- `notes: str` (sanitized)

## CLI Usage

```bash
python -m fractalpus.experiment_scientist \
  --baseline <ops_dir>/runs/baseline_bundle.json \
  --candidate <ops_dir>/runs/candidate_bundle.json \
  --output <ops_dir>/runs/experiment_receipt.json \
  --hypothesis-id hyp-001 \
  --title "Paired Policy Evaluation" \
  --alpha 0.05 \
  --p1 0.75 \
  --seed 42
```
