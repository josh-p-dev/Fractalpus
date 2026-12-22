# Research Report: Addendum III — The Grand Experiment (`#1397`, Epic `#1227`)

- **Issue:** `#1397` (Epic `#1227`)
- **Branch:** `research/grand-experiment-1397`
- **Compared Snapshots:** `v2.12.0` (`962a6a2`) vs. `HEAD` (`b7c7446`)
- **Report Author:** `grand_exp_report_l3` (Mode A L3, delegated Wave II inspection to `research` subagent `7401f244-2bab-4605-96cd-d2202de43571`)
- **Generated:** `2026-12-22T03:25:06Z`

---

## 1. Executive Verdict & Curve Classification

**Verdict: `INCONCLUSIVE`**

An equal-budget empirical benchmark comparing `v2.12.0` (`962a6a2`) against `HEAD` (`b7c7446`) **cannot yet be classified as accelerating, plateauing, or regressing** because the expected empirical results artifact is **absent**:

- `C:\Users\filiu\.gemini\antigravity\brain\f73e0a2e-d40a-4366-a474-bb0af88c0222\scratch\grand_exp_results.json` — **does not exist** (`Test-Path` returned `False`; `read_file` returned file not found).
- No fabricated metrics are reported.

What **is** verified from git and source inspection is a large structural expansion in deterministic verification, recall, and gating infrastructure between `962a6a2` and `b7c7446`:

- **`git diff --stat 962a6a2..b7c7446`:** `61 files changed, 11406 insertions(+), 23 deletions(-)`
- Recent commits on `HEAD`:
  - `b7c7446` `test(ci): guard against bare scripts imports under PYTHONPATH='' (#1390) (#1393)`
  - `ac1c230` `chore(prompts): compact redundant CI-enforced rules (#1368) (#1389)`
  - `d6ca8f0` `feat(graveyard-recall): add read-only Phase-1 scout brief injector (#1374) (#1387)`
  - `6700ac5` `feat(holdout-gate): wire frontier_holdout_pack as hard auto-revert promotion gate (#1369) (#1379)`
  - `748061e` `feat(rotation): durable handoff ACK, interruption recovery & descendant smoke guard (#1377) (#1385)`

### Wave II Modules Inspected (`962a6a2..b7c7446`)

| Module | Lines (total / non-empty) | Purpose | Key Verified Mechanisms |
| :--- | :---: | :--- | :--- |
| `scripts/ci_failure_triage.py` | 391 / 340 | Deterministic CI failure classifier & sniper-brief generator | Priority-ordered regex classification (`FAILURE_CLASSES` `:19-27`, `_CLASSIFICATION_RULES` `:30-97`, `classify_failure` `:243-283`); unique `file:line` anchor extraction (`:139-163`); JSON flattening (`:112-136`); `fractalpus bus launch-sniper` command with up to 3 `--sniper-file` flags (`:203-240`). |
| `scripts/graveyard_recall.py` | 585 / 514 | Pure read-only `.ops/graveyard.jsonl` & Astra scar recall helper | In-memory materialization of `supersede`/`quarantine` events without mutating disk (`:188-209`); status classification into `("verified", "active")` vs `("stale", reason)` (`:303-335`); budget-bounded `<graveyard_recall>` XML (`DEFAULT_MAX_ITEMS = 10`, `DEFAULT_MAX_CHARS = 2400`) with `[cite: ...]` anchors (`:20-21`, `:423-495`). |
| `fractalpus/holdout_gate.py` | 175 / 148 | Read-only frontier holdout promotion gate with auto-revert receipts | Strips `expected_behavior`, `counterexample`, `scoring_criteria` (`FORBIDDEN_LEAK_FIELDS` `:14-20`, `sanitize_tasks_for_candidate` `:51-60`); validates finite scores, SHA-256 integrity (`holdout_sha256_mismatch`), regression delta, and Pass-1 Astra status (`:122-153`); enforces `allowed=True` iff `action=="allow"` (`:80-86`). |
| `scripts/prompt_retirement_audit.py` | 600 / 517 | Read-only audit of `AGENTS.md`, `rules/AGENTS.md`, and `pcp/**/*.md` rules | Strips comments and AST docstrings from `tests/test_*.py` so only executable lines count as evidence (`:262-308`); non-overlapping longest-term-first span matching (`:348-368`); ranks `test (3) > hook (2) > manifest (1)` (`:30-31`, `:391-414`); refuses to overwrite discovered prompt files via `--output` (`:575-584`). |
| `scripts/scar_to_bench_compiler.py` | 332 / 287 | Pure-stdlib compiler from scar packs to AST-validated pytest stubs | Blocks reading/writing `frontier_holdout_pack.json` (`:18`, `:28-41`, `:96-97`, `:229-232`); filters by status/severity (`:121-151`); emits `@pytest.mark.skip`-decorated stubs validated via `ast.parse` (`:177-192`); defaults to `dry_run=True` (`:223`, `:311`). |

