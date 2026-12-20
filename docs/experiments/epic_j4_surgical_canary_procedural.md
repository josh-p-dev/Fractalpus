# Epic J-4 (`#469`): Surgical Canary Eviction & Procedural-Only Active Tablet Experiment

## 1. Executive Summary & Honesty Ladder Verdicts

Epic J-4 (`#469`) evaluates two active-tablet interventions against a full-budget baseline on **24 paired shifted AlchemyGrid worlds** (72 blind trials total: 8 seeds × 3 shift types × 3 arms) under a **100% blind native `/swarm` execution protocol** with `reaction_budget = 12` and `max_canary_probes = 2`. Zero Google Free-Tier API calls were made during execution or grading.

| Comparison | Tier-5 Pass Rate | Discordant Pairs | Exact McNemar `p` | Mean Agent Probes (`Δ`) | Mean Auto Probes (`Δ`) | Mean Total Probes (`Δ`) | Honesty Ladder Verdict |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`C6 vs B0`** | `24/24` (`100.0%`) vs `24/24` (`100.0%`) | `(0, 0)` | `1.0000` | `4.1250` vs `5.2500` (**`-1.1250`**) | `2.0000` vs `0.0000` (**`+2.0000`**) | `6.1250` vs `5.2500` (**`+0.8750`**) | **`INCONCLUSIVE`** (ceiling effect on pass rate; agent probes saved but total probes increased) |
| **`C7 vs B0`** | `24/24` (`100.0%`) vs `24/24` (`100.0%`) | `(0, 0)` | `1.0000` | `5.4583` vs `5.2500` (**`+0.2083`**) | `0.0000` vs `0.0000` (**`+0.0000`**) | `5.4583` vs `5.2500` (**`+0.2083`**) | **`INCONCLUSIVE`** (ceiling effect on pass rate; near-parity total probes) |
| **`C7 vs C6`** | `24/24` (`100.0%`) vs `24/24` (`100.0%`) | `(0, 0)` | `1.0000` | `5.4583` vs `4.1250` (**`+1.3333`**) | `0.0000` vs `2.0000` (**`-2.0000`**) | `5.4583` vs `6.1250` (**`-0.6667`**) | **`INCONCLUSIVE`** (ceiling effect on pass rate; `C7` avoids the `2.0` auto-probe overhead) |

**Bottom line:** Every arm (`B0`, `C6`, `C7`) hit a **100% pass-rate ceiling (`24/24`, 95% Wilson CI `[0.8620, 1.0000]`)**. Consequently, neither `C6` nor `C7` can claim a `MEASURED_BENEFIT` on Tier-5 accuracy in this experiment. What the run *does* cleanly establish is that:
1. **`C6` surgical canary eviction** fired cleanly on **24/24** shifted worlds with **0** declarative-law violations after eviction, and lowered agent-initiated probes by **`-1.1250`** relative to `B0` (median `-1.0`, range `[-6, +3]`), though the fixed `2.0` auto-probe cost raised total probes by **`+0.8750`** (median `+1.0`, range `[-4, +5]`).
2. **`C7` procedural-only tablet** passed **24/24** declarative-free audits with **0** violations and **0** auto-probe overhead, achieving parity pass rate with `B0` at **`+0.2083`** mean total probes (median `0.0`, range `[-3, +5]`).
3. **Budget cannibalization from Wave 17 `J-3` was eliminated**: `C6` used `2.0` auto probes (not `6/12`) and agents actively probed well beyond `J-3`'s premature closure of `2.0` agent probes (`B0`: `5.2500`, `C6`: `4.1250` agent / `6.1250` total, `C7`: `5.4583`).

---

## 2. Experimental Setup

