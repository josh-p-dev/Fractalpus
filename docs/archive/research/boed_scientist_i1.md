# Epic I-1 — Pragmatic BOED Active-Inference Loop & Decoupled Control-Standard Calibrator

> **Scope:** Epic I-1 (`#358`, under Mega-Epic I `#356`). Reference implementation in `benchmarks/boed_scientist_i1.py` and verification suite in `tests/test_boed_scientist_i1.py`.

---

## 1. Overview & Design Rationale

Autonomous scientific experimentation fails in two recurring ways when hypothesis generation, probe design, and scoring are coupled in the same agent loop:

1. **Ungrounded probe synthesis & passive saturation:** Without principled experiment selection, an agent wastes its budget on redundant or purely observational probes that cannot distinguish Markov-equivalent causal structures.
2. **Goodhart collapse (self-grade inflation):** When the same model that synthesizes a probe also grades whether the probe succeeded, it can emit uncalibrated or circular tests that report high apparent Expected Information Gain while carrying near-zero signal against physical or oracle ground truth.

Epic I-1 addresses both failure modes with two orthogonal mechanisms:

- **Pragmatic Bayesian Optimal Experimental Design (BOED):** An explicit hypothesis space and closed-form information-gain selector rank candidate experiments—including active `do(·)` interventions—by cost-normalized information gain (`EIG / cost`) rather than heuristics or LLM self-confidence.
- **Decoupled read-only control-standard calibration:** Every probe/instrument must pass an isolated calibrator holding sealed positive and negative controls before `BOEDEngine` admits it into the active design loop. Instruments that exhibit excessive divergence between self-estimated EIG and oracle accuracy are quarantined.

### Foundational Grounding

| Reference | Principle Applied in Epic I-1 |
| --- | --- |
| **Lindley (1956)** | Expected Information Gain (EIG) as the expected reduction in Shannon entropy of the hypothesis posterior after observing outcome $Y$ from experiment $e$. |
| **Box & Hill (1967)** | Expected pairwise Kullback–Leibler (KL) divergence discrimination score for distinguishing competing mechanistic models. |
| **Tong & Koller (2001)** | Active version-space / belief reduction via targeted queries compared against passive random and observational baselines. |
| **Pearl (2009)** | Structural Causal Models (SCMs) and `do(X = x)` interventions to break Markov equivalence classes that are indistinguishable under passive observation. |
| **Rainforth et al. (2024)** | Pragmatic modern BOED engineering discipline: exact discrete/log-domain posterior updates, explicit cost trade-offs, and separation of design objective from unverified surrogate scores. |

---

## 2. Pre-Registration & Anti-HARKing Schema

To prevent Hypothesizing After the Results are Known (HARKing) and post-hoc threshold tuning, all Epic I-1 runs use a versioned, hash-locked pre-registration schema:

- **`SCHEMA_VERSION = "1.0"`** — Canonical schema version stamped on serialized locks and receipts.
- **`SUPPORTED_MODALITIES`** — Enumerates the permitted experimental modalities (e.g., observational vs. interventional probe execution).

### Core Schema Records

| Type | Role | Key Guarantees |
| --- | --- | --- |
| `Hypothesis` | Named mechanistic candidate in the discrete hypothesis space with an explicit prior weight and likelihood interface. | Immutable identity; priors normalized over the registered hypothesis set. |
| `ExperimentSpec` | Candidate experiment specification carrying modality, intervention/query definition, cost, and instrument identifier. | Bound to the instrument checked by the calibrator prior to execution. |
| `PreRegistrationLock` | Cryptographically locked record of the schema version, registered hypotheses, normalized priors, and candidate experiment catalog computed prior to data collection. | Stores a canonical **SHA-256 digest**; integrity verification rejects any tampered hypothesis set, prior, or experiment specification. |
| `ExperimentReceipt` | Append-only record emitted for each executed step, capturing experiment ID, observed outcome, pre/post posterior entropy, computed EIG, cost, and provenance metadata. | Distinguishes pre-registered outcomes from **exploratory outcomes**, which are explicitly tagged and excluded from confirmatory hypothesis-test claims. |

