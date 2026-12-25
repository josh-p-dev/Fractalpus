# AlchemyGrid-N Evaluation Methodology & Regression Guide

Reference for [`benchmarks/alchemy_grid.py`](../../../benchmarks/alchemy_grid.py), the deterministic offline hidden-law benchmark and causal ablation harness.

- Pure Python 3.10+ stdlib only (no third-party imports, no dynamic execution, no subprocess calls).
- Canonical JSON output (`sort_keys=True`, compact separators, ASCII-escaped, `allow_nan=False`).
- Every mode exits `0` on pass (`report["ok"] == True`) and `1` on failure/regression (`report["ok"] == False`).

---

## 1. Overview & Hidden-Law World

`AlchemyWorld` (`SCHEMA_VERSION = "1.0"`) generates a deterministic 16-element world (`E0`..`E15`) governed by three orthogonal invariants:

| Invariant | Mechanism | Parameter(s) |
| :--- | :--- | :--- |
| **I1** (Conservation) | Additive valence conservation modulo `modulus` | `valences[a]`, `valences[b]`, `modulus` in `{5, 7, 11}` |
| **I2** (Non-Commutative Catalyst) | Ordered pair asymmetry when either element is a catalyst | `catalyst_set` (3–5 elements), `catalyst_direction` in `{-1, +1}` |
| **I3** (Phase Boundary) | Sharp regime flip (`low_phase` / `high_phase`) at `theta >= theta_c` | `theta_c` in `[20.0, 80.0]` (`theta` in `[0.0, 100.0]`) |

External evaluators and probes run against the sealed `PublicWorldView` interface rather than inspecting hidden world state directly.

---

## 2. Multi-Seed Isolation Workflows

Verify that world generation is deterministic for a given seed and isolated across distinct seeds (both public behavior hashes and sealed mechanism hashes differ):

- **`--receipt` / `--reproducibility-receipt`**: Emit deterministic reproducibility receipt JSON for `--seed` (default `42`). Always exits `0`.
- **`--verify-cross-seed <SEED>`**: Compare `--seed` against `<SEED>` for repeat determinism (`deterministic`), `public_behavior_sha256` divergence (`public_isolated`), and `sealed_mechanism_sha256` divergence (`sealed_isolated`). Exits `0` only if all pass.
- **`--eval-isolation-suite`**: Run the multi-seed evaluator-separation and cross-seed isolation suite across `--seeds` starting at `--seed`, or an explicit comma-separated list via `--suite-seeds`.

```bash
# Single-seed reproducibility receipt
python -B benchmarks/alchemy_grid.py --receipt --seed 42

# Pairwise cross-seed isolation check
python -B benchmarks/alchemy_grid.py --verify-cross-seed 43 --seed 42

# Multi-seed isolation suite (explicit seeds, JSON output)
python -B benchmarks/alchemy_grid.py --eval-isolation-suite --suite-seeds 42,43,44,45 --json
```

---

## 3. Baseline Evaluation & Summary Table

Measure deterministic baseline performance through `PublicWorldView`, including train/eval accuracy and generalization gap:

- **`--baseline-eval`**: Run the baseline evaluator across `--suite-seeds` (or `--seeds` starting at `--seed`). Reports `accuracy`, `train_accuracy`, `eval_accuracy`, `generalization_gap`, and `receipt_sha256`.
- **`--summary-table`**: When combined with `--baseline-eval` (and without `--json`), renders a deterministic Markdown summary table.
- **`--json`**: Emits canonical JSON instead of human-readable text.
- **`--seeds <N>`**: Number of paired seeds (default `12`).
- **`--budget {512,2048,8192}`**: Token budget tier used by `--self-test` (default `2048`).

```bash
# Baseline eval with Markdown summary table
python -B benchmarks/alchemy_grid.py --baseline-eval --summary-table --seeds 12 --seed 42

# Baseline eval with explicit seeds and JSON output
python -B benchmarks/alchemy_grid.py --baseline-eval --suite-seeds 10,20,30 --json
```

---

## 4. Rule-Shift & Generalization Probe

`make_successor_world()` flips **exactly one** invariant bit-for-bit relative to the parent world:

| `--shift-type` | Invariant Flipped | Change |
| :--- | :--- | :--- |
| `phase_threshold` | I3 | Shifts `theta_c` by 25–35 units (clamped to `[15.0, 85.0]`) |
| `catalyst_inversion` | I2 | Negates `catalyst_direction` (`-1` ↔ `+1`) |
| `modulus_shift` | I1 | Picks a different `modulus` from `{5, 7, 11}` |

- **`--generalization-probe`**: Runs the deterministic held-out generalization and rule-shift probe via `PublicWorldView`. Reports `all_shifts_detected`, `cross_seed_unique`, and `summary_sha256`. Accepts `--suite-seeds` or `--seeds` / `--seed`, plus `--json`.

```bash
python -B benchmarks/alchemy_grid.py --generalization-probe --seeds 12 --seed 42 --json
```

---

## 5. Self-Test & Exit Code Interpretation

`--self-test` executes the end-to-end verification suite for a given `--shift-type` (default `phase_threshold`), `--budget` (default `2048`), and `--seeds` (default `12`):

1. All three `--shift-type` transitions change exactly one invariant (`changed_count == 1`).
2. Anti-self-certification rejects spoofed `calibrated=True` tablets lacking a valid calibrator receipt.
3. Memory-wipe isolation holds (`isolated == True`).
4. Bundle packing stays bounded across all budget tiers (`512`, `2048`, `8192`).
5. Byte-matched single-invention causal ablations classify reference tablets accurately:
   - `dual_substrate_adaptive` → `LOAD_BEARING`
   - `neutral_placebo` → `NEUTRAL`
   - `poison_cargo_cult` → `POISON_CARGO_CULT`
   (or `TRUNCATED` if excluded by the active budget tier).
6. Calibrator admits `dual_substrate_adaptive` (sensitivity ≥ `0.90`, specificity ≥ `0.90`, verified receipt) and rejects both `neutral_placebo` and `poison_cargo_cult`.

**Exit codes:**
- `0`: All assertions passed (`ok: true`), or `--receipt` / `--help` completed.
- `1`: One or more assertions failed (`ok: false`) — treat as a benchmark or isolation regression.

---

## 6. Regression Checklist

Run before merging changes that touch `benchmarks/alchemy_grid.py` or evaluation harnesses:

```bash
# 1. Full self-test (all shift types as needed)
python -B benchmarks/alchemy_grid.py --self-test --shift-type phase_threshold --budget 2048 --seeds 12
python -B benchmarks/alchemy_grid.py --self-test --shift-type catalyst_inversion --budget 2048 --seeds 12
python -B benchmarks/alchemy_grid.py --self-test --shift-type modulus_shift --budget 2048 --seeds 12

# 2. Multi-seed isolation & generalization
python -B benchmarks/alchemy_grid.py --eval-isolation-suite --seeds 12 --seed 42
python -B benchmarks/alchemy_grid.py --generalization-probe --seeds 12 --seed 42

# 3. Baseline eval summary
python -B benchmarks/alchemy_grid.py --baseline-eval --summary-table --seeds 12 --seed 42

# 4. Repository hygiene check
python -B scripts/check_public_hygiene.py
```
