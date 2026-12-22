# Research Report: Addendum III — The Grand Experiment (`#1397`, Epic `#1227`)

- **Issue:** `#1397` (Epic `#1227`)
- **Branch:** `research/grand-experiment-1397`
- **Compared Snapshots:** Gen N `v2.12.0` (`962a6a21579344ffadfbb1e5b2bf9099266b3387`) vs. Gen N+1 `HEAD` (`b7c7446aa5f949d5d7bc270247109f01e8e3a4e6`)
- **Harness Commit:** `cde01885e6a109844264b4368b938bc127a41e6d` (`PYTHONPATH="" pytest tests/test_grand_experiment_1397.py` -> `5 passed`)
- **Results Artifact:** `C:\Users\filiu\.gemini\antigravity\brain\f73e0a2e-d40a-4366-a474-bb0af88c0222\scratch\grand_exp_results.json` (`schema_version: "1.0"`)
- **Report Author:** `grand_exp_report_l3` (Mode A L3, delegated Wave II inspection to `research` subagent `7401f244-2bab-4605-96cd-d2202de43571`)
- **Updated:** `2026-12-22T03:28:00Z`

---

## 1. Executive Verdict & Curve Classification

**Harness Verdict: `ACCELERATING` (structural capability gain: `0/5` -> `5/5`, delta `+1.0`)**

From the executed equal-budget harness (`grand_exp_results.json`, `timeout_sec_per_task = 15.0`, `task_count = 5`):

- **Gen N (`962a6a2`):** `0/5` passed (`0.0`) — all 5 Wave II modules absent (`mode: "missing"`).
- **Gen N+1 (`b7c7446`):** `5/5` passed (`1.0`) — all 5 Wave II modules executed cleanly under the equal `15.0s` cap (`159.561–262.446 ms`).
- **Delta:** `+1.0` | **Structural gains:** `5` | **Rationale:** `"Gen N+1 improved by +1.000 (>= 0.100) with 5 structural module gain(s)."`

> **Honest Scientific Caveat (`unit/harness-verified != live-verified`):**
> This `accelerating` verdict measures **structural capability acceleration** (`0/5` -> `5/5` runnable, deterministic Wave II meta-tools). It does **NOT** yet prove **live end-to-end multi-agent FOOM velocity** (PR throughput, latency, or pass rate under real LLM calls). As explicitly recorded in `grand_exp_results.json` lines 133–137: the harness runs *synthetic deterministic diagnostic tasks only* with zero live LLM or billable API calls.

### Per-Task Results (`grand_exp_results.json`)

| `task_id` | `module_path` | Gen N (`962a6a2`) | Gen N+1 (`b7c7446`) | Latency (ms) | Notes |
| :--- | :--- | :---: | :---: | :---: | :--- |
| `ci_failure_triage` | `scripts/ci_failure_triage.py` | `0.0` (`missing`) | `1.0` (`executed`) | `179.901` | `classified as module_not_found` |
| `graveyard_recall` | `scripts/graveyard_recall.py` | `0.0` (`missing`) | `1.0` (`executed`) | `262.446` | `recalled synthetic graveyard scar` |
| `holdout_gate` | `fractalpus/holdout_gate.py` | `0.0` (`missing`) | `1.0` (`executed`) | `176.375` | `sha256=463b1e402cef... leak_stripped=True` |
| `prompt_retirement` | `scripts/prompt_retirement_audit.py` | `0.0` (`missing`) | `1.0` (`executed`) | `173.903` | `audited synthetic AGENTS.md read-only` |
| `scar_bench` | `scripts/scar_to_bench_compiler.py` | `0.0` (`missing`) | `1.0` (`executed`) | `159.561` | `compiled 1 synthetic P0 scar (dry-run)` |

### Wave II Module Inspection (`962a6a2..b7c7446`: `61 files changed, 11406 insertions(+), 23 deletions(-)`)