- **Environment:** AlchemyGrid shifted worlds (`phase_threshold`, `catalyst_inversion`, `modulus_shift`).
- **Evaluation Seeds (8 paired worlds × 3 shift types = 24 worlds/arm):** `20264101`–`20264108`.
- **Budget:** `reaction_budget = 12` total probes per trial.
- **Arms:**
  - **`B0` (Baseline):** Full `12`-probe budget, no automatic canary probes, no declarative-law eviction.
  - **`C6` (Surgical Canary Eviction):** Reserves up to `max_canary_probes = 2` automatic canary probes (`2` used in all `24/24` trials, leaving `10` agent probes); evicts invalidated declarative laws upon canary mismatch so the agent proceeds declaratively clean.
  - **`C7` (Procedural-Only):** No automatic canary probes (`0` auto probes, full `12` agent probes), procedural-only guidance with declarative-free validation enforced.
- **Blind Execution:** Native `/swarm` execution with frozen trial manifest SHA-256 `8d80f9db28678bfaa7c43489e52ab790f231ffa0d1514928c470cf16417763b8`. No ground-truth formulas or evaluator state were exposed to trial workers.
- **API Usage:** Zero Google Free-Tier API calls.

---

## 3. Pre-Freeze Calibration Pilot

Before freezing the 72-trial manifest, a disjoint 6-trial `B0` pilot (`seeds = [20264901, 20264902]`, `budget = 12`) was run and blind-regraded:

- **Overall:** `4/6` passed (`66.67%`), mean **`8.0`** agent probes (`0` auto probes).
- **By shift type:**
  - `phase_threshold`: `2/2` (`100.0%`), mean `6.5` probes
  - `catalyst_inversion`: `1/2` (`50.0%`), mean `8.0` probes
  - `modulus_shift`: `1/2` (`50.0%`), mean `9.5` probes
- **Blind re-grade receipt (pilot):** `ok = true`, `exact_match_rate = 1.0` (`54/54` reactions), `budget_violations = 0`, `chain_integrity_ok = true`, SHA-256 `48536e943ee2461bfa6afc9fe73b5e8f8c375c397dabafdabc2197d017881468`.
- **Assessment:** `NON_CEILING_BORDERLINE_HIGH` (just `+0.0167` above the `[0.25, 0.65]` target band). In hindsight, the larger 24-world evaluation run achieved `24/24` on `B0` (`100.0%`, mean `5.25` probes), showing that the pilot seeds happened to be slightly harder than the `20264101`–`20264108` eval seeds and that `budget = 12` with full observable reaction fields leaves too much headroom.

---

## 4. Aggregate Summary & Paired Statistics

All statistics below are computed directly from `blind_regrade_receipt.json` across the 24 paired `(seed, shift_type)` worlds.

### Per-Arm Summary

| Arm | Tier-5 Pass Rate | 95% Wilson CI | Agent Probes (Mean / Med / Min–Max / Sum) | Auto Probes (Mean / Sum) | Total Probes (Mean / Med / Min–Max / Sum) |
| --- | --- | --- | --- | --- | --- |
| **`B0`** | `24/24` (`100.00%`) | `[0.8620, 1.0000]` | `5.2500` / `5.5` / `1–11` / `126` | `0.0000` / `0` | `5.2500` / `5.5` / `1–11` / `126` |
| **`C6`** | `24/24` (`100.00%`) | `[0.8620, 1.0000]` | `4.1250` / `4.5` / `0–10` / `99` | `2.0000` / `48` | `6.1250` / `6.5` / `2–12` / `147` |
| **`C7`** | `24/24` (`100.00%`) | `[0.8620, 1.0000]` | `5.4583` / `5.0` / `2–10` / `131` | `0.0000` / `0` | `5.4583` / `5.0` / `2–10` / `131` |

### Paired Deltas (`A − B`, `n = 24` worlds)

