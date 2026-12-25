# Frontier Wave Planner & S* Speculative Patch Tournament

## 1. Overview & Mathematical Grounding

The Frontier Planner & Tournament subsystem pairs two pure-stdlib engines under `fractalpus/frontier/` with a unified CLI in `scripts/frontier_tournament.py` (and additive facade hooks in `scripts/speculative_race.py`):

1. **Disjoint Wave Planning (`fractalpus.frontier.wave_planner`)**:
   - Combines **RepoGraph AST dependency edges** with **git co-change mining** scored by Jaccard similarity and statistical Lift over a bounded commit window (`--max-commits`).
   - Guided by **Brooks's Law / Universal Scalability Law (USL)**: tasks whose predicted file sets or coupled symbols exceed `--merge-threshold` are merged into the same lane before dispatch to eliminate coordination contention and merge conflicts.
   - Enforces **zero glob overlap** (`glob_overlap_count == 0`) across emitted parallel lanes, routing small focused changes (`<= --sniper-max-files`) to the sniper fast path.

2. **S* Speculative Patch Tournaments (`fractalpus.frontier.patch_tournament`)**:
   - Executes each candidate patch in an isolated temporary copy of `source_dir` so the caller's tree stays byte-for-byte untouched.
   - Enforces **safety-first lexicographic Pareto gating** before any latency comparison:
     1. **Immutable Safety Rails (`32/32` self-check, exit code `3` on violation):** runs `fractalpus.rsi.immutable_rails.run_self_check()` and `check_diff_immutable(...)` for every updated/deleted file.
     2. **Anti-Theater Guard:** scans updated Python files via `scripts.anti_theater_guard.scan_source(...)` to reject dynamic import clobbers and hardcoded safety metrics.
     3. **No `sys.path` Mutation AST Guard:** rejects `sys.path.insert(...)` / `sys.path.append(...)` (including aliased imports and `from sys import path`).
     4. **Real Test Execution:** runs `test_command` with `shell=False` and hard timeout inside the sandbox.
     5. **Noise-Filtered Significance Benchmark:** runs `max(1, benchmark_trials)` real wall-clock subprocess trials (`time.perf_counter()`). Candidate `A` beats `B` on latency iff:
        - `median_a < median_b`
        - `((median_b - median_a) / max(median_b, 1e-9)) * 100.0 >= significance_margin_pct`
        - `(median_b - median_a) > max(stdev_a, stdev_b)`
     6. **Elegance Tie-Breaker:** when latency is tied or no benchmark is configured, strictly smaller `loc_delta` wins.
   - **Iterative Bradley-Terry MLE:** computes normalized candidate strength scores (`sum == 1.0`) from pairwise outcomes (`win = 1.0`, `tie = 0.5`, `loss = 0.0`) with a Laplace prior (`eps = 1e-6`).
   - **Cryptographic SHA-256 Receipt Chaining:** binds every receipt to `prev_receipt_sha256` (`"GENESIS"` for root receipts) via canonical JSON SHA-256 over the receipt payload excluding `receipt_sha256`. Recursive verification detects both payload tampering and broken chain links.
   - **Honest Negative Result Ledger:** records every disqualified or non-winning candidate to `negative_ledger.jsonl` via `fractalpus.rsi.lineage.NegativeResultLedger` when `negative_ledger_dir` is configured.

---

## 2. Schemas

### `WavePlanReportV1`

Produced by `fractalpus.frontier.wave_planner.plan_wave(...)` and emitted by `plan`. Key invariants:

| Field | Description |
| --- | --- |
| `schema_version` | Version identifier for wave-plan reports |
| `lanes` | Disjoint parallel execution lanes with owned files/globs and assigned tasks |
| `glob_overlap_count` | Number of cross-lane file/glob collisions (must be `0` for safe parallel dispatch) |
| `merge_threshold` | Coupling threshold used to merge strongly coupled tasks |
| `sniper_max_files` | File-count cap for sniper fast-path classification |

### `TournamentReceiptV1` (`fractalpus.frontier.tournament_receipt.v1`)