---

## 2. Methodology & Equal-Budget Protocol

To discriminate cleanly between **real compounding capability gains** and **harness bloat / unit-test-only artifacts**, The Grand Experiment specifies:

1. **Frozen Snapshots:** Compare two immutable git SHAs—baseline `v2.12.0` (`962a6a2`) and candidate `HEAD` (`b7c7446`)—with zero mid-run edits.
2. **Equal-Budget Execution:** Both arms receive identical model tier routing, wall-clock/step budgets, and tool permissions so delta scores cannot be attributed to extra compute.
3. **Unseen Holdout Task Design:** Tasks are drawn from a sanitized holdout pack (`benchmarks/frontier_holdout_pack.json`), stripping `expected_behavior`, `counterexample`, and `scoring_criteria` via `sanitize_tasks_for_candidate` (`fractalpus/holdout_gate.py:51-60`) to prevent answer leakage.
4. **Read-Only Independent Scoring:** Scoring runs out-of-band against the frozen SHA-256-verified pack (`compute_holdout_sha256` at `fractalpus/holdout_gate.py:28-35`), producing a deterministic `HoldoutGateReceipt` (`:63-103`).
5. **Why Cheapest Honest Discriminating Experiment:** Instead of extrapolating from `+11,406` LOC or green unit tests, a single paired equal-budget run on unseen tasks directly falsifies whether Wave II modules move end-to-end outcomes enough to pay for their maintenance and prompt/context overhead.

---

## 3. Receipts vs. Deductions vs. Rival Hypotheses

### Observed Receipts
- `git diff --stat 962a6a2..b7c7446` returned `61 files changed, 11406 insertions(+), 23 deletions(-)`.
- `C:\Users\filiu\.gemini\antigravity\brain\f73e0a2e-d40a-4366-a474-bb0af88c0222\scratch\grand_exp_results.json` does **not** exist (`Test-Path` = `False`).
- `scripts/grand_experiment_1397.py` and `tests/test_grand_experiment_1397.py` do **not** exist in `D:\Fractalpus-ops\worktrees\council-grand-exp-1397` (`Test-Path` = `False` for both).
- Related prior-art files **do** exist in the worktree: `docs/experiments/wave19_grand_experiment_power.md` (70 non-empty lines) and `tests/test_w19_grand_experiment.py` (278 non-empty lines).
- All 5 Wave II modules exist with accompanying unit tests (`tests/test_ci_failure_triage.py`, `tests/test_graveyard_recall.py`, `tests/test_holdout_promotion_gate.py`, `tests/test_prompt_retirement_audit.py`, `tests/test_scar_to_bench_compiler.py`) and explicit safety/leakage guards cited above.

### Deductions
- **Structural readiness is high, empirical verdict is missing.** The repository has the read-only gating, recall, triage, audit, and scar-compilation primitives required to *run* a safe equal-budget evaluation (`holdout_gate.py` enforces non-leakage and SHA-256 integrity), but the `#1397` runner and results file have not yet been executed/landed in this worktree.
- Because `unit_verified != live_verified`, the `+11,406` insertions cannot be cited as evidence of an **accelerating** capability curve.

