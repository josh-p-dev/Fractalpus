# Epic H-3 — Canonical Tuple AST Retrieval & Pre-Registered Live Trial Protocol

> **Honesty Ladder Status:** **`UNIT_VERIFIED`** in this checkout (pre-registered verdict: **`INCONCLUSIVE`**; the `32` live matched `gemini-helium-low` evaluations, frozen manifest, and blind grader `h3_grader.py` are external run artifacts not committed to git).
>
> **Tracking:** Epic `#467` · Ticket `#482` · Parent Mega-Epic H `#355` (do not close `#355` until all H-family verdicts are reconciled).
>
> **Lineage:** [Epic H-1 (`docs/mechanism_index_h1.md`, `#357`)](../mechanism_index_h1.md) → Epic H-2 (`#395`, verdict: **`NEGATIVE`**) → **Epic H-3 (`#467`)**.

---

## 1. Epic H-3 Context & Lineage

Epic H-3 (`#467`) is the third controlled experiment under Mega-Epic H (`#355`). It directly addresses the empirical failure modes observed in Epic H-2 (`#395`), where deterministic retrieval leakage protection succeeded while live end-to-end Pass@1 collapsed across every arm.

### 1.1 Summary of Epic H-2 (`#395`) Pre-Registered Verdict

- **Verdict:** **`NEGATIVE`**
- **Integrity & Controls:**
  - `tamper_audit_ok = true`
  - `9/9` file digests verified against `experiment_manifest.sha256`
  - `max_lexical_overlap_obfuscated = 0.0`
  - Model held constant across arms: `gemini-helium-low`
- **Deterministic Retrieval Outcome:**
  - `B1 delta_leak = 0.80` vs `C1 / C2 / C3 / ensemble delta_leak = 0.00` (structural retrieval prevented domain-lexical leakage as designed).
- **Live End-to-End Pass@1 Outcome:**
  - `0/20` obfuscated tasks across all arms
  - `0/10` plain tasks across all arms
  - Exact McNemar `p = 1.0`

### 1.2 Forensic Root Causes Driving H-3

Three concrete root causes from H-2 motivated the H-3 protocol redesign:

1. **Retrieval-Card Dict-vs-Tuple DSL Schema-Copying Trap:**
   In H-2, `c3_instructions` inside retrieval cards were serialized as dicts, whereas `grade_dsl()` required canonical `[opcode, [args...]]` tuples. Models copied the dict shape verbatim from the retrieved cards, producing `arm_b0 = 20/20` valid DSL formatting versus `0/20` for `B1` and `C_ens`.
2. **Zero Raw `MethodDraft` Compilation Pass Rate:**
   Raw `MethodDraft` outputs achieved `0/20` compilation pass rate under `StaticMethodCompiler` gating, preventing candidate mechanisms from ever reaching live execution evaluation.
3. **Over-Reliance on `C2` Typed Contract Hints & Uncalibrated Task Difficulty:**
   Prompt packets leaned on pre-labeled `C2` typed contract hints, and task difficulty was not calibrated before manifest freeze (missing a pre-freeze `B0` pass-rate gate in `[0.25, 0.65]`).

---

## 2. Canonical Tuple AST Retrieval Schema Overview

H-3 eliminates schema mismatch and hint leakage while preserving all safety and compiler invariants:

### 2.1 Canonical Tuple AST Signature

Retrieval entries are indexed and surfaced by a domain-agnostic, renaming-invariant canonical tuple AST signature:

```text
(op_kind, arity, shape_tuple, invariant_tags)
```

- **`op_kind`:** Normalized operation family identifier (independent of domain noun/verb naming).
- **`arity`:** Exact operand count for the operation.
- **`shape_tuple`:** Canonical structural shape tuple describing input/output wiring.
- **`invariant_tags`:** Domain-neutral invariant labels preserved across structural renaming.

### 2.2 Removal of `C2` Pre-Labeled Hints

- All `C2` pre-labeled typed contract hints are **removed** from retrieval prompt packets.
- Only canonical tuple AST signatures and canonical `[opcode, [args...]]` micro-DSL tuples are surfaced to the `C3_AST` arm.

### 2.3 Canonical Micro-DSL Tuple Preservation

All DSL instructions in both retrieval cards and graded outputs must strictly use canonical `[opcode, [args...]]` tuples drawn from the **12 whitelisted opcodes**:

`LOAD`, `ADD`, `SUB`, `CMP_LE`, `CMP_EQ`, `CMP_GT`, `GUARD`, `SET`, `PUSH`, `POP`, `EMIT`, `HALT`