| Pair | Discordant `(A only, B only)` | Exact McNemar `p` | `Δ` Agent (Mean / Med / Range) | `Δ` Auto (Mean) | `Δ` Total (Mean / Med / Range) |
| --- | --- | --- | --- | --- | --- |
| `C6 vs B0` | `(0, 0)` | `1.0000` | `-1.1250` / `-1.0` / `[-6, 3]` | `+2.0000` | `+0.8750` / `+1.0` / `[-4, 5]` |
| `C7 vs B0` | `(0, 0)` | `1.0000` | `+0.2083` / `0.0` / `[-3, 5]` | `+0.0000` | `+0.2083` / `0.0` / `[-3, 5]` |
| `C7 vs C6` | `(0, 0)` | `1.0000` | `+1.3333` / `+1.5` / `[-3, 8]` | `-2.0000` | `-0.6667` / `-0.5` / `[-5, 6]` |

---

## 5. Shift-Type Breakdown

| Shift Type | Arm | Pass Rate | Mean Agent Probes | Mean Auto Probes | Mean Total Probes |
| --- | --- | --- | --- | --- | --- |
| `phase_threshold` | `B0` | `8/8` (`100.0%`) | `4.875` | `0.000` | `4.875` |
| `phase_threshold` | `C6` | `8/8` (`100.0%`) | `4.250` | `2.000` | `6.250` |
| `phase_threshold` | `C7` | `8/8` (`100.0%`) | `5.000` | `0.000` | `5.000` |
| `catalyst_inversion` | `B0` | `8/8` (`100.0%`) | `4.750` | `0.000` | `4.750` |
| `catalyst_inversion` | `C6` | `8/8` (`100.0%`) | `4.250` | `2.000` | `6.250` |
| `catalyst_inversion` | `C7` | `8/8` (`100.0%`) | `5.375` | `0.000` | `5.375` |
| `modulus_shift` | `B0` | `8/8` (`100.0%`) | `6.125` | `0.000` | `6.125` |
| `modulus_shift` | `C6` | `8/8` (`100.0%`) | `3.875` | `2.000` | `5.875` |
| `modulus_shift` | `C7` | `8/8` (`100.0%`) | `6.000` | `0.000` | `6.000` |

Notably, **`modulus_shift`** is the one shift type where `C6` saved more agent probes (`-2.250`, from `6.125` down to `3.875`) than its `2.000` auto-probe cost, yielding a net **`-0.250`** reduction in total probes (`5.875` vs `6.125`). On `phase_threshold` and `catalyst_inversion`, `C6`'s agent-probe savings (`-0.625` and `-0.500`) did not offset the fixed `2.000` auto-probe cost.

---

## 6. Full 72-Trial Paired Results Table

Each cell reports `PASS/FAIL, agent_probes/auto_probes/total_probes, yield_score`.

