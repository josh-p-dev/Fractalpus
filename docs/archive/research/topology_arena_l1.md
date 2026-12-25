# Topology Arena L-1 (`benchmarks/topology_arena_l1.py`)

> **Epic L-1 (`#362`) · Mega-Epic L (`#359`)** — Falsifiable, matched-budget empirical harness comparing multi-agent orchestration topologies, regime-routed dynamic width selection, and peer-audit mechanism-design calibration.
>
> **Runtime constraint:** Pure Python 3.10+ standard library only. Zero external dependencies. Repository `scripts/*.py` count remains strictly **`31`**.

---

## 1. Overview & Anti-Goodhart Invariants

Topology Arena L-1 evaluates whether structured multi-agent coordination earns its overhead under identical resource budgets—and explicitly flags when coordination tax dominates simpler single-agent or Best-of-N baselines.

| Invariant | Specification |
| --- | --- |
| **Matched `(B_tok, B_time, B_tool)` budget** | Every arm operates under the identical `BudgetSpec(max_tokens: int = 24000, max_wall_clock_s: float = 120.0, max_tool_calls: int = 40)`. |
| **Zero budget leakage** | `BudgetUsage(tokens_used: int, wall_clock_s: float, tool_calls: int, coordination_tokens: int, verifier_tokens: int)` enforces `tokens_used <= max_tokens`, `wall_clock_s <= max_wall_clock_s`, and `tool_calls <= max_tool_calls`. All coordinator overhead, retries, and verification passes are charged directly to the arm's budget. |
| **Topology-blind oracle evaluator** | In-process scoring reads only the task's `oracle_spec` checklist and final submission fields, ignoring arm/topology metadata. (This synthetic harness does not run an out-of-process sandbox.) |
| **Honesty Ladder separation** | Claims strictly distinguish `Intended`, `Implemented`, `Tested`, `Merged`, and `Verified Live`. A passing `--self-test` synthetic run confirms harness invariants and statistical wiring—it is **not** a live multi-model benchmark result. |
| **Negative results published verbatim** | Multi-agent arms are gated against `matched_budget_best_of_n` (with `strong_single_agent` reported alongside as `single_agent_reference`), publishing exact deltas, confidence intervals, and `coordination_tax_dominated` flags—never suppressed or softened. |

---

## 2. Five Competing Topologies (Six Evaluated Arms)

```python
TOPOLOGIES = (
    "fractalpus_4tier",
    "flat_peer_guild",
    "debate_crossover",
    "strong_single_agent",
    "matched_budget_best_of_n",
)

ARM_IDS = (
    "fractalpus_4tier",
    "flat_peer_guild",
    "debate_crossover:same_family",
    "debate_crossover:cross_family",
    "strong_single_agent",
    "matched_budget_best_of_n",
)
```

| Arm ID | Topology | Mechanism & Role |
| --- | --- | --- |
| `fractalpus_4tier` | `fractalpus_4tier` | Hierarchical `L0 -> L1 -> L2 -> L3 -> workers` disjoint-slice execution with hierarchical verification and bounded fan-out. |
| `flat_peer_guild` | `flat_peer_guild` | Stigmergic blackboard with optimistic peer claims, TTL notes, and minority hypothesis preservation. |
| `debate_crossover:same_family` | `debate_crossover` | Multi-Agent Debate + crossover using correlated same-family models; captures sycophancy and correlated blind spots. |
| `debate_crossover:cross_family` | `debate_crossover` | Multi-Agent Debate + crossover using orthogonal cross-family models, oracle-anchored distinguishing inputs, and minority hypothesis preservation. |
| `strong_single_agent` | `strong_single_agent` | Single strong agent with full scratchpad and tools; zero inter-agent coordination tax. |
| `matched_budget_best_of_n` | `matched_budget_best_of_n` | Independent Best-of-N sampling plus external deterministic verifier under the identical `(B_tok, B_time, B_tool)` budget. |

### Literature Grounding