### Rival Hypotheses (To Be Separated by the Paired Run)
1. **H1 — Genuine Capability Expansion:** Wave II modules (`graveyard_recall`, `ci_failure_triage`, `holdout_gate`) reduce repeated mistakes, shorten CI triage cycles, and improve pass rate per equal budget on unseen tasks.
2. **H2 — Unit-Test-Only / Scaffolding Artifact:** Most of the `+11,406` LOC passes isolated deterministic tests (and AST-skipped stubs in `scar_to_bench_compiler.py:177-192`) without moving real end-to-end task completion rates or latency.
3. **H3 — Harness Overhead / Regression:** Extra hooks, recall XML injection (up to `2400` chars per `graveyard_recall.py:21`), and stricter promotion gates add context/latency overhead that slows or slightly regresses equal-budget throughput relative to `v2.12.0`.

---

## 4. Promising Dead Ends / Hypotheses for Future Recombination

### Dead End 1: Treating Diff Volume (`+11,406` LOC) & Green Unit Tests as Curve Evidence
- **Failure Signature:** Declaring `HEAD` (`b7c7446`) "accelerating" over `v2.12.0` (`962a6a2`) from `git diff --stat` line counts and unit test presence without a paired equal-budget holdout run.
- **Boundary Conditions:** Occurs whenever `grand_exp_results.json` is absent or only unit tests (`tests/test_*.py`) are executed.
- **Falsifying Receipt:** `Test-Path "C:\Users\filiu\.gemini\antigravity\brain\f73e0a2e-d40a-4366-a474-bb0af88c0222\scratch\grand_exp_results.json"` returned `False` (`2026-12-22T03:25:06Z`).
- **`valid_from`:** `2026-12-22T03:25:06Z` | **`superseded_by`:** `null` (will be superseded once real `grand_exp_results.json` is produced and verified).

### Dead End 2: Assuming `#1397` Runner Scripts Exist at Canonical Paths
- **Failure Signature:** Documentation or CI commands referencing `scripts/grand_experiment_1397.py` and `tests/test_grand_experiment_1397.py` as already committed on `research/grand-experiment-1397`.
- **Boundary Conditions:** Worktree `D:\Fractalpus-ops\worktrees\council-grand-exp-1397` checked out at `b7c7446`.
- **Falsifying Receipt:** `Test-Path "scripts\grand_experiment_1397.py"` returned `False`; `Test-Path "tests\test_grand_experiment_1397.py"` returned `False` (`2026-12-22T03:25:06Z`).
- **`valid_from`:** `2026-12-22T03:25:06Z` | **`superseded_by`:** `null`.

---

## 5. Reproducibility

The following commands are **NOT yet runnable** in `D:\Fractalpus-ops\worktrees\council-grand-exp-1397` at `b7c7446` because neither file exists in the worktree (verified via `Test-Path`):

- `python scripts/grand_experiment_1397.py` — **missing (`scripts/grand_experiment_1397.py` not found)**
- `pytest tests/test_grand_experiment_1397.py` — **missing (`tests/test_grand_experiment_1397.py` not found)**

To inspect the existing related Wave 19 experiment harness and the Wave II module tests that **do** exist in this worktree:

```bash
git diff --stat 962a6a2..b7c7446
pytest tests/test_ci_failure_triage.py tests/test_graveyard_recall.py tests/test_holdout_promotion_gate.py tests/test_prompt_retirement_audit.py tests/test_scar_to_bench_compiler.py tests/test_w19_grand_experiment.py
```

Once `scripts/grand_experiment_1397.py` and `tests/test_grand_experiment_1397.py` are implemented and run to produce `grand_exp_results.json`, this report's verdict (`INCONCLUSIVE`) should be updated with the measured equal-budget receipts.