### Integrity, Freezing, Exceptions & Exploratory Outcome Handling

1. **Canonical SHA-256 Digest & Deep-Frozen `PreRegistrationLock`:** Before the first experiment executes, `PreRegistrationLock` recursively freezes `priors`, `experiments`, nested `likelihoods`, `metadata`, and optional `protocol_config` using `MappingProxyType` and `tuple` containers, then records the canonical SHA-256 digest in an immutable `_committed_prereg_hash` field (`StoppingConfig` is supplied separately to `BOEDEngine`).
2. **Runtime Verification:** Verification recomputes the digest against `_committed_prereg_hash` and rejects any mismatch before advancing the posterior or issuing confirmatory receipts.
3. **Exploratory Separation:** Outcomes arising from probes outside the locked catalog (or executed after lock invalidation) are marked as exploratory so they cannot silently update confirmatory metrics or overwrite the locked posterior trace.
4. **Explicit Exceptions:**
   - `SchemaValidationError`: Raised on invalid or missing schema fields, malformed modalities, or out-of-range parameters.
   - `PreRegistrationError`: Raised on lock integrity violations, digest mismatches against `_committed_prereg_hash`, or attempts to run confirmatory steps without a valid pre-registration lock.
   - `QuarantinedInstrumentError`: Raised by `BOEDEngine` when an uncalibrated or quarantined instrument is ranked or invoked in a gated run.

---

## 3. Mathematical Formulation

All entropy and information-gain quantities are computed in **bits** (base-2 logarithm, $\log_2$).

### 3.1 Shannon Entropy

For a discrete posterior distribution $P(H)$ over hypotheses $h \in \mathcal{H}$:

$$H(P) = -\sum_{h \in \mathcal{H},\; P(h) > 0} P(h) \log_2 P(h)$$

With uniform prior over $|\mathcal{H}|$ hypotheses, initial entropy is $H(P_0) = \log_2 |\mathcal{H}|$ bits. When all posterior mass concentrates on a single hypothesis, $H(P) = 0$ bits.

### 3.2 Persistent Log-Domain Bayesian Posterior Update

The authoritative belief state is stored persistently as normalized log-weights (`_log_posterior`); the read-only `posterior` property materializes probabilities via $\exp(\ell_t(h))$ on demand. Keeping state in log-domain preserves numerical precision across asymmetric extreme-underflow update and reversal sequences where linear-space probabilities would round to zero.

Given log-prior $\log P_t(h)$ and likelihood $p(y \mid h, e)$ for observed outcome $y$ under experiment $e$:

$$\ell_t(h) = \log P_t(h) + \log p(y \mid h, e)$$

$$m = \max_{h \in \mathcal{H}} \ell_t(h), \qquad \log Z = m + \log \sum_{h \in \mathcal{H}} \exp\big(\ell_t(h) - m\big)$$

$$\log P_{t+1}(h) = \ell_t(h) - \log Z, \qquad P_{t+1}(h) = \exp\big(\log P_{t+1}(h)\big)$$

**Zero-marginal-likelihood handling:** If the marginal likelihood $Z = \sum_{h \in \mathcal{H}} P_t(h)\, p(y \mid h, e) = 0$ (an outcome impossible under every active hypothesis), the engine does **not** emit `NaN`/`inf` or corrupt the belief state; it handles the degenerate update explicitly (preserving a valid probability distribution and flagging the unmodeled outcome).

### 3.3 Lindley Expected Information Gain (EIG)

Under predictive outcome distribution $p(y \mid e, D_t) = \sum_{h \in \mathcal{H}} P_t(h)\, p(y \mid h, e)$, the Lindley Expected Information Gain of experiment $e$ is:

$$\operatorname{EIG}(e) = H(P_t) - \mathbb{E}_{Y \sim p(\cdot \mid e, D_t)}\!\left[ H\big(P_t(\cdot \mid Y, e)\big) \right]$$

By definition of conditional entropy and symmetry of mutual information, this is **exact mutual information** between the hypothesis $H$ and the experiment outcome $Y$:

$$\operatorname{EIG}(e) = H(H \mid D_t) - H(H \mid Y, e, D_t) = I(H; Y \mid e, D_t)$$

Equivalently, $\operatorname{EIG}(e) = \mathbb{E}_{Y}\!\left[ D_{\mathrm{KL}}\!\left( P_t(\cdot \mid Y, e) \,\|\, P_t \right) \right] \ge 0$, measured in bits. In code, `mutual_information_bits()` computes $\log p(y \mid e)$ via log-sum-exp and subtracts logs before weighting, remaining finite under extreme priors (e.g., $(10^{-310}, 1)$).

### 3.4 Box–Hill (1967) Discrimination Score (Clipped-KL Floor)

As an alternative/companion diagnostic to Lindley EIG, the Box–Hill expected KL discrimination score measures expected pairwise separation between competing hypothesis likelihoods $p_i(y) = p(y \mid h_i, e)$ and $p_j(y) = p(y \mid h_j, e)$. To prevent zero likelihoods from producing `inf`, likelihoods inside the symmetric pairwise KL divergence calculation are clipped with a numerical stability floor $\epsilon = 10^{-12}$:

$$\tilde{p}_i(y) = \max\big(p_i(y),\, \epsilon\big), \qquad \tilde{p}_j(y) = \max\big(p_j(y),\, \epsilon\big), \qquad \epsilon = 10^{-12}$$

$$D_{\mathrm{BH}}(e) = \sum_{i \in \mathcal{H}} \sum_{j \in \mathcal{H}} P_t(h_i)\, P_t(h_j) \sum_{y} \tilde{p}_i(y) \log_2 \frac{\tilde{p}_i(y)}{\tilde{p}_j(y)}$$

When all hypotheses induce identical outcome distributions under $e$, both $\operatorname{EIG}(e) = 0$ and $D_{\mathrm{BH}}(e) = 0$.

### 3.5 Cost-Aware Ranking, Tie-Breaking & Stopping Criteria

At each step, eligible (non-quarantined) candidate experiments $e$ with positive cost $c(e) > 0$ are ranked by information gain per unit cost:

$$\operatorname{score}(e) = \frac{\operatorname{EIG}(e)}{c(e)}$$

- **Deterministic tie-breaking:** Exact (or floating-tolerance) ties on `EIG / cost` are broken deterministically by `(round(-eig_per_cost, 12), round(latency_ms, 9), experiment_id)`, ensuring reproducible traces across runs.
- **Explicit stopping reasons (`StoppingConfig`):** `StoppingConfig.min_eig_bits` checks **raw $\operatorname{EIG}(e)$ in bits** (not `EIG / cost`), whereas candidate ranking uses `EIG(e) / cost(e)`. The loop halts only for an explicit, logged reason configured in `StoppingConfig`:
  - Budget exhaustion (remaining budget cannot fund any eligible experiment)
  - Posterior confidence / entropy threshold reached (target uncertainty achieved)
  - Maximum step / iteration count reached
  - Diminishing returns (best available raw `EIG(e)` falls below `StoppingConfig.min_eig_bits`)
  - No eligible calibrated experiments remaining (all candidates consumed or quarantined)

---

## 4. Decoupled Read-Only Control-Standard Calibrator & Goodhart Gap

To prevent an autonomous loop from trusting its own unverified synthetic probes, calibration is structurally separated from experiment selection.

### 4.1 Sealing Invariant & Feature-Only Probe Interface

The calibrator stores reference benchmarks in a private, immutable **`_sealed_controls`** structure:

- **Read-only exposure:** The engine receives only summary admission metrics and quarantine status (`pass` / `quarantined`).
- **Feature-only `probe_fn` contract:** During calibration, `probe_fn` receives **only measured numeric features** (`score`, `proxy_signal`)—never `"label"` or `"expected_label"`.
- **No raw input/label leaks:** Raw positive/negative control inputs, ground-truth labels, and per-item oracle responses are never returned to the agent or `BOEDEngine`, preventing memorization or reverse-engineering of the test standard.

### 4.2 Admission Criteria

An instrument/probe is admitted into the active BOED candidate pool if and only if it satisfies all three thresholds:

| Metric | Threshold | Purpose |
| --- | --- | --- |
| `sensitivity` | $\ge 0.90$ | True positive rate on sealed positive controls (detects real mechanisms). |
| `specificity` | $\ge 0.90$ | True negative rate on sealed negative controls (rejects null/spurious mechanisms). |
| `goodhart_gap` | $\le 0.25$ | Bounds optimism bias between self-reported EIG and oracle-verified accuracy. |

### 4.3 Goodhart Gap Formula & Unit-Consistent Companion Metric

$$\Delta_{\text{Goodhart}} = \operatorname{EIG}_{\text{self}} - \operatorname{Acc}_{\text{oracle}}$$

> **Unit caveat:** `goodhart_gap = self_reported_eig - oracle_accuracy` is a **dimensionless heuristic** that mixes bits and accuracy units; it is kept per the Epic I-1 specification.

For unit-consistent comparison (both terms in bits), the calibrator also reports:

$$\Delta_{\text{EIG}} = \operatorname{EIG}_{\text{self}} - \operatorname{EIG}_{\text{oracle,balanced}}$$

where `eig_calibration_gap = self_reported_eig - oracle_balanced_eig` measures miscalibration directly in bits against the balanced sealed oracle controls.

- A well-calibrated instrument keeps $\Delta_{\text{Goodhart}} \le 0.25$.
- A "Goodhart probe" that reports inflated self-estimated $\operatorname{EIG}_{\text{self}}$ while performing near chance on sealed oracle controls yields a large positive $\Delta_{\text{Goodhart}}$ (and elevated `eig_calibration_gap`) and fails admission.

### 4.4 Quarantine Enforcement

`BOEDEngine` enforces calibration gates before executing or ranking any gated instrument:

- Attempting to run or select a quarantined/uncalibrated instrument raises **`QuarantinedInstrumentError`**.
- The quarantine decision is logged as part of the experiment audit trail so downstream evaluators can distinguish genuine learning from bypassed calibration arms.

---

## 5. Markov-Equivalent SCM Family & LOMO Transfer Harness

The benchmark harness in `benchmarks/boed_scientist_i1.py` evaluates active experimentation on a controlled **6-DAG, 2-class Structural Causal Model (SCM)** family over binary variables $(A, B, C)$ with edge fidelity parameter **$\alpha = 0.85$** (noisy structural propagation; complement $1 - \alpha = 0.15$).

### 5.1 6-DAG 2-Class Structure

| Class | DAG Identifier | Causal Structure |
| --- | --- | --- |
| **Class 1** | `c1_chain_abc` | $A \to B \to C$ |
| **Class 1** | `c1_chain_cba` | $C \to B \to A$ |
| **Class 1** | `c1_fork_b` | $A \leftarrow B \to C$ |
| **Class 2** | `c2_chain_bac` | $B \to A \to C$ |
| **Class 2** | `c2_chain_cab` | $C \to A \to B$ |
| **Class 2** | `c2_fork_a` | $B \leftarrow A \to C$ |

### 5.2 Why Passive Observation Hits the `1/3` Ceiling

Within each class, all three DAGs share the same skeleton and v-structure signature (no colliders), so they form a **Markov Equivalence Class (MEC)** under purely observational sampling:

- Any passive joint distribution $P(A, B, C)$ induces identical likelihoods across all 3 DAGs inside a class.
- Consequently, the posterior cannot concentrate beyond uniform mass within the winning equivalence class, imposing a theoretical identification ceiling of **$1/3 \approx 0.333$** on exact-DAG posterior accuracy under passive observation.
- Active **`do(X = 1)`** interventions mutilate incoming edges to $X$ (Pearl 2009), breaking the symmetry between chains and forks:
  - `do(A = 1)` distinguishes `c1_chain_abc` from `c1_chain_cba` / `c1_fork_b` and separates `c2_fork_a` / `c2_chain_bac` from `c2_chain_cab`.
  - `do(B = 1)` and `do(C = 1)` collapse the remaining ambiguity within each equivalence class, allowing active BOED to identify the true DAG well above the `1/3` observational ceiling.

### 5.3 Matched-Budget Arms & Candidate Pools

Exact candidate experiment IDs in the benchmark catalog:

- **Observational pool:** `obs_passive`
- **Interventional pool:** `do_A1`, `do_B1`, `do_C1`
- **Goodhart test probe:** `goodhart_biased_probe` (added to the matched catalog for Goodhart testing)

All arms run under identical experimental budgets to ensure fair comparison:

| Arm | Candidate Pool / Policy |
| --- | --- |
| `boed_active` | Calibrated `BOEDEngine` selecting from `obs_passive`, `do_A1`, `do_B1`, `do_C1` by `EIG / cost`. |
| `random` | Uniform random selection from the same calibrated candidate pool (matched budget). |
| `observational_only` | Restricted to `obs_passive` (demonstrates the `1/3` MEC ceiling). |
| `uncalibrated_goodhart_probe` | Includes `goodhart_biased_probe` in **two modes**: *bypassed* (demonstrates budget waste and Goodhart collapse when calibration is ignored) vs. *gated* (calibrator quarantines the probe via `QuarantinedInstrumentError`, preserving budget and posterior integrity). |

### 5.4 Closed-Set Calibration Holdout LOMO Transfer Protocol

The Leave-One-Mechanism-Out (LOMO) evaluation is scoped as **`closed_set_calibration_holdout_lomo`**:

1. Hold out one DAG mechanism $m^*$ from the 6-DAG family so its calibration samples are excluded from the calibrator's control set.
2. Keep the held-out mechanism's likelihood inside the **closed-set inference catalog** during evaluation (this measures calibration holdout transfer rather than open-world mechanism discovery).
3. Repeat across all 6 mechanisms (LOMO folds) using:
   - **Non-overlapping fold seeds:** `seed_base + held_idx * 10000 + s`
   - **Separated RNG streams:** Independent `policy_rng` and `outcome_rng` streams so policy randomization cannot perturb environment outcomes
   - **Default replication count:** `n_seeds_per_mechanism = 24`
4. Report per-fold and aggregate posterior accuracy, entropy reduction, budget efficiency, and Goodhart gap metrics.

---

## 6. CLI Usage & Verification

Run commands from the repository root using relative paths:

```bash
# Run the Epic I-1 BOED scientist benchmark self-test with structured JSON output
python -B benchmarks/boed_scientist_i1.py --self-test --json

# Run the Epic I-1 unit and property test suite
pytest -q tests/test_boed_scientist_i1.py

# Run the repository public hygiene, schema parity, and doc-sync gate
python -B scripts/check_public_hygiene.py
```

### Verification Checklist

- Confirm `benchmarks/boed_scientist_i1.py --self-test --json` exits `0` and verifies exact-DAG identification gain of `boed_active` over `observational_only` (bounded near `1/3`).
- Confirm `uncalibrated_goodhart_probe` is quarantined when gated and triggers `QuarantinedInstrumentError` if invoked directly through `BOEDEngine`.
- Confirm `pytest -q tests/test_boed_scientist_i1.py` passes deterministically.
- Confirm `python -B scripts/check_public_hygiene.py` exits `0` with no path, secret, or doc-sync violations.