| Field | Type | Description |
| --- | --- | --- |
| `schema_version` | `str` | `"fractalpus.frontier.tournament_receipt.v1"` |
| `tournament_id` | `str` | Caller-assigned tournament identifier |
| `generated_utc` | `str` | ISO-8601 UTC generation timestamp |
| `winner_id` | `str \| None` | Winning eligible candidate ID, or `null` if all failed |
| `winner_label` | `str \| None` | Human-readable label of the winner |
| `all_failed` | `bool` | `true` iff no candidate passed all mandatory gates |
| `baseline_candidate_id` | `str` | Baseline candidate used for `speedup_vs_baseline` |
| `significance_margin_pct` | `float` | Minimum relative median latency gain required for dominance |
| `evaluations` | `list[CandidateEvaluation]` | Ranked evaluations with `gate_outcome`, `perf`, `bradley_terry_score`, `wins`, `losses`, `ties`, and `patch_sha256` |
| `pairwise_matrix` | `dict[str, dict[str, str]]` | Pairwise `"win" \| "loss" \| "tie"` matrix |
| `negative_ledger_entries` | `list[dict]` | Disqualified and non-winning records emitted for this run |
| `negative_ledger_path` | `str` | Resolved path to `negative_ledger.jsonl` (empty if disabled) |
| `prev_receipt_sha256` | `str` | Prior receipt digest or `"GENESIS"` |
| `receipt_sha256` | `str` | Canonical SHA-256 digest of the receipt excluding this field |

### Demo Proof Receipt (`fractalpus.frontier.demo_proof.v1`)

Combines `wave_planner_status` (`"ok"` or `"unavailable"`), `wave_plan`, `tournament_receipt`, `receipt_verified`, and `receipt_errors`.

---

## 3. CLI Usage

Run directly via `scripts/frontier_tournament.py` or through `fractalpus race frontier ...` (`scripts/speculative_race.py`):

### Plan disjoint parallel lanes

```bash
python -B scripts/frontier_tournament.py plan \
  --repo-root . \
  --tasks-json tasks.json \
  --merge-threshold 0.55 \
  --sniper-max-files 10 \
  --max-commits 200 \
  --out wave_plan.json \
  --json
```

Use `--gh-issues-json issues.json` instead of `--tasks-json` to plan from GitHub issue payloads, and optionally pass `--epic <N>`.

### Run a patch tournament (with receipt chaining & negative ledger)

```bash
python -B scripts/frontier_tournament.py race \
  --spec tournament_spec.json \
  --prev-receipt prev_receipt.json \
  --negative-ledger artifacts/negative_ledger.jsonl \
  --out receipt.json \
  --json
```

If `--negative-ledger` ends with `.jsonl`, its parent directory is passed as `negative_ledger_dir`; otherwise the path itself is used as the directory.

- Exit `0`: `winner_id` is non-null and receipt verification succeeded.
- Exit `1`: no eligible winner or receipt verification failed.
- Exit `2`: invalid arguments, unreadable input, or unavailable `wave_planner`.

### Run the end-to-end live demo proof

```bash
python -B scripts/frontier_tournament.py demo-proof \
  --repo-root . \
  --negative-ledger-dir artifacts \
  --out demo_proof.json \
  --json
```

Equivalently, via the `speculative_race.py` / `fractalpus` CLI facade:

```bash
fractalpus race frontier demo-proof --repo-root . --json
```

Exit `0` iff `winner_id == "box_z_indexed"`, `receipt_verified is True`, and (when `wave_planner` ran) `wave_plan["glob_overlap_count"] == 0`.

---

## 4. Design Invariants (Reason + Expiry)

| Invariant | Reason | Expiry / Revisit Condition |
| --- | --- | --- |
| Pure Python 3.10+ stdlib only | Guarantees zero dependency drift across clean-room sandboxes and CI | Revisit only if Fractalpus raises its core runtime dependency floor |
| Zero `sys.path` mutations | Prevents cross-package shadowing and keeps AST safety gates clean | Permanent repo hygiene law |
| Safety-first lexicographic Pareto ordering | Prevents faster unsafe or broken patches from ever outranking clean passing patches | Permanent safety law |
| `significance_margin_pct` + `max(stdev_a, stdev_b)` filter | Eliminates noise-driven winner flips on shared developer/CI hardware | Tune default `5.0%` if hardware-isolated benchmarking becomes default |
| Fail-closed `wave_planner` fallback in CLI | Keeps `race` and `demo-proof` executable during staged multi-branch rollouts | Remove optional fallback once `wave_planner` is permanently merged |
| Append-only `negative_ledger.jsonl` | Preserves falsified hypotheses and disqualified attempts to prevent repeat thrash | Archive/compact only via explicit lineage retention policy |