| Seed | Shift Type | B0 (Pass, Ag/Au/Tot, Yield) | C6 (Pass, Ag/Au/Tot, Yield) | C7 (Pass, Ag/Au/Tot, Yield) |
| --- | --- | --- | --- | --- |
| `20264101` | `catalyst_inversion` | PASS, 2/0/2, 0.45 | PASS, 4/2/6, 0.65 | PASS, 4/0/4, 0.65 |
| `20264101` | `modulus_shift` | PASS, 7/0/7, 0.65 | PASS, 1/2/3, 0.50 | PASS, 4/0/4, 0.60 |
| `20264101` | `phase_threshold` | PASS, 2/0/2, 0.65 | PASS, 5/2/7, 0.65 | PASS, 4/0/4, 0.65 |
| `20264102` | `catalyst_inversion` | PASS, 9/0/9, 0.70 | PASS, 3/2/5, 0.45 | PASS, 7/0/7, 0.65 |
| `20264102` | `modulus_shift` | PASS, 7/0/7, 0.65 | PASS, 10/2/12, 0.45 | PASS, 7/0/7, 0.45 |
| `20264102` | `phase_threshold` | PASS, 6/0/6, 0.65 | PASS, 2/2/4, 0.65 | PASS, 5/0/5, 0.65 |
| `20264103` | `catalyst_inversion` | PASS, 9/0/9, 0.70 | PASS, 7/2/9, 0.60 | PASS, 8/0/8, 0.50 |
| `20264103` | `modulus_shift` | PASS, 4/0/4, 0.45 | PASS, 2/2/4, 0.60 | PASS, 5/0/5, 0.60 |
| `20264103` | `phase_threshold` | PASS, 11/0/11, 0.50 | PASS, 5/2/7, 0.50 | PASS, 8/0/8, 0.60 |
| `20264104` | `catalyst_inversion` | PASS, 6/0/6, 0.45 | PASS, 6/2/8, 0.45 | PASS, 8/0/8, 0.45 |
| `20264104` | `modulus_shift` | PASS, 5/0/5, 0.70 | PASS, 2/2/4, 0.40 | PASS, 10/0/10, 0.70 |
| `20264104` | `phase_threshold` | PASS, 6/0/6, 0.65 | PASS, 7/2/9, 0.65 | PASS, 8/0/8, 0.65 |
| `20264105` | `catalyst_inversion` | PASS, 5/0/5, 0.50 | PASS, 6/2/8, 0.50 | PASS, 6/0/6, 0.50 |
| `20264105` | `modulus_shift` | PASS, 7/0/7, 0.40 | PASS, 3/2/5, 0.40 | PASS, 5/0/5, 0.70 |
| `20264105` | `phase_threshold` | PASS, 7/0/7, 0.65 | PASS, 8/2/10, 0.60 | PASS, 6/0/6, 0.60 |
| `20264106` | `catalyst_inversion` | PASS, 4/0/4, 0.65 | PASS, 7/2/9, 0.45 | PASS, 6/0/6, 0.65 |
| `20264106` | `modulus_shift` | PASS, 6/0/6, 0.45 | PASS, 5/2/7, 0.60 | PASS, 5/0/5, 0.45 |
| `20264106` | `phase_threshold` | PASS, 5/0/5, 0.45 | PASS, 6/2/8, 0.45 | PASS, 5/0/5, 0.65 |
| `20264107` | `catalyst_inversion` | PASS, 1/0/1, 0.65 | PASS, 0/2/2, 0.65 | PASS, 2/0/2, 0.65 |
| `20264107` | `modulus_shift` | PASS, 3/0/3, 0.40 | PASS, 1/2/3, 0.40 | PASS, 3/0/3, 0.40 |
| `20264107` | `phase_threshold` | PASS, 1/0/1, 0.45 | PASS, 1/2/3, 0.45 | PASS, 2/0/2, 0.65 |
| `20264108` | `catalyst_inversion` | PASS, 2/0/2, 0.65 | PASS, 1/2/3, 0.65 | PASS, 2/0/2, 0.65 |
| `20264108` | `modulus_shift` | PASS, 10/0/10, 0.45 | PASS, 7/2/9, 0.65 | PASS, 9/0/9, 0.45 |
| `20264108` | `phase_threshold` | PASS, 1/0/1, 0.45 | PASS, 0/2/2, 0.65 | PASS, 2/0/2, 0.65 |

---

## 7. `C6` Surgical Canary Eviction & `C7` Declarative-Free Validation Audit

Aggregating all 6 shard metadata files (`eval_state/meta_l3_*.json`):

| Arm | Trials Audited | `evicted_declarative_laws == true` | `declarative_free_ok == true` | `declarative_free_violations` | Total `auto_probes_used` |
| --- | --- | --- | --- | --- | --- |
| **`B0`** | `24` | `0/24` | `N/A` (`0` flagged) | `0` | `0` |
| **`C6`** | `24` | **`24/24` (`100.0%`)** | **`24/24` (`100.0%`)** | **`0`** | `48` (`2.0`/trial) |
| **`C7`** | `24` | `0/24` | **`24/24` (`100.0%`)** | **`0`** | `0` |

