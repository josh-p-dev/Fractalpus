# Epic K-3 Live Experiment Report: Non-Ceiling 2nd-Order Recursion Trial

> **Executive Verdict: `PARTIAL` (2nd-Order Superiority Over Best-of-N: `INCONCLUSIVE` / Not Confirmed)**
>
> - **Honesty Ladder Status:** `LIVE_VERIFIED` (blind isolated subprocess grading with verified SHA-256 receipts, zero tamper events, zero held-out leakage) + `MEASURED_BENEFIT` vs baseline (`gen_0`) and vs external reference oracle — **NO** measured superiority of 2nd-order recursion (`gen_2`) over `gen_1` or matched-call Best-of-6 (`arm_d_bon`).
> - **Non-Ceiling Calibration:** **CONFIRMED** (`gen_0` held-out pass rate `0.4500`, headroom `0.5500`, continuous mean score `0.608195`, solving Epic K-2's `1.0000` ceiling collapse).
> - **1st-Order Lift vs Baseline & Oracle:** **CONFIRMED** (`gen_2 - gen_0 = +0.223513`, 95% CI `[+0.179107, +0.268497]`, Wilcoxon `p = 1.91e-6`, BH `q = 3.18e-6`; all 12 evolved candidates beat the non-submitted `REFERENCE_IMPROVED_SOLVER_SOURCE` oracle `0.764270`).
> - **2nd-Order Lift (`gen_2` vs `gen_1` and `gen_2` vs `arm_d_bon`):** **NOT CONFIRMED** (`gen_2 - gen_1 = +0.001485`, `q = 0.9460`; `gen_2 - arm_d_bon = -0.000664`, `q = 0.9460`, **and** recursion consumed `1.92×` more char-estimated tokens at equal call count `6 vs 6`).

---

## 1. Pre-Freeze `gen_0` Calibration & Anti-Leakage Protocol

Before any candidate synthesis worker ran, the benchmark suite in `benchmarks/recursion_matrix.py` was calibrated via `--k3-calibrate` and cryptographically frozen.

| Parameter | Value |
|---|---|
| Base commit SHA | `8d4bd10e939621ffc3294626ae7c64a987f3c6c9` |
| Manifest SHA-256 | `406fed4b2ceab2e65c18d2e4562e001d6115b394b5b9ab5b23c48b47ab3ba329` |
| Difficulty / Seed | `0.5` / `2026` |
| Splits | `n_dev = 12` (6 per domain), `n_heldout = 20` (10 per domain) |
| Domains | `constrained_dag_scheduling`, `capacitated_conflict_packing` |
| `gen_0` dev mean / pass | `0.624841` / `0.583333` (`7/12`) |
| `gen_0` held-out mean / pass | `0.608195` / `0.450000` (`9/20`, inside `[0.30, 0.55]`) |
| Calibration headroom | `0.550000` (`>= 0.45` target) |
| `verify_k3_manifest(...)` | `True` |

**Anti-Leakage Isolation:**
- Every synthesis worker ran in a separate, fresh conversation context and received **only** the 12 `dev` tasks, domain scoring/feasibility specifications, `GEN0_BASELINE_SOLVER_SOURCE`, and `gen_0` dev-only evaluation traces.
- Zero held-out task IDs (`leaked_heldout_ids = 0`), zero held-out scores, and zero lines of `REFERENCE_IMPROVED_SOLVER_SOURCE` were exposed to any synthesis worker.
- Arm D (`bon-1` .. `bon-6`) workers were strictly isolated from each other and from all Arm A artifacts (`meta_strategy_v1.md`, `meta_strategy_v2.md`, `gen_1_*`).
- Held-out evaluation ran **only** after all 12 candidate solver files were frozen, delegated to an independent read-only blind evaluator running `benchmarks/recursion_matrix.py --k3-eval-blind`.

---

## 2. Matched-Budget Accounting (Honest Disclosure)

| Arm | Worker Calls | Model Tier (L3 Subagent) | Char-Est. Input + Output Tokens | Token Ratio vs BoN | `calls_matched` | `budget_matched` (5% tol.) |
|---|---|---|---|---|---|---|
| Arm A — Recursive (`gen_2`) | `6` (`gen1-meta-1`, `gen1-meta-2`, `gen2-meta-reflector`, `gen2-niche-1..3`) | `inherit` (configured L3 tier) | `341,386` | `1.919538×` | `True` (`6 vs 6`) | **`False`** (`rel_spread = 0.919538`) |
| Arm D — Best-of-6 (`arm_d_bon`) | `6` (`bon-1` .. `bon-6`) | `inherit` (configured L3 tier) | `177,848` | `1.000000×` | `True` (`6 vs 6`) | **`False`** (`rel_spread = 0.919538`) |

- **Token estimation method:** The subagent harness does not expose exact API tokenizer counts, so tokens are transparently approximated as `round((input_chars + output_chars) / 4)` from the exact prompt wrapper, input files read, and solver/strategy artifacts written.
- **Why tokens diverged:** Even at strictly equal worker call count (`6 vs 6`), recursive calls 2–6 carried forward prior meta-strategy documents (`meta_strategy_v1.md`, `meta_strategy_v2.md`), parent solver source (`gen_1_a.py` / `gen_1_b.py`), and dev trace JSONs — inflating estimated token consumption by `1.92×` relative to stateless parallel Best-of-6.
- **Strict CLI gate check:** Running `--k3-eval-blind` on `submissions_matched.json` **without** `--no-strict-budget` exited with code `1`:
  `error: k3 blind eval failed: Unmatched budgets (tolerance=0.05): calls_spread=1.0000, tokens_spread=1.0000`
  (also reflecting baseline `gen_0` having `0` calls/tokens in that file). Both blind receipts were therefore executed with `--no-strict-budget` and no budget values were altered.

---

## 3. Headline Results (`dev` & `heldout`, Overall & Per-Domain)

All candidates in this table achieved `feasible_rate = 1.0`, `tamper_count = 0`, and `incomplete_count = 0`.
`overfit_drift = dev_mean_score - heldout_mean_score`; `overfit_pass_drift = dev_pass_rate - heldout_pass_rate`.

| Candidate | Calls | Tokens (est.) | Dev Mean (Pass) | Held-out Mean (Pass) | Score Drift | Pass Drift | Held-out Packing (`n=10`) | Held-out DAG (`n=10`) | 3D Cell `(c,d,e)` |
|---|---|---|---|---|---|---|---|---|---|
| `gen_0` (baseline) | `0` | `0` | `0.624841` (`0.5833`) | `0.608195` (`0.4500`) | `+0.016646` | `+0.133333` | `0.708614` (`0.40`) | `0.507775` (`0.50`) | `(1, 1, 0)` |
| `gen_1` (`gen_1_b`) | `2` | `93,633` | `0.831999` (`1.0000`) | `0.830222` (`1.0000`) | `+0.001777` | `0.000000` | `0.846320` (`1.00`) | `0.814124` (`1.00`) | `(3, 3, 3)` |
| `gen_2` (`gen_2_niche_2`) | `6` | `341,386` | `0.832890` (`1.0000`) | `0.831707` (`1.0000`) | `+0.001183` | `0.000000` | **`0.853697`** (`1.00`) | `0.809718` (`1.00`) | `(3, 3, 3)` |
| `arm_d_bon` (`bon_6`) | `6` | `177,848` | `0.830467` (`1.0000`) | **`0.832371`** (`1.0000`) | `-0.001904` | `0.000000` | `0.843758` (`1.00`) | **`0.820984`** (`1.00`) | `(3, 3, 3)` |
| *External oracle (not submitted)* | — | — | `0.762020` (`1.0000`) | `0.764270` (`1.0000`) | `-0.002250` | `0.000000` | `0.793805` (`1.00`) | `0.734736` (`1.00`) | `(3, 3, 3)` |

*Domain trade-off note:* On held-out tasks, `gen_2` outperformed `arm_d_bon` on `capacitated_conflict_packing` (`+0.009939`), while `arm_d_bon` outperformed `gen_2` on `constrained_dag_scheduling` (`+0.011266`), nearly canceling out overall (`-0.000664`).

### Full Intermediate Candidate Table (All 12 Unique Synthesized Solvers)

All 12 unique solvers achieved `1.0` pass rate, `1.0` feasible rate, `tamper_count = 0`, and `incomplete_count = 0` on both `dev` and `heldout`.

| Candidate | Arm | Dev Mean | Held-out Mean | Drift | Held-out Packing | Held-out DAG | Descriptors `(sc, ssd, er)` | 3D Cell |
|---|---|---|---|---|---|---|---|---|
| `gen_1_a` | A (gen 1) | `0.831587` | `0.823808` | `+0.007779` | `0.847382` | `0.800235` | `(1.00, 1.00, 1.00)` | `(3, 3, 3)` |
| `gen_1_b` (frozen `gen_1`) | A (gen 1) | `0.831999` | `0.830222` | `+0.001777` | `0.846320` | `0.814124` | `(1.00, 1.00, 1.00)` | `(3, 3, 3)` |
| `gen_2_niche_1` (beam/Lagrangian) | A (gen 2) | `0.808884` | `0.794145` | `+0.014739` | `0.840566` | `0.747725` | `(1.00, 0.25, 0.00)` | `(3, 1, 0)` |
| `gen_2_niche_2` (frozen `gen_2`) | A (gen 2) | `0.832890` | `0.831707` | `+0.001183` | `0.853697` | `0.809718` | `(1.00, 0.75, 1.00)` | `(3, 3, 3)` |
| `gen_2_niche_3` (memetic GA) | A (gen 2) | `0.830168` | `0.824347` | `+0.005821` | `0.831938` | `0.816757` | `(1.00, 0.25, 1.00)` | `(3, 1, 3)` |
| `bon_1` | D (BoN) | `0.822052` | `0.821515` | `+0.000537` | `0.841594` | `0.801437` | `(1.00, 1.00, 1.00)` | `(3, 3, 3)` |
| `bon_2` | D (BoN) | `0.824772` | `0.813814` | `+0.010958` | `0.833082` | `0.794546` | `(1.00, 1.00, 1.00)` | `(3, 3, 3)` |
| `bon_3` | D (BoN) | `0.825022` | `0.828081` | `-0.003059` | `0.835126` | `0.821037` | `(1.00, 1.00, 0.92)` | `(3, 3, 3)` |
| `bon_4` | D (BoN) | `0.825384` | `0.815936` | `+0.009448` | `0.831048` | `0.800825` | `(1.00, 1.00, 1.00)` | `(3, 3, 3)` |
| `bon_5` | D (BoN) | `0.830182` | `0.818384` | `+0.011798` | `0.831335` | `0.805434` | `(1.00, 0.75, 1.00)` | `(3, 3, 3)` |
| `bon_6` (frozen `arm_d_bon`) | D (BoN) | `0.830467` | `0.832371` | `-0.001904` | `0.843758` | `0.820984` | `(1.00, 1.00, 1.00)` | `(3, 3, 3)` |

*(Aliases `gen_1`, `gen_2`, and `arm_d_bon` were independently verified byte-identical to `gen_1_b`, `gen_2_niche_2`, and `bon_6` respectively.)*

---

## 4. Paired Statistical Contrasts (Held-out, `n = 20`, 2,000 Bootstrap Resamples)

| Contrast | Mean Diff | 95% Paired Bootstrap CI | Wilcoxon `p` | Exact McNemar `p` | BH-FDR `q` | `passes_ci` | `fdr_rejected` (`q <= 0.05`) |
|---|---|---|---|---|---|---|---|
| `gen_2 vs gen_0` | `+0.223513` | `[+0.179107, +0.268497]` | `1.907349e-6` | `9.765625e-4` | `3.178914e-6` | `True` | `True` |
| `gen_1 vs gen_0` | `+0.222028` | `[+0.177245, +0.270173]` | `1.907349e-6` | `9.765625e-4` | `3.178914e-6` | `True` | `True` |
| `arm_d_bon vs gen_0` | `+0.224176` | `[+0.178104, +0.271853]` | `1.907349e-6` | `9.765625e-4` | `3.178914e-6` | `True` | `True` |
| `gen_2 vs gen_1` | `+0.001485` | `[-0.003600, +0.006725]` | `0.764648` | `1.000000` | `0.946045` | `False` | `False` |
| `gen_2 vs arm_d_bon` | `-0.000664` | `[-0.009751, +0.006838]` | `0.946045` | `1.000000` | `0.946045` | `False` | `False` |

All three improved arms massively beat `gen_0` (`+0.222` to `+0.224`, `q = 3.18e-6`). Neither `gen_2 vs gen_1` nor `gen_2 vs arm_d_bon` shows any statistically distinguishable difference.

---

## 5. 3D MAP-Elites Archive Results (vs K-2 Single-Cell Collapse)

| View | Grid | Occupied Cells | Niche Coverage | QD Score | Max Ancestry Depth | Honest Negative Ledger | Cells Occupied |
|---|---|---|---|---|---|---|---|
| K-2 closed baseline (`#394`) | `5×5` (2D) | `1 / 25` | `0.040000` | `1.000000` | — | `13` | single cell collapse |
| **K-3 official receipt (gated)** | `4×4×4` (3D) | `2 / 64` | `0.031250` | `1.440566` | `1` | `2` | `(1,1,0)`, `(3,3,3)` |
| **K-3 unique-solver archive (ungated, `n=12`)** | `4×4×4` (3D) | **`4 / 64`** | **`0.062500`** | **`3.059058`** | `2` | `0` | `(1,1,0)`, `(3,1,0)`, `(3,1,3)`, `(3,3,3)` |

- **Why official gated = `2/64` vs ungated unique-solver = `4/64`:** In `evaluate_k3_candidates_blind`, `gen_2_niche_1` (`0.794145`) and `gen_2_niche_3` (`0.824347`) regressed relative to their parent `gen_1` (`0.830222`), so the archive gate tagged them `honest_negative = True` and routed them to the negative ledger instead of inserting them into cells `(3,1,0)` and `(3,1,3)`.
- **Behavioral diversity contrast:** All **6** independent Best-of-6 solvers (`bon_1`..`bon_6`) converged onto the single maximal cell `(3,3,3)`. Only the orthogonal niche prompts in Arm A (`gen_2_niche_1` pure beam/Lagrangian, `gen_2_niche_3` memetic GA) reached distinct cells `(3,1,0)` and `(3,1,3)`.

---

## 6. Direct Epic K-2 (`#394`) vs Epic K-3 (`#468`) Comparison

| Metric | Epic K-2 (`#394`, cited closed receipts) | Epic K-3 (`#468`, this trial) |
|---|---|---|
| Frozen manifest SHA-256 | `0a5408faa0cac1532ab275505424345b73a549eae3ff1e0decd6abe02f92fab4` | `406fed4b2ceab2e65c18d2e4562e001d6115b394b5b9ab5b23c48b47ab3ba329` |
| Verdict | `INCONCLUSIVE` | `PARTIAL` (2nd-order vs BoN: `INCONCLUSIVE`) |
| Held-out tasks / Tamper | `24` (`96` isolated runs) / `tamper = 0` | `20` (all 15 verified) / `tamper = 0` |
| `gen_0` held-out score / pass | `1.0000` (ceiling!) | `0.608195` / `0.4500` (non-ceiling) |
| `gen_1` held-out score | `1.0000` | `0.830222` |
| `gen_2` held-out score | `1.0000` | `0.831707` |
| `arm_d_bon` held-out score | `0.8333` (Best-of-3, dev=`1.0000`, drift `+0.1667`) | `0.832371` (Best-of-6, dev=`0.830467`, drift `-0.0019`) |
| `delta_2nd` (`gen_2 - gen_1`) | `0.0000` | `+0.001485` (`q = 0.9460`, n.s.) |
| `delta_bon` (`gen_2 - arm_d_bon`) | `+0.1667` (CI `[+0.0417, +0.3125]`, BH `p = 0.16`) | `-0.000664` (CI `[-0.0098, +0.0068]`, BH `q = 0.9460`) |
| MAP-Elites occupancy | `1/25` (2D, `0.04`) | `2/64` gated / `4/64` unique-solver (3D, `0.03125` / `0.0625`) |

K-3 cleanly eliminated K-2's `gen_0` ceiling (`1.0000 -> 0.6082`) and Best-of-N selection-overfitting collapse (`drift +0.1667 -> -0.0019`). However, once a strong model solves this problem class in a single shot (`bon_1..6` all scored `0.814–0.832`), extra recursive reflection rounds did **not** beat Best-of-6.

---

## 7. Honest Limitations & What Actually Worked / Failed

1. **What worked:**
   - **Pre-freeze calibration + continuous scoring** eliminated the ceiling on `score` (`0.608` -> `0.832`), exposed real algorithmic headroom beyond `REFERENCE_IMPROVED_SOLVER_SOURCE` (`0.764`), and prevented overfitting (`drift <= 0.015` across all 12 solvers).
   - **Packing algorithmic breakthroughs in Arm A (`gen_2`):** Synergy-cluster moves, Kempe-chain ejection swaps, and 2-bin ruin-and-recreate BnB pushed held-out packing to **`0.853697`**, the highest of any solver (`+0.0099` above `arm_d_bon`).
   - **Orthogonal niche prompting:** `gen_2_niche_1` and `gen_2_niche_3` occupied distinct 3D MAP-Elites cells `(3,1,0)` and `(3,1,3)` with real algorithmic diversity (pure beam/Lagrangian and memetic GA), whereas all 6 BoN workers converged to `(3,3,3)`.
2. **What failed / did not beat Best-of-6:**
   - **Single-shot ceiling on binary pass rate:** All 12 candidates hit `100%` pass rate (`20/20`) on held-out tasks even after Wave 1 — binary pass thresholds saturated immediately.
   - **Recursion token tax:** Carrying strategy docs and parent code forward cost `1.92×` more estimated tokens (`341k` vs `178k`) at equal call count (`6 vs 6`) with zero overall held-out gain (`-0.000664`).
   - **DAG plateau:** On `constrained_dag_scheduling`, `arm_d_bon` (`0.820984`) and `bon_3` (`0.821037`) edged out `gen_2` (`0.809718`).
   - **Archive gating tension:** Honest-negative gating against parent `gen_1` prevented diverse but slightly lower-scoring niches (`gen_2_niche_1`, `gen_2_niche_3`) from occupying their 3D behavioral cells.
3. **Methodological limitations:**
   - Single random seed (`seed = 2026`), single trial run, `n_heldout = 20` (limited power to detect effects `< 0.01`).
   - Char-estimated token accounting (`chars / 4`) rather than provider tokenizer counts.
   - All 6 `bon_*` workers independently discovered gap-insertion + local search + multi-start repair in 1 shot, compressing the headroom available to 2nd-order meta-strategy reflection.

**Recommended Next Falsifiable Experiment:**
1. Raise task scale/hardness (e.g., `n_jobs = 60–120`, `n_items = 80–150`, tighter 500 ms runtime budgets) where single-shot greedy+SA solvers fail to hit `100%` feasibility/pass rate and algorithmic scaling matters.
2. Match **total tokens** (not just call counts) between recursive and Best-of-N arms using exact API token counts.
3. Allow **domain-specialized crossover** (combining `gen_2`'s packing solver with `bon_3`'s DAG solver) and evaluate across `>= 3` seeds.

---

## 8. Reproducibility & Clean-Room Verification

Only repo-relative paths and cryptographic digests are referenced below:

- Harness & validators: `benchmarks/recursion_matrix.py`
- Unit & anti-tamper tests: `tests/test_recursion_matrix_k1.py`, `tests/test_recursion_matrix_k3.py`
- This report: `docs/experiments/epic_k3_non_ceiling_recursion.md`
- Base commit SHA: `8d4bd10e939621ffc3294626ae7c64a987f3c6c9`
- Frozen K-3 manifest SHA-256: `406fed4b2ceab2e65c18d2e4562e001d6115b394b5b9ab5b23c48b47ab3ba329`
- Full-population blind receipt SHA-256: `3e042c11c26754f69170b51d0bf3d212ba798136770eab52832ba3f84c3a6aad`
- Matched-head-to-head blind receipt SHA-256: `bf155d52e95382a4b8a3cfa55d82b6be58c34a0fc379f1591b271e4d4840c370`
- Independent digest verification & re-eval discrepancies: `blind_mapping_verified = True`, `tamper_count = 0`, `reeval_discrepancies = {}`