| Module | Lines (total / non-empty) | Purpose | Key Verified Mechanisms |
| :--- | :---: | :--- | :--- |
| `scripts/ci_failure_triage.py` | 391 / 340 | Deterministic CI failure classifier & sniper-brief generator | Priority-ordered regex classification (`FAILURE_CLASSES` `:19-27`, `_CLASSIFICATION_RULES` `:30-97`, `classify_failure` `:243-283`); unique `file:line` anchor extraction (`:139-163`); JSON flattening (`:112-136`); `fractalpus bus launch-sniper` command with up to 3 `--sniper-file` flags (`:203-240`). |
| `scripts/graveyard_recall.py` | 585 / 514 | Pure read-only `.ops/graveyard.jsonl` & Astra scar recall helper | In-memory materialization of `supersede`/`quarantine` events without mutating disk (`:188-209`); status classification into `("verified", "active")` vs `("stale", reason)` (`:303-335`); budget-bounded `<graveyard_recall>` XML (`DEFAULT_MAX_ITEMS = 10`, `DEFAULT_MAX_CHARS = 2400`) with `[cite: ...]` anchors (`:20-21`, `:423-495`). |
| `fractalpus/holdout_gate.py` | 175 / 148 | Read-only frontier holdout promotion gate with auto-revert receipts | Strips `expected_behavior`, `counterexample`, `scoring_criteria` (`FORBIDDEN_LEAK_FIELDS` `:14-20`, `sanitize_tasks_for_candidate` `:51-60`); validates finite scores, SHA-256 integrity (`holdout_sha256_mismatch`), regression delta, and Pass-1 Astra status (`:122-153`); enforces `allowed=True` iff `action=="allow"` (`:80-86`). |
| `scripts/prompt_retirement_audit.py` | 600 / 517 | Read-only audit of `AGENTS.md`, `rules/AGENTS.md`, and `pcp/**/*.md` rules | Strips comments and AST docstrings from `tests/test_*.py` so only executable lines count as evidence (`:262-308`); non-overlapping longest-term-first span matching (`:348-368`); ranks `test (3) > hook (2) > manifest (1)` (`:30-31`, `:391-414`); refuses to overwrite discovered prompt files via `--output` (`:575-584`). |
| `scripts/scar_to_bench_compiler.py` | 332 / 287 | Pure-stdlib compiler from scar packs to AST-validated pytest stubs | Blocks reading/writing `frontier_holdout_pack.json` (`:18`, `:28-41`, `:96-97`, `:229-232`); filters by status/severity (`:121-151`); emits `@pytest.mark.skip`-decorated stubs validated via `ast.parse` (`:177-192`); defaults to `dry_run=True` (`:223`, `:311`). |

---

## 2. Methodology & Equal-Budget Protocol

To discriminate cleanly between **structural capability expansion** and **regressions/bloat**, The Grand Experiment uses:

1. **Frozen Snapshots:** Compare two immutable git SHAs—baseline Gen N `v2.12.0` (`962a6a21579344ffadfbb1e5b2bf9099266b3387`) and candidate Gen N+1 `HEAD` (`b7c7446aa5f949d5d7bc270247109f01e8e3a4e6`)—with zero mid-run edits.
2. **Equal-Budget Execution:** Both arms run the same `task_count = 5` suite with `timeout_sec_per_task = 15.0` (`grand_exp_results.json:27-30`).
3. **Unseen / Synthetic Task Design:** Tasks are deterministic, zero-API diagnostics exercising each Wave II module's core contract; `holdout_gate` additionally verifies SHA-256 integrity (`463b1e402cef...`) and leak-field stripping (`leak_stripped=True`).
4. **Read-Only Independent Scoring:** Scoring is deterministic and out-of-band, producing machine-readable JSON receipts (`schema_version: "1.0"`).
5. **Why Cheapest Honest Discriminating Experiment:** Zero billable LLM calls, `< 1s` total Gen N+1 execution latency (`952.186 ms` summed across all 5 tasks), and direct module-level presence + smoke-execution discrimination between `962a6a2` and `b7c7446`.

---

## 3. Receipts vs. Deductions vs. Rival Hypotheses

### Observed Receipts
- `git diff --stat 962a6a2..b7c7446` returned `61 files changed, 11406 insertions(+), 23 deletions(-)`.
- `grand_exp_results.json` exists and reports: `gen_n_score = 0.0` (`0/5`), `gen_n1_score = 1.0` (`5/5`), `delta = 1.0`, `structural_gain_count = 5`, `curve_verdict = "accelerating"`.
- All 5 Gen N+1 tasks executed in `159.561–262.446 ms` under the `15.0s` per-task cap (`grand_exp_results.json:42-120`).
- `scripts/grand_experiment_1397.py` and `tests/test_grand_experiment_1397.py` committed at `cde01885e6a109844264b4368b938bc127a41e6d` (`PYTHONPATH="" pytest tests/test_grand_experiment_1397.py` -> `5 passed`).
- Related prior-art files exist in this worktree: `docs/experiments/wave19_grand_experiment_power.md` (70 non-empty lines) and `tests/test_w19_grand_experiment.py` (278 non-empty lines).

