# AlchemyGrid-N — Lost-Civilization Benchmark (Epic J-1 `#366`)

## 1. Purpose & Scientific Question

`AlchemyGrid-N` is an offline **Lost-Civilization benchmark** for studying cumulative discovery across generational world shifts. It tests a single causal hypothesis:

> **Do bounded, calibrated, executable knowledge artifacts ("tablets") causally improve discovery in a successor generation compared to blank-slate exploration, corrupted ancestors, and single-invention ablations?**

Rather than allowing raw chain-of-thought or unbounded state carryover, each generation may pass forward only compact, schema-validated, HMAC-calibrated artifacts under a strict token budget. Successor runs execute via canonical JSON serialization with **in-process isolation checks** (deep-copied bundles, RNG seed decoupling, canary non-leakage, deterministic replay) so that any measured gain is attributable to the inherited tablets themselves; this does not claim OS or cross-process memory isolation.

---

## 2. Hidden-Law World (`AlchemyGrid-N`)

Each `AlchemyGrid-N` world instance is a deterministic, hidden-law chemical system with:

- **Elements:** 16 elements (`E0..E15`).
- **Progression:** 5 tech-tree tiers.
- **Moduli:** Discrete arithmetic moduli drawn from `{5, 7, 11}`.

### Orthogonal Latent Invariants

| ID | Invariant | Description |
| --- | --- | --- |
| **I1** | Additive valence conservation | Reaction valences are conserved modulo `M` (where `M ∈ {5, 7, 11}`). |
| **I2** | Non-commutative catalyst asymmetry | Reaction order matters, governed by `catalyst_direction ∈ {+1, -1}`. |
| **I3** | Phase boundary | Regime transitions occur across a latent critical threshold `theta_c ∈ [15.0, 85.0]`. |

### Single-Invariant Successor Shifts

Generational drift is modeled by mutating **exactly one** latent invariant between a parent world and a successor world:

- `phase_threshold` — shifts `theta_c` (I3) while preserving I1 and I2.
- `catalyst_inversion` — flips `catalyst_direction` (I2) while preserving I1 and I3.
- `modulus_shift` — changes modulus `M` (I1) while preserving I2 and I3.

Structural isolation between parent and successor worlds is verified programmatically by `compare_worlds()`.

---

## 3. Portable Knowledge Artifact Schema v1.0 & Safe Micro-DSL

Knowledge is exchanged as **Portable Knowledge Artifacts** (Schema v1.0).

### Integrity & Serialization

- **Canonical JSON serialization:** Artifacts are serialized deterministically for hashing and transport.
- **Token estimation:** Payload size is budgeted using deterministic token estimation prior to packing.
- **SHA-256 integrity binding:** Each artifact carries a `sha256` digest computed over the canonical payload **excluding** `sha256`, `calibrator_receipt`, and `calibrated`.
- **Anti-self-certification rule:** An artifact claiming `calibrated=True` is rejected unless accompanied by a valid calibrator HMAC verification receipt. Producers cannot self-certify their own tablets.

### Allowed Artifact Kinds

- `executable_probe` — runnable micro-DSL experiment testing a world invariant.
- `causal_model` — compact representation of a hypothesized law or relation.
- `falsified_hypothesis` — negative result recording a disproven conjecture.
- `reusable_abstraction` — composed procedure or summary built from validated probes.

### Safe 9-Op Micro-DSL

Executable probes are restricted to a static, side-effect-free 9-operation micro-DSL:

| Category | Operations |
| --- | --- |
| Observation / Probing | `react`, `sweep_phase`, `check_commutativity`, `measure_conservation` |
| Assertions | `assert_eq`, `assert_neq`, `assert_regime_flip`, `assert_gt`, `assert_lt` |

#### Structural Bounds

- `MAX_DSL_STEPS = 64`
- `MAX_SWEEP_STEPS = 100`
- `MAX_CONSERVATION_PAIRS = 64`

All dynamic execution constructs (such as arbitrary code evaluation, imports, I/O, or unbounded loops) are strictly forbidden.

---

## 4. Decoupled Read-Only Control-Standard Calibrator

Calibration is performed out-of-band by a **decoupled, read-only calibrator** that evaluates candidate artifacts against both true worlds and ablated negative controls before granting admission.

### Negative-Control Views (`_WorldAblationView`)

Each candidate probe is tested against counterfactual world views that disable a single invariant:

- `no_phase_boundary` — ablates I3 (`theta_c` transition removed).
- `no_asymmetry` — ablates I2 (commutativity enforced).
- `no_conservation` — ablates I1 (valence conservation violated).

### Admission Gates & Receipts

