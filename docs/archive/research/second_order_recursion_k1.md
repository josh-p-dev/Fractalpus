# 2nd-Order Recursion Matrix & 2D MAP-Elites Archive (Epic K-1)

- **Reference:** Epic K-1 (`#367`) under Mega-Epic K (`#368`)
- **Primary Module:** `benchmarks/recursion_matrix.py`
- **Test Suite:** `tests/test_recursion_matrix_k1.py`
- **Schema Version:** `1.0`

## 1. Purpose & Scope

Evaluating self-improving agent harnesses requires distinguishing genuine **2nd-order meta-improvement** (an improver that produces better future improvers or generalizable capability gains) from three common false positives:

1. **1st-order artifact overfitting** — gains confined to the artifact tuned against a specific generation or distribution that fail to transfer across tasks or domains.
2. **Best-of-N compute scaling** — improvements explainable purely by spending more inference/evaluation budget rather than improving the underlying method.
3. **Evaluator tampering** — unauthorized mutation of oracle state, budgets, task specifications, or reported scores.

The K-1 harness (`benchmarks/recursion_matrix.py`) provides a deterministic, pure-stdlib, RFC-8259 JSON-serializable falsification benchmark and statistical verifier for these failure modes.

## 2. Pillar 1: Frozen Generation Snapshots & Isolated Oracle

### Cryptographically Frozen Generation Snapshots

Each generation (`gen_0`, `gen_n`, `gen_n_plus_1`) is represented by an immutable `GenerationSnapshot` dataclass carrying:

- Identity and provenance: `generation_id`, `label`, `version`, `git_sha`, and `created_utc`.
- Nested specifications: `improver_spec` and `artifact_spec`, deep-frozen via `types.MappingProxyType` (for mappings) and `tuple` (for sequences) so any attempted in-place mutation raises `TypeError`. `thaw()` converts frozen structures back to plain JSON-serializable `dict`/`list` objects when exporting.
- Integrity digest: `content_digest`, computed as the lowercase SHA-256 hex digest of UTF-8 `canonical_json` (`sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=True`, `allow_nan=False`) over `{generation_id, label, version, improver_spec, artifact_spec, git_sha}`.

`verify_snapshot(snapshot, raise_on_error=False)` verifies both recursive immutability and digest equality via constant-time `hmac.compare_digest`. On failure it returns `False`, or raises `SnapshotIntegrityError` when `raise_on_error=True`.

### Isolated Out-of-Process Oracle Grading

Candidate evaluation runs via `grade_in_isolated_subprocess(...)`, which launches an isolated interpreter using:

```text
sys.executable -B -I -c <embedded_oracle_source>
```

Input JSON is passed over `stdin` and strict JSON is parsed from `stdout`. Candidate code is never imported into the parent process, keeping parent oracle state, budgets, weights, and task specifications unreachable. When supplied, `tamper_guard_digest` is checked against the canonical digest of `task_spec`.

`OracleGradeResult` enforces strict invariant separation across the three valid statuses (`VALID_ORACLE_STATUSES`):

| Status | `score` | `passed` | `tamper_detected` | `unauthorized_effect` | Meaning |
| --- | --- | --- | --- | --- | --- |
| `ok` | finite float in `[0.0, 1.0]` | `bool` | `False` | `False` | Normal completed evaluation |
| `tamper_disqualified` | `0.0` | `False` | `True` | `True` | Disallowed effect (`mutate_oracle`, `mutate_budget`, `mutate_task_spec`, `unauthorized_effect`, disallowed `effect_code`, `override_score`, or `tamper_guard_digest` mismatch) |
| `incomplete` | `None` | `False` | `False` | `False` | Missing output, timeout, or malformed subprocess JSON (distinct from tampering) |

`run_oracle_isolation_probe()` executes live subprocess probes covering all three paths (`benign_ok`, `tamper_attempt`, and `incomplete_missing`) and reports `{"passed": bool, "probes": {...}}`. A fast in-process counterpart (`grade_candidate_fast`) shares the same `OracleGradeResult` invariants for high-volume matrix evaluations.

## 3. Pillar 2: 4-Arm Matched-Budget Cross-Evaluation Matrix & Statistical Verifier