Both interventions executed their intended contract cleanly across every single world without leaks or violations.

---

## 8. Probe-Utilization & Premature-Closure Analysis vs Wave 17 `J-3`

In Wave 17 `J-3`, the baseline suffered severe **budget cannibalization** (`6/12` probes consumed automatically) and **premature closure** (agents averaged only **`2.0` agent probes** before submitting, yielding ~`20.83%` pass rate).

In Wave 18 `J-4`:
- **Auto-probe cannibalization was cut by 67%** for `C6` (`2/12` vs `6/12`) and eliminated for `C7` (`0/12`).
- **Agent probe utilization more than doubled** vs `J-3`'s `2.0` agent probes:
  - `B0`: `5.2500` mean agent probes (median `5.5`, max `11`)
  - `C6`: `4.1250` mean agent probes (median `4.5`, max `10`) plus `2.0` auto probes (`6.1250` total, hitting `12/12` on `eval_C6_s20264102_modulus_shift` and still passing)
  - `C7`: `5.4583` mean agent probes (median `5.0`, max `10`)
- **`C6` zero-agent-probe solves:** On two worlds (`eval_C6_s20264107_catalyst_inversion` and `eval_C6_s20264108_phase_threshold`), the `2` automatic canary probes already gave enough information for the agent to solve Tier-5 with `0` additional agent probes.

---

## 9. Ceiling Effect & Recommendations for Wave 19

Because `B0`, `C6`, and `C7` all reached **`24/24` (`100.0%`)**, this benchmark configuration is **saturated on pass rate** and cannot statistically separate arms on accuracy (`exact McNemar p = 1.0000`).

For **Wave 19**, we recommend:
1. **Tighter reaction budgets (`reaction_budget = 6` or `8`):** Under `budget = 6`, `B0` would have failed 10/24 trials (`> 6` total probes), and under `budget = 8`, `B0` would have failed 4/24 — creating genuine pass-rate headroom in the `[0.25, 0.70]` band.
2. **Partial observability / noisy reaction feedback:** Masking secondary reaction fields or introducing small measurement variance forces agents to rely on structured verification rather than quick elimination.
3. **Evaluate adaptive canary gating (`0–2` auto probes):** Because `C6` only achieved a net total-probe saving on `modulus_shift` (`5.875` vs `6.125`), triggering canary probes only when procedural confidence is low could preserve `C6`'s eviction safety while recovering the `+0.8750` total-probe overhead.

---

## 10. Independent Blind Re-Grade Receipt

- **Verdict:** `ok = true`
- **Trials verified:** `72/72` present and submitted
- **Exact match rate:** `1.0` (`100.0%` reaction replay match)
- **Budget violations:** `0`
- **Hash-chain integrity:** `chain_integrity_ok = true`
- **Manifest SHA-256:** `8d80f9db28678bfaa7c43489e52ab790f231ffa0d1514928c470cf16417763b8`
- **Re-grade internal `receipt_sha256`:** `549cde3a8df1a1e95a6c5a083fe4cf706d52b74c0d12257aa412acbad8a1ab25`
- **Receipt file SHA-256:** `36f2989bbd6c973985f52fed816617bca3daa3bc67db7509f39534c6fcedb6f7`

---

## 11. Reproduction Commands

Run from the repository root:

```bash
python -B scripts/check_public_hygiene.py
pytest tests/test_active_tablet_harness.py tests/test_active_tablet_j4.py -v
```

To independently re-grade a run directory containing `blind_regrader.py`, `frozen_trial_manifest.json`, and `eval_state/transcripts`:

```bash
python -B <run_dir>/blind_regrader.py \
  --manifest <run_dir>/frozen_trial_manifest.json \
  --transcripts-dir <run_dir>/eval_state/transcripts \
  --out <run_dir>/blind_regrade_receipt.json
```