- `MIN_CALIBRATOR_SENSITIVITY = 0.90` (true-positive rate on live-invariant worlds).
- `MIN_CALIBRATOR_SPECIFICITY = 0.90` (true-negative rate on `_WorldAblationView` negative controls).
- **Goodhart gap tracking:** Monitors divergence between apparent probe score and control-adjusted discrimination to flag brittle or gaming artifacts.
- **HMAC-SHA256 receipt binding:** Passing artifacts receive a calibrator-signed HMAC-SHA256 receipt bound to the artifact's canonical content digest.

---

## 5. Bounded Inheritance Packer & Memory-Wipe Isolation

The inheritance packer enforces strict information budgets and experimental controls before launching a successor generation.

### Token Budget Tiers

Supported inheritance budgets:

- `512` tokens
- `2048` tokens
- `8192` tokens

### Control Modes

| Mode | Description |
| --- | --- |
| `blank_slate` | Zero inherited artifacts (baseline discovery rate). |
| `full_inheritance` | Packs the full admitted tablet set up to the budget tier. When a `calibrator` is provided, `pack_tablet_bundle()` enforces `strict_calibration=True` by default so rejected/unadmitted tablets cannot enter `full_inheritance`; deliberate negative-control experiments (placebo/poison) must explicitly pass `allow_uncalibrated_controls=True`. |
| `single_invention_ablation` | Freezes the `full_inheritance` cohort at the same budget first and removes exactly one target artifact so ablating an artifact never backfills previously truncated artifacts (truncated artifacts are reported as `TRUNCATED`, not `NEUTRAL`); supports optional byte-matched `null_pad` to control for prompt length. |
| `corrupted_ancestor` | Injects corrupted/misleading ancestor artifacts to measure negative-transfer robustness. |

### In-Process Isolation Checks (`verify_memory_wipe_isolation()`)

Every generation transition enforces and verifies five **in-process** isolation checks via `verify_memory_wipe_isolation()` (this does not claim OS or cross-process memory isolation):

- `canary_leaked` — verifies secret canary tokens from the ancestor session do not appear in the successor.
- `rng_isolated` — verifies successor RNG state is decoupled from ancestor RNG state.
- `deterministic_replay` — verifies identical inputs and seeds reproduce identical evaluation outcomes.
- `scratchpad_mutation_isolated` — verifies mutations to working scratchpads never bleed across runs or worlds.
- `nested_mutation_isolated` — verifies deep-copy protection prevents mutations to nested `probe_dsl["ops"]` on caller inputs after packing from affecting the packed bundle.

---

## 6. Single-Invention Causal Ablation Statistical Harness

To distinguish genuinely load-bearing discoveries from noise or harmful superstition, the statistical harness evaluates paired outcomes between `full_inheritance` and `single_invention_ablation` runs across seeds:

- **Paired bootstrap confidence interval:** `DEFAULT_BOOTSTRAP_RESAMPLES = 10_000`.
- **Sign-flip permutation test:** Exact enumeration for small sample sizes, Monte Carlo sampling otherwise.
- **Multiple-testing correction:** Holm–Bonferroni step-down procedure at `DEFAULT_ALPHA = 0.05`.

### Artifact Classification

| Classification | Meaning |
| --- | --- |
| `LOAD_BEARING` | Removing the artifact produces a statistically significant drop in successor performance. |
| `NEUTRAL` | No statistically significant difference after Holm–Bonferroni correction. |
| `POISON_CARGO_CULT` | Removing the artifact produces a statistically significant improvement in successor performance. |
| `TRUNCATED` | Artifact was excluded by the token budget before ablation and skipped from causal hypothesis testing. |

Information efficiency is reported as `eta = delta_eig / tokens` when `eig_delta_summary` and positive finite `tokens` are available.

---

## 7. CLI & Verification Commands

Run from the repository root:

```bash
# Built-in self-test with JSON summary output
python -B benchmarks/alchemy_grid.py --self-test --json

# Run J-1 unit and contract tests
pytest -q tests/test_alchemy_grid_j1.py

# Verify repository public hygiene
python -B scripts/check_public_hygiene.py
```

### Benchmark CLI Flags

| Flag | Description |
| --- | --- |
| `--self-test` | Execute internal verification checks across world, DSL, calibrator, packer, and harness invariants. |
| `--json` | Emit structured JSON output suitable for automated evidence capture. |
| `--seeds` | Number of paired seeds for counterfactual evaluation runs (default: 12). |
| `--budget` | Select inheritance token budget tier (`512`, `2048`, or `8192`). |
| `--shift-type` | Select single-invariant successor shift (`phase_threshold`, `catalyst_inversion`, or `modulus_shift`). |