### Deductions
- **Structural capability clearly expanded (`0/5` -> `5/5`).** Gen N+1 (`b7c7446`) ships five working, deterministic, read-only/dry-run-safe meta-tools that did not exist in `v2.12.0` (`962a6a2`).
- **Live end-to-end velocity remains unmeasured.** Because the harness measures presence + synthetic smoke execution of the 5 Wave II modules (zero LLM calls), `unit/harness-verified != live-verified`.

### Rival Hypotheses (For Follow-Up Live Eval)
1. **H1 — Genuine Compounding Velocity:** Wave II modules reduce repeated failures, speed CI triage, and improve real PR throughput per equal token/time budget.
2. **H2 — Synthetic-Only / Scaffolding Artifact:** Passing zero-API smoke checks (`159–262 ms`) and dry-run/skipped stubs (`scar_to_bench_compiler.py:177-192`) does not automatically translate into higher real-world PR merge rates.
3. **H3 — Context / Gate Overhead:** Extra hooks, recall XML injection (up to `2400` chars per `graveyard_recall.py:21`), and stricter holdout gates could add latency or friction in live multi-agent shifts if not kept lean.

---

## 4. Promising Dead Ends / Hypotheses for Future Recombination

### Dead End 1: Treating Diff Volume (`+11,406` LOC) & Green Unit Tests Alone as Live Velocity Evidence
- **Failure Signature:** Declaring `HEAD` (`b7c7446`) to have proven *live end-to-end multi-agent FOOM velocity* solely from `git diff --stat` line counts or zero-API harness smoke tests.
- **Boundary Conditions:** Occurs whenever only synthetic deterministic tasks are run without live multi-agent PR-throughput evaluation.
- **Falsifying Receipt:** `grand_exp_results.json:133-137` explicitly documents: *"Synthetic deterministic diagnostic tasks only; no live LLM or billable API calls. Measures presence and smoke execution of the 5 Wave II modules, not end-to-end PR throughput."*
- **`valid_from`:** `2026-12-22T03:25:06Z` | **`superseded_by`:** `null` (will be superseded once a live paired multi-agent benchmark is executed).

### Dead End 2: Assuming `#1397` Runner Scripts Existed on the Report Worktree Before Harness Commit
- **Failure Signature:** Earlier drafts / briefs assuming `scripts/grand_experiment_1397.py` and `tests/test_grand_experiment_1397.py` were already present on `research/grand-experiment-1397` at `b7c7446`.
- **Boundary Conditions:** Worktree `D:\Fractalpus-ops\worktrees\council-grand-exp-1397` checked out at `b7c7446` prior to integrating harness commit `cde01885e6a109844264b4368b938bc127a41e6d`.
- **Falsifying Receipt:** Initial `Test-Path "scripts\grand_experiment_1397.py"` and `Test-Path "tests\test_grand_experiment_1397.py"` returned `False` at `b7c7446` (`2026-12-22T03:25:06Z`).
- **`valid_from`:** `2026-12-22T03:25:06Z` | **`superseded_by`:** `cde01885e6a109844264b4368b938bc127a41e6d` (harness committed by `grand_exp_harness_l2`).

---

## 5. Reproducibility

The `#1397` harness and test suite now exist at commit **`cde01885e6a109844264b4368b938bc127a41e6d`** (`grand_exp_harness_l2`):

- `scripts/grand_experiment_1397.py`
- `tests/test_grand_experiment_1397.py`

Exact commands to reproduce the harness verification and results artifact:

```bash
# Run the deterministic harness test suite (verified: 5 passed)
PYTHONPATH="" pytest tests/test_grand_experiment_1397.py

# Re-run the equal-budget experiment comparing v2.12.0 (962a6a2) vs HEAD (b7c7446)
python scripts/grand_experiment_1397.py --gen-n 962a6a2 --gen-n1 b7c7446 --output grand_exp_results.json

# Inspect the Wave II module diff and existing unit tests
git diff --stat 962a6a2..b7c7446
pytest tests/test_ci_failure_triage.py tests/test_graveyard_recall.py tests/test_holdout_promotion_gate.py tests/test_prompt_retirement_audit.py tests/test_scar_to_bench_compiler.py tests/test_w19_grand_experiment.py
```