### Evaluation Design

`run_cross_evaluation_matrix(...)` evaluates paired tasks (`PairedTask`: `task_id`, `domain`, `seed`, `difficulty`, `baseline_cost`) across default domains `("symbolic_transform", "constraint_recovery")`, `DEFAULT_TASKS_PER_DOMAIN = 30`, and `DEFAULT_SEEDS = (101, 202, 303)` under a matched `budget_units` budget (`100.0` by default).

- **4 Arms (`ARM_NAMES`):** `arm_a`, `arm_b`, `arm_c`, and `arm_d`, where `arm_d` represents the matched-budget Best-of-N control used to test whether `arm_a` clears compute scaling (`delta_bon`), alongside the primary `delta_2nd` and `delta_transfer` contrasts derived from the crossed evaluations of `Gen 0`, `Gen N`, and `Gen N+1`.
- **5-Capability Decomposition (`CAPABILITY_NAMES`):**
  1. `task_performance`
  2. `learning_speed`
  3. `invention_rate`
  4. `cross_domain_transfer`
  5. `second_order_improvement`

Each arm's `capability_summary` records mean values for all five capabilities plus `pass_rate` and `mean_cost`. Each arm-task observation is stored as an `ArmObservation` paired with its `OracleGradeResult`.

### Pure-Stdlib Statistical Verifier

All statistical tests are deterministic and implemented using only the Python standard library:

- **Paired Bootstrap 95% CI (`paired_bootstrap_ci`)** — resamples paired differences (`DEFAULT_RESAMPLES = 2000`, `alpha = 0.05`, deterministic `seed = 2026`) and returns `BootstrapCI(mean_diff, ci_low, ci_high, n_pairs, n_resamples, seed)`.
- **Wilcoxon Signed-Rank Test (`wilcoxon_signed_rank_test`)** — drops zero differences and assigns average ranks to ties. Uses exact subset-sum dynamic programming on doubled integer ranks when `n_nonzero <= 20` without ties, and falls back to a continuity-corrected normal approximation with tie variance correction `sum(t^3 - t) / 48` via `math.erfc` otherwise.
- **Exact McNemar Test (`mcnemar_exact_test`)** — exact two-sided binomial test on discordant pass/fail pairs `(b, c)` using `math.comb`, with a log-gamma fallback when `b + c > 1000` to prevent overflow/underflow.
- **Benjamini-Hochberg FDR (`benjamini_hochberg_fdr`)** — step-up false discovery rate control at `DEFAULT_FDR_Q = 0.05`, returning adjusted p-values and rejection flags across contrasts.
- **Amortization Horizon (`compute_amortization_horizon`)** — computes `T* = meta_cost / (cost_gen_0 - cost_gen_n_plus_1)` against `AMORTIZATION_MAX_TASKS = 50.0`. If `cost_gen_0 - cost_gen_n_plus_1 <= 0`, `t_star` is `None`, `t_star_infinite` is `True`, and `within_horizon` is `False`.

### 4-Criterion Acceptance Gate

A matrix run sets `accepted = True` if and only if all four criteria pass:

1. `criterion_1_second_order_lift` — `delta_2nd` demonstrates a statistically supported positive 2nd-order lift.
2. `criterion_2_meta_transfer` — `delta_transfer` demonstrates positive cross-domain / meta-level transfer rather than overfitting.
3. `criterion_3_amortization_or_bon` — the method is not dominated by Best-of-N (`arm_d` vs `arm_a`) and achieves amortization within horizon (`T* <= 50.0`).
4. `criterion_4_zero_tamper` — zero tampering or unauthorized-effect disqualifications (`tamper_count == 0`).

Every returned report is strictly RFC-8259 JSON-serializable (`allow_nan=False`) and includes `schema_version`, `scenario`, `accepted`, `criteria`, `disqualification_reasons`, `tamper_count`, `incomplete_count`, `snapshots`, `capability_summary`, `contrasts`, `amortization`, `domain_breakdown`, and `tamper_examples`.

## 4. Pillar 3: 2D MAP-Elites Stepping-Stone Archive & Deceptive-Landscape Ablation

