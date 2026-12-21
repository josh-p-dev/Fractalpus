# Wave 24-C — Continuous Non-Ceiling Frontier Eval Arena v2

**Issue:** `#613` | **Epics:** `#345` (F), `#361` (N) | **Milestone:** `#3 v1.14.0`
**Module:** `fractalpus/frontier_arena_v2.py`

## 1. Architecture & Lifecycle

`FrontierArenaV2` replaces static, ceiling-saturated benchmarks with a continuous, self-replenishing evaluation loop. Every task suite progresses through an append-only state machine:

```mermaid
flowchart LR
    A["ACTIVE"] -->|"Wilson LB >= 0.90<br/>or point rate >= 0.95<br/>or IRT a_j < 0.25"| S["SATURATED"]
    S -->|"Immutable RetirementReceipt<br/>+ PivotEvent (optional)"| G["GRAVEYARDED"]
    G -->|"ZPD [0.35, 0.75] synthesis<br/>+ witness check<br/>+ unique canary hash<br/>+ quorum diversity"| R["Replacement ACTIVE Suite"]
    A --> L["Pareto Frontier Leaderboard<br/>(ACTIVE suites only)"]
```

- **State Enum (`SuiteStatus`):** `ACTIVE`, `SATURATED`, `GRAVEYARDED`.
- **Append-Only History:** Graveyarded suites and their `RetirementReceipt` records are never deleted. They remain registered so future suites cannot reuse their `canary_hash` values.
- **Non-Ceiling Guarantee:** `compute_leaderboard()` excludes all `GRAVEYARDED` suites from the headline Elo/IRT/Pareto frontier score, preventing saturated benchmarks from masking frontier differences.
- **Core Data Structures:** `ArenaTask`, `TrialOutcome`, `SuiteState`, `RetirementReceipt`, `IRTCalibrationSummary`, `ParetoEntry`, and `FrontierLeaderboard` (frozen, JSON-serializable via `.to_dict()`, with `.to_markdown()` summary rendering).

## 2. Prior-Art Pyramid

1. **Dynabench (Kiela et al., 2021):** Dynamic benchmark evolution and adversarial round rotation to eliminate static ceiling saturation.
2. **LiveBench (White et al., 2024):** Contamination-free, verifiable, continuously refreshed task suites with objective ground-truth grading.
3. **Item Response Theory 1PL/2PL (Lord, 1980):** Joint latent ability $\theta_i$, suite difficulty $b_j$, and discrimination $a_j$ to detect both ceiling saturation and discrimination collapse ($a_j < a_{\min}$).
4. **Bradley-Terry / Chatbot Arena Elo (Bradley & Terry, 1952; Chiang et al., 2024):** Pairwise log-odds maximum likelihood / iterative MM for transitive Elo ratings, paired with a multi-objective Pareto frontier ($\text{Quality} \times \text{Cost} \times \text{Latency}$).
5. **Goodhart's Law & Anti-Contamination Canary Hashing:** Cryptographic `contamination_canary` salt hashes, multi-family verifier diversity via `quorum_policy.py`, and deterministic arena-rotation events via `pivot_controller.py`.

## 3. Mathematical Formulation

### 3.1 Wilson Score Lower Bound (Ceiling-Saturation Detection)

For an arm with $k$ passes out of $n$ trials on an `ACTIVE` suite ($\hat{p} = k / n$) and normal quantile $z$ (default $z = 1.96$ for 95% confidence):

$$\text{WilsonLB}(\hat{p}, n, z) = \frac{\hat{p} + \frac{z^2}{2n} - z\sqrt{\frac{\hat{p}(1 - \hat{p})}{n} + \frac{z^2}{4n^2}}}{1 + \frac{z^2}{n}}$$

A suite transitions `ACTIVE -> SATURATED -> GRAVEYARDED` when, with sufficient trials ($n \ge n_{\min}$, default `min_trials = 10`), either:
- The top-2 distinct arms both reach $\text{WilsonLB} \ge 0.90$ (`DEFAULT_SATURATION_THRESHOLD`), or
- The top-2 distinct arms both reach point pass rate $\hat{p} \ge 0.95$ (`DEFAULT_POINT_SATURATION`), or
- The suite's IRT discrimination collapses below $a_{\min} = 0.25$ (`DEFAULT_MIN_DISCRIMINATION`).