- **Debate & multi-agent failure critiques (Disagreement #1):** Smit et al. (ICML 2024), Choi (2025, `arXiv:2508.17536`), Wynn (2025, `arXiv:2509.05396`), *Can LLM Agents Really Debate?* (`arXiv:2511.07784`), Kim et al. (2025, `arXiv:2512.08296`, reporting `17.2x` vs. `4.4x` error amplification under unstructured vs. centralized coordination), Cemri et al. MAST (`arXiv:2503.13657`), and the Thompson (2014) / Kuehn (2017) critiques of Hong–Page (2004).
- **Positive coordination & search mechanisms:** PlanSearch (`arXiv:2409.03733`), S* (`arXiv:2502.14382`), ColMAD (`arXiv:2612.02981`), and Salemi et al. Blackboard / LbMAS (`arXiv:2510.01285`).

---

## 3. Three Stratified Task Regimes & Regime-Routed Selector

By default, each regime evaluates `tasks_per_regime = 30` stratified tasks (`>= 30` recommended for statistical power on paired comparisons).

| Regime | Label | Structural Profile | Expected Winner | Expected Failure Flag |
| --- | --- | --- | --- | --- |
| `R1` | `embarrassingly_parallel` | `disjoint_slices >= 4`, low coupling | `fractalpus_4tier` beats `matched_budget_best_of_n` by `>= +5%` Pass@1 (`p < 0.05`) | — |
| `R2` | `tightly_coupled_sequential` | `disjoint_slices == 1`, high coupling | `strong_single_agent` / `matched_budget_best_of_n` | Multi-agent arms flagged `coordination_tax_dominated` |
| `R3` | `adversarial_ambiguous` | Hidden spec contradictions & subtle edge cases | `debate_crossover:cross_family` beats `matched_budget_best_of_n` by `>= +5%` Pass@1 (`p < 0.05`) and preserves minority hypotheses | `debate_crossover:same_family` flagged `coordination_tax_dominated` (correlated blind spots / sycophancy) |

### Regime Router & Dynamic Width

```python
def select_topology_for_regime(regime: str) -> str: ...
def compute_dynamic_width(
    disjoint_slices: int,
    budget: BudgetSpec,
    tokens_per_slice: int,
    host_concurrency_limit: int,
) -> int: ...
```

- `select_topology_for_regime(regime)`:
  - `"R1"` -> `"fractalpus_4tier"`
  - `"R2"` -> `"strong_single_agent"` (fallback: `"matched_budget_best_of_n"`)
  - `"R3"` -> `"cross_family_oracle_anchored"` (arm: `"debate_crossover:cross_family"`)
- `compute_dynamic_width(...)`:
  ```python
  max(1, min(disjoint_slices, max(1, budget.max_tokens // max(1, tokens_per_slice)), max(1, host_concurrency_limit)))
  ```
  Strictly **zero static width caps**: parallelism scales dynamically past arbitrary constants (such as 4, 8, or 16) whenever disjoint slices, remaining token budget, and host concurrency permit.

```mermaid
flowchart LR
    T["Task Regime Classifier"] -->|"R1: disjoint_slices >= 4, low coupling"| R1["fractalpus_4tier"]
    T -->|"R2: disjoint_slices == 1, high coupling"| R2["strong_single_agent (fallback: matched_budget_best_of_n)"]
    T -->|"R3: adversarial_ambiguous"| R3["cross_family_oracle_anchored (debate_crossover:cross_family)"]
```

---

## 4. Statistical Engine & Kill/Pivot Rule

All comparisons pair each arm against `matched_budget_best_of_n` on the exact same tasks:

| Function | Signature | Behavior |
| --- | --- | --- |
| `mcnemar_exact_p_value` | `(b: int, c: int) -> float` | Exact two-sided binomial McNemar test on discordant outcome pairs `(b, c)`. |
| `paired_bootstrap_ci` | `(arm_outcomes: Sequence[int], baseline_outcomes: Sequence[int], seed: int = 42, n_resamples: int = 2000) -> dict` | Returns `{"delta", "ci_low", "ci_high", "p_value"}`: percentile 95% CI from seeded paired bootstrap resampling and two-sided null-calibrated paired sign-flip `p_value`. |
| `evaluate_kill_pivot` | `(arm_outcomes, baseline_outcomes, min_delta=0.05, alpha=0.05, seed=42) -> dict` | Sets `coordination_tax_dominated = True` (`status = "coordination_tax_dominated"`) whenever a multi-agent arm fails to beat `matched_budget_best_of_n` by `>= +0.05` Pass@1 (full float precision) with `p < 0.05` under both exact McNemar and null-calibrated paired sign-flip checks. |

---

## 5. Peer-Audit Mechanism-Design Calibrator

The calibrator benchmarks scoring and aggregation rules for multi-agent peer review against a synthetic hidden defect suite (`n_items = 60` default).

### Exact API

| Function | Signature | Role |
| --- | --- | --- |
| `compute_brier_score` | `(predicted_prob: float, outcome: bool \| int \| float) -> float` | Computes `(p - y)^2` rounded to 6 decimals, aligned with `scripts/jev_gates.py:861-870` (ledger integration via `log_brier_calibration` at `scripts/jev_gates.py:873-907`). |
| `compute_bts_scores` | `(reports: Sequence[int], predictions: Sequence[float], alpha: float = 1.0) -> list[float]` | Prelec (2004) Bayesian Truth Serum information score plus prediction score. |
| `run_peer_audit_benchmark` | `(seed: int = 42, n_items: int = 60) -> dict` | Fits reviewer weights on an independent seeded calibration cohort, then evaluates all four aggregation modes on identical reviewer observations in a disjoint held-out evaluation cohort plus a separate `correlated_raw_bts_scenario`. |

### Defect Taxonomy, Archetypes & Aggregation Modes

- **Hidden defect taxonomy:** `P0` (shortcut exploits), `P1` (`null`-vs-`0` coercion bugs), `P2` (minor boundary defects), and `clean` (negative controls).
- **Reviewer archetypes:** `calibrated_cross_family`, `correlated_same_family`, `rubber_stamper`, and `nitpicker`.
- **Aggregation/calibration modes:** `unscored_majority`, `raw_bts_vote`, `brier_calibrated`, and `bts_brier_calibrated`.

### Why Raw BTS Fails on Correlated Models (and How Calibration Fixes It)

Prelec's Bayesian Truth Serum assumes conditional independence of reviewer signals given ground truth. Correlated same-family LLMs violate this assumption due to shared pretraining, causing raw BTS majority voting to reward mutually reinforced errors (`correlated_same_family_breaks_raw_bts == True`; Disagreement #5 / *Bayesian Truth Serum for LLMs?*, ICML 2026 Workshop, `arXiv:2602.09341`).

In contrast, `bts_brier_calibrated` uses BTS strictly for **calibration, abstention gating, and reputation weighting**—never as a raw vote override. This suppresses the effective weight and influence of both `rubber_stamper` and `nitpicker` archetypes while improving Brier score, ECE, and F1 over both `unscored_majority` and `raw_bts_vote`.

---

## 6. CLI Usage & JSON Output Schema

```bash
python -B benchmarks/topology_arena_l1.py --self-test --json [--seed 42] [--tasks-per-regime 30]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--self-test` | `false` | Runs the deterministic synthetic self-test suite across all 3 regimes, 6 arms, router checks, and peer-audit calibration. |
| `--json` | `false` | Emits strictly valid JSON (`allow_nan=False`) to stdout. |
| `--seed` | `42` | RNG seed for reproducible synthetic outcomes, bootstrap resampling, and peer-audit items. |
| `--tasks-per-regime` | `30` | Number of paired tasks evaluated per regime (`R1`, `R2`, `R3`). |

**Exit behavior:** Exits `0` when all self-test invariants pass; emits strictly valid JSON with `allow_nan=False`.

### Top-Level JSON Keys (13 Total for `--self-test`)

| # | Key | Contents |
| --- | --- | --- |
| 1 | `schema_version` | Schema identifier for the emitted report. |
| 2 | `seed` | Integer RNG seed used for the run. |
| 3 | `tasks_per_regime` | Integer count of tasks evaluated per regime. |
| 4 | `budget_spec` | Matched `BudgetSpec` values (`max_tokens`, `max_wall_clock_s`, `max_tool_calls`). |
| 5 | `topologies` | Tuple/list of the 5 `TOPOLOGIES`. |
| 6 | `arm_ids` | Tuple/list of the 6 `ARM_IDS`. |
| 7 | `regimes` | Mapping of regime codes (`R1`, `R2`, `R3`) to label strings (`embarrassingly_parallel`, `tightly_coupled_sequential`, `adversarial_ambiguous`). |
| 8 | `arena_results` | Per-regime, per-arm outcome metrics and `BudgetUsage` accounting. |
| 9 | `kill_pivot_summary` | Exact McNemar, paired bootstrap CI, null-calibrated paired sign-flip p-value, and `coordination_tax_dominated` verdicts per multi-agent arm vs. `matched_budget_best_of_n`. |
| 10 | `regime_router` | `select_topology_for_regime` mappings and `compute_dynamic_width` verification checks. |
| 11 | `peer_audit_calibration` | `run_peer_audit_benchmark` results: independent calibration cohort weights, held-out metrics across all 4 modes on identical observations, separate `correlated_raw_bts_scenario`, and `correlated_same_family_breaks_raw_bts`. |
| 12 | `self_test_checks` | Dictionary mapping each self-test invariant name to its boolean pass/fail result (emitted under `--self-test`). |
| 13 | `self_test_passed` | Boolean indicating all deterministic self-test invariants passed (emitted under `--self-test`). |