Dict-serialized instruction representations are prohibited in retrieval packets to eliminate the H-2 schema-copying trap.

### 2.4 Continued `StaticMethodCompiler` Invariants

Every candidate `MethodDraft` remains gated by `StaticMethodCompiler` with full invariant enforcement:

- Anti-smuggling checks (no forbidden side-channel or unapproved constructs)
- Dangling reference detection
- Capability envelope enforcement
- Cycle detection
- `source_policy == "full-required"`
- `exact_primitive` lens
- `lifecycle_state == "active"`
- Split-authority enforcement: `author_id != activator_id`

---

## 3. Pre-Registered Experimental Protocol

### 3.1 Task Pool Structure

- **Total tasks:** `24` obfuscated cross-domain structural recombination tasks:
  - **`8` calibration pilot tasks** (used exclusively for the pre-freeze `B0` difficulty gate)
  - **`16` main paired-trial tasks** (frozen prior to live trial execution)
- **Lexical isolation:** `lexical_overlap_obfuscated == 0.0`
- **Hint policy:** Zero `C2` hints in prompt packets
- **Dual-component output contract:** Each task requires both `instructions` (canonical `[opcode, [args...]]` tuples) and `method_draft` (compilable by `StaticMethodCompiler`).
- **Evaluation traces:** Visible development traces plus hidden holdout edge-case traces.

### 3.2 Pre-Freeze `B0` Calibration Pilot Gate

Before freezing the main trial manifest, the `B0` baseline arm must execute on the `8`-task calibration pilot and achieve a pass rate strictly within:

```text
0.25 <= pass_rate(B0_pilot) <= 0.65
```

If `B0_pilot` falls outside `[0.25, 0.65]`, task difficulty must be adjusted and re-piloted prior to freezing the main manifest.

### 3.3 Manifest SHA-256 Freeze Discipline

- Freeze the main trial task pool and configuration into `experiment_manifest.json` and record its SHA-256 digest in `experiment_manifest.sha256`.
- Before scoring or publishing any verdict, verify `experiment_manifest.json` against `experiment_manifest.sha256`.
- **Tamper rule:** Any digest mismatch sets `tamper_detected = true` and **blocks** issuing a `MEASURED_BENEFIT` or `NEGATIVE` verdict.

### 3.4 Paired Live Trial Design

- **Sample size:** `n >= 16` paired obfuscated tasks (main pool).
- **Arms:**
  - **`B0`:** Baseline (no retrieval).
  - **`C3_AST + StaticMethodCompiler`:** Canonical tuple AST retrieval with full `StaticMethodCompiler` gating.
- **Controlled variables:**
  - Matched model: `gemini-helium-low`
  - Matched turn budgets and token budgets across both arms
  - Identical grader, visible traces, and hidden holdout edge-case traces

### 3.5 Exact Statistical Analysis

- **Exact two-sided McNemar's test:** Computed via exact binomial sum (`math.comb`) over the discordant pairs `(b, c)` where `b` = tasks passed by `C3_AST` only and `c` = tasks passed by `B0` only.
- **Bootstrap 95% confidence interval:** `10,000`-resample seeded bootstrap over paired task outcomes for:
  ```text
  delta = pass_rate(C3_AST) - pass_rate(B0)
  ```

### 3.6 Pre-Registered Verdict Rule

| Verdict | Pre-Registered Condition |
| :--- | :--- |
| **`MEASURED_BENEFIT`** | `tamper_detected == false`, `B0` pilot within `[0.25, 0.65]`, `delta > 0`, exact two-sided McNemar `p < 0.05`, and 10,000-resample bootstrap 95% CI lower bound `> 0`. |
| **`NEGATIVE`** | `tamper_detected == false`, `B0` pilot within `[0.25, 0.65]`, and either `delta <= 0` or exact two-sided McNemar `p >= 0.05` (with valid live execution receipts and non-degenerate variance). |
| **`INCONCLUSIVE`** | `tamper_detected == true`, pilot gate failed/missing, incomplete paired runs (`n < 16`), or degenerate zero-variance outcome (task-level floor/ceiling or infrastructure failure). |

---

## 4. Results

> **Honesty Ladder:** **`UNIT_VERIFIED`** in this checkout — `32` live matched `gemini-helium-low` evaluations (`16` paired tasks across `B0` and `C3_AST`) were scored by `h3_grader.py` (exit `0`, `tamper_detected = false`), with the frozen manifest, grader, and live trial receipts held as external run artifacts not committed to git. Pre-registered verdict: **`INCONCLUSIVE`**.