On retirement, the engine emits an immutable SHA-256-signed `RetirementReceipt`.

### 3.2 IRT 2PL Model & Discrimination Collapse

The probability that arm $i$ with latent ability $\theta_i$ passes task/suite $j$ with difficulty $b_j$ and discrimination $a_j$ is modeled by the 2-parameter logistic (2PL) curve:

$$P(\text{pass}_{ij} = 1) = \sigma\!\big(a_j(\theta_i - b_j)\big) = \frac{1}{1 + e^{-a_j(\theta_i - b_j)}}$$

When $a_j < a_{\min}$ (`0.25`), the suite no longer separates stronger arms from weaker arms (flat item characteristic curve) and is flagged for retirement even if raw pass rates have not hit the ceiling.

### 3.3 Bradley-Terry / Elo & Multi-Objective Pareto Frontier

For pairwise comparisons derived from `ACTIVE` suites only, the Bradley-Terry log-odds model assigns latent strength $\beta_i$ (mapped to Elo scale) such that:

$$P(i \succ j) = \frac{1}{1 + e^{-(\beta_i - \beta_j)}}$$

Each arm is evaluated on three objectives to construct the `FrontierLeaderboard`:
- **Quality** (higher is better): `quality_score` / `elo_rating` computed strictly over `ACTIVE` suites.
- **Cost** (lower is better): `mean_cost_usd`.
- **Latency** (lower is better): `mean_latency_ms`.

An entry is marked `is_pareto_optimal = True` if no other entry strictly dominates it on all three objectives (weakly better on all, strictly better on at least one). `GRAVEYARDED` suites are excluded from this computation.

### 3.4 ZPD Replenishment & Canary Hash Uniqueness

Upon retirement of a suite, `replenish_suite()` synthesizes replacement unseen tasks targeting the Zone of Proximal Development (ZPD) difficulty band:

$$d \in [0.35,\; 0.75] \quad (\texttt{DEFAULT\_ZPD\_BAND})$$

Each candidate task must satisfy:
1. **Witness Solvability:** Verified solvable by its `witness_solution` via `AdversarialTestVerifier` before entering `ACTIVE`.
2. **Canary Hash Uniqueness:** Its cryptographic `canary_hash` must not appear in any known or `GRAVEYARDED` suite; duplicates raise `ValueError` to block contamination.
3. **Multi-Family Verifier Diversity:** When `verifier_votes` are supplied (or via default policy), `quorum_policy` validates diverse model-family agreement.

## 4. Governance Hooks

- **`pivot_controller.py` (Arena Rotation Triggers):** When a `PivotController` is attached to `FrontierArenaV2`, ceiling saturation or contamination events emit deterministic `PivotEvent` triggers so upstream orchestration can rotate active evaluation suites without manual intervention.
- **`quorum_policy.py` (Anti-Gaming Verifier Diversity):** Newly generated ZPD tasks pass through multi-family verifier diversity checks (`QuorumBallot` / `Vote`) to prevent single-family collusion or reward hacking on self-generated tasks.

## 5. Honest Receipts

| Claim | Status | Notes |
| --- | --- | --- |
| Design & contract (`plan.md`) | Documented | Covers `FrontierArenaV2` interface, Prior-Art Pyramid, and mathematical formulation. |
| Core engine (`fractalpus/frontier_arena_v2.py`) | Implemented | Integrated with `autocurriculum.py`, `experiment_scientist.py`, and `evolve_calibration.py`. |
| Governance hooks (`pivot_controller.py`, `quorum_policy.py`) | Implemented | Provides `PivotController` rotation events and multi-family `QuorumBallot` diversity checks. |
| Automated tests (`tests/test_w24c_frontier_arena_v2.py`) | `unit_verified` | Deterministic unit, lifecycle, contamination, quorum, calibration, and `run_frontier_arena_self_test()` receipts. |
| Live multi-round evaluation | Pending (`live_verified` not yet run) | Requires live model trial outcomes across `ACTIVE` suites before upgrading `honesty_tag` from `unit_verified` to `live_verified`. |

### Honesty Tag Contract
- `unit_verified`: Deterministic unit/lifecycle tests pass locally (including synthetic ceiling saturation -> graveyard -> ZPD replenishment -> Pareto leaderboard update).
- `live_verified`: End-to-end execution with live model outcomes and real cost/latency telemetry recorded on `ACTIVE` suites.