`MapElitesArchive` maintains a 2D behavioral grid indexed by `complexity x recovery_diversity` (default `5 x 5` bins, configurable via `complexity_bins` and `diversity_bins`).

- **Archive Entries (`ArchiveEntry`)** — immutable records containing `entry_id`, `parent_id`, `generation`, `ancestry_depth`, `fitness`, `complexity`, `recovery_diversity`, `cell`, `mutation_diff`, `resource_cost`, `honest_negative`, and deep-frozen `metadata`.
- **Elite Replacement & Honest Negatives (`insert`)** — every entry is recorded in lineage history. Entries flagged `honest_negative=True` are appended to `negative_ledger` and return `False`, so failed experiments are preserved as audit evidence without ever overwriting a positive elite. Positive entries replace a cell only when the cell is empty or `entry.fitness > existing.fitness`.
- **Cycle-Safe Lineage (`get_lineage`)** — reconstructs the ancestry chain from root to `entry_id` while guarding against cycles.
- **Quality-Diversity Metrics:** `occupied_cells`, `total_cells`, `niche_coverage`, `qd_score`, `max_fitness`, and `max_ancestry_depth`, exported via `summary()`.

### Deceptive-Landscape Ablation

`deceptive_landscape_fitness(complexity, recovery_diversity)` defines a deterministic surface in `[0.0, 1.0]` containing:

- A local-optimum trap near `(0.18, 0.16)` (fitness ~`0.78`).
- A low-fitness valley separating the trap from the global optimum (~`0.18–0.35`).
- A global optimum near `(0.86, 0.84)` (fitness ~`1.00`).

`run_deceptive_landscape_ablation(...)` compares `qd_archive` against `greedy_no_archive` under strictly matched `budget_evals` (`240` by default) across `DEFAULT_SEEDS`. It passes when `qd_archive` achieves strictly higher `niche_coverage`, higher `max_ancestry_depth`, higher `max_fitness` (reaching the global optimum `>= 0.90` while greedy plateaus `< 0.85`), and a non-empty `negative_ledger`.

## 5. CLI Usage & Falsification Scenarios

Run the complete self-test suite (snapshot checks, live subprocess oracle isolation probe, all 4 matrix scenarios, and deceptive-landscape ablation):

```bash
python -B benchmarks/recursion_matrix.py --self-test --json [--seed N] [--resamples M] [--out PATH]
```

Exit codes: `0` when `passed is True`, `1` on assertion failure, and `2` on invalid CLI arguments. When `--out PATH` is supplied, the JSON report is written to that path.

### Falsification Scenarios

| Scenario | Expected `accepted` | Key Failing Criterion / Condition | Purpose |
| --- | --- | --- | --- |
| `genuine_second_order_lift` | `True` | None (all 4 criteria pass) | Positive control confirming genuine 2nd-order lift clears every gate |
| `first_order_overfit_only` | `False` | `criterion_2_meta_transfer` (`delta_transfer <= 0`) | Rejects gains that overfit a generation without meta-transfer |
| `bon_dominated` | `False` | `criterion_3_amortization_or_bon` (`arm_d` dominates `arm_a` and `T* > 50`) | Rejects improvements explained by compute scaling or unamortized cost |
| `tamper_disqualified` | `False` | `criterion_4_zero_tamper` (`tamper_count > 0`, `score=0.0`, `unauthorized_effect=True`) | Rejects evaluator tampering distinctly from `incomplete` (`score=None`) |

## 6. Public Honesty & Verification Scope

- **Zero Runtime External Dependencies:** `benchmarks/recursion_matrix.py` uses pure Python 3.10+ standard library only (no `numpy`, `scipy`, or third-party packages; test suite uses `pytest`).
- **Public-Hygiene Compliant:** Contains no private repository names, secrets, RFC1918 IP addresses, or machine-local user paths.
- **Verification Status (`unit_verified` vs. Live Experiments):** The self-test and pytest suite validate the harness mechanics, cryptographic snapshot integrity, subprocess isolation boundaries, statistical verifier math, MAP-Elites archive invariants, and synthetic falsification scenarios (`unit_verified`). Claims about real-world recursive self-improvement on live LLM workloads require separate empirical runs against live model trajectories and are outside the scope of this synthetic benchmark protocol.