### 4.1 Pre-Freeze 3-Round Calibration Pilot (`n = 8`, Gate `[0.25, 0.65]`)

| Round | Task Pass (`B0`) | DSL Pass | Compiler Pass | Gate Status | Notes |
| :--- | :---: | :---: | :---: | :---: | :--- |
| Round 1 | `0/8` (`0.0%`) | `8/8` | `0/8` | FAIL (below `0.25`) | Every task failed `StaticMethodCompiler` with `["CAPABILITY_ENVELOPE", "DANGLING_REFERENCE"]`. |
| Round 2 | `8/8` (`100.0%`) | `8/8` | `8/8` | FAIL (above `0.65`) | Too easy; saturated at ceiling. |
| **Round 3** | **`2/8` (`25.0%`)** | **`2/8`** | **`8/8`** | **PASS** (lower bound `0.25`) | Passed `H3T07`, `H3T10`; all 6 failures were `hidden_emitted_mismatch` (`H3T01`, `H3T04`, `H3T13`, `H3T16`, `H3T18`, `H3T20`). |

Calibrated Round 3 task-pool statistics:

- `total_tasks = 24` (`pilot_count = 8`, `main_count = 16`)
- `pilot_mean_instr_len = 11.875`, `main_mean_instr_len = 12.5` (`diff = 0.625`)
- `min_instr_len = 11`, `max_instr_len = 14`
- `visible_hidden_overlap_count = 0`
- `reference_dsl_pass_count = 24/24`, `reference_compiler_pass_count = 24/24`, `reference_task_pass_count = 24/24`
- `calibrated_r3_tasks_sha256`: `71df5ba7e63e73bfa391df84e97444f0a510b2d1d2ad511bcc99a7d6f6fe6bd2`

### 4.2 Frozen Manifest Integrity & Leakage Audit

| Metric | Value |
| :--- | :--- |
| `experiment_manifest.json` SHA-256 | `307a88af1353d0ea15f2eb546669cb59496e4c963005185bc2042d099f51c2fd` |
| Manifest SHA-256 Verified | `true` (`status = "ok"`) |
| `tamper_detected` | `false` |
| `max_lexical_overlap_obfuscated` | `0.0` (`lexical_overlap_ok = true`) |
| `c2_hint_keys_found` | `0` (`TypedContractSchema` hits: `0`, `zero_c2_ok = true`) |
| `dict_instructions` | `0` |
| `b0_pilot_pass_rate` | `0.25` (within `[0.25, 0.65]`) |

### 4.3 Main Paired Live Trial Summary (`n = 16`)

| Arm | Model | Tasks (`n`) | Task Pass@1 (Visible + Holdout) | DSL Pass Rate | Raw `MethodDraft` Compile Rate | Failure Breakdown |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `B0` (Baseline) | `gemini-helium-low` | `16` | `0/16` (`0.0%`) | `0/16` (`0.0%`) | `16/16` (`100.0%`) | `1` visible + `15` hidden `emitted_mismatch`; `0` parse/compiler/exec errors |
| `C3_AST + StaticMethodCompiler` | `gemini-helium-low` | `16` | `0/16` (`0.0%`) | `0/16` (`0.0%`) | `16/16` (`100.0%`) | `2` visible (`H3T09`, `H3T12`) + `14` hidden `emitted_mismatch`; `0` parse/compiler/exec errors |

### 4.4 Paired Hypothesis Test & Verdict

| Field | Value |
| :--- | :--- |
| Generated (UTC) | `2026-12-20T12:11:02Z` |
| Discordant Pairs `(b, c)` | `b = 0`, `c = 0` (`n_disc = 0`) |
| `delta = pass_rate(C3_AST) - pass_rate(B0)` | `0.0` |
| Exact Two-Sided McNemar `p` | `1.0` |
| 10,000-Resample Seeded Bootstrap 95% CI (seed `20261220`) | `[0.0, 0.0]` |
| **Pre-Registered Verdict** | **`INCONCLUSIVE`** |
| **Honesty Ladder** | **`LIVE_VERIFIED`** |

### 4.5 Per-Task Breakdown (`n = 16` Paired Tasks)

| Task | `B0` DSL | `B0` Comp | `B0` Task | `B0` Failure Reason | `C3_AST` DSL | `C3_AST` Comp | `C3_AST` Task | `C3_AST` Failure Reason |
| :--- | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :--- |
| `H3T02` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(12, 7)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(12, 7)` |
| `H3T03` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(12, 18, 2)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(12, 18, 2)` |
| `H3T05` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(11, 0)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(11, 0)` |
| `H3T06` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(9, -1, 15):exp=('REJECT',)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(9, -1, 15):exp=('REJECT',)` |
| `H3T08` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(10, 5)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(10, 5)` |
| `H3T09` | `false` | `true` | `false` | `visible_emitted_mismatch:got=(3, 6):exp=('REJECT',)` | `false` | `true` | `false` | `visible_emitted_mismatch:got=(7, 8):exp=(7, 10)` |
| `H3T11` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(7, 0):exp=('REJECT',)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(7, 8):exp=(7, 1)` |
| `H3T12` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(8, -8):exp=('REJECT',)` | `false` | `true` | `false` | `visible_emitted_mismatch:got=(16, -16):exp=('REJECT',)` |
| `H3T14` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(10, 7)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(10, 7)` |
| `H3T15` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(10, 8, 13):exp=('REJECT',)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(10, 8, 13)` |
| `H3T17` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(5, 9)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(5, 9)` |
| `H3T19` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(6, 44, 2):exp=('REJECT',)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(6, 44, 6):exp=(6, 44, 2)` |
| `H3T21` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(10, 0)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(10, 0)` |
| `H3T22` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(9, 3):exp=('REJECT',)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(9, 3):exp=('REJECT',)` |
| `H3T23` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=('REJECT',):exp=(5, 7, 3)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(6, 11, 7):exp=(6, 11, 9)` |
| `H3T24` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(11, 0):exp=('REJECT',)` | `false` | `true` | `false` | `hidden_emitted_mismatch:got=(11, 0):exp=('REJECT',)` |

### 4.6 Honest Forensic Analysis

- **Infrastructure & compiler gating succeeded:** Both arms achieved `16/16` (`100.0%`) `StaticMethodCompiler` pass rate with zero parse, compiler, or execution errors — fully resolving the H-2 dict-vs-tuple schema-copying trap and `0/20` raw `MethodDraft` compilation collapse.
- **Task-level floor effect (zero variance):** Both arms achieved `0/16` (`0.0%`) end-to-end Pass@1 due to unseen boundary/reject hidden traces (`15/16` `B0` and `14/16` `C3_AST` `hidden_emitted_mismatch`; `1/16` `B0` and `2/16` `C3_AST` `visible_emitted_mismatch`). Under the pre-registered verdict rule, a `0/16` vs `0/16` task-level floor with zero variance (`delta = 0.0`, McNemar `p = 1.0`, bootstrap 95% CI `[0.0, 0.0]`) is recorded as **`INCONCLUSIVE`** because degenerate zero-variance paired outcomes cannot distinguish `C3_AST` from `B0` (no claim of benefit or refutation is justified).
- **Structural coverage gap (documented without post-hoc retuning):** `MechanismIndex` indexed only the 5 canonical library mechanisms (2–3 slot arity), whereas the calibrated compositional tasks were 11–14 instruction programs (5–6 obfuscated input slots). This is a genuine retrieval coverage mismatch observed after freeze; no post-hoc retuning or re-scoring was performed.
- **Grader integrity spot-check:** Manual spot-checks on `H3T02`, `H3T03`, `H3T09`, and `H3T19` confirmed no silent grader bug.

### 4.7 Honesty Ladder Receipts

- **`UNIT_VERIFIED`:** `pytest -q tests/test_mechanism_index_h1.py tests/test_mechanism_index_h3.py` (`66 passed`, exit `0`); `python -B benchmarks/mechanism_index_h1.py --self-test --json` (`ok=true`, exit `0`).
- **External Live Trial Receipts (not committed to git):** `32` live matched `gemini-helium-low` evaluations (`16` paired tasks across `B0` and `C3_AST`), blind-graded via `h3_grader.py` (exit `0`), `tamper_detected = false`, spot-checked across `4` tasks (`H3T02`, `H3T03`, `H3T09`, `H3T19`). The frozen manifest, `h3_grader.py`, and live trial receipts are external run artifacts not committed to this repository, so this checkout's repo-local Honesty Ladder status is **`UNIT_VERIFIED`**.
- **Statistical Verdict:** **`INCONCLUSIVE`** (`delta = 0.0`, McNemar `p = 1.0`, bootstrap 95% CI `[0.0, 0.0]`).

---

## 5. Verification Gate

Public hygiene verification is required before merging this protocol document:

```bash
python -B scripts/check_public_hygiene.py
```

Expected result: exit code `0` (repo-relative paths only, zero machine-local paths/usernames, zero secrets).
