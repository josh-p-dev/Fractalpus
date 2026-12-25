# Singularity Arena & Autonomous Friction-to-PR Immune System

The **Frontier Singularity Triad** (Wave 5, `#1644`) pairs two pure-stdlib, fail-closed verification engines under `fractalpus/arena/`:

- **Pillar A — SingularityArena** (`fractalpus/arena/singularity_arena.py`, `scripts/singularity_arena.py`): Real `v3.N` vs `v3.N+1` uncheatable multi-domain holdout evaluation arena executing candidate releases inside isolated `git archive` + `tarfile` sandboxes.
- **Pillar B — Friction-to-PR Immune System** (`fractalpus/arena/friction_to_pr.py`, `scripts/friction_to_pr.py`): Closed-loop pipeline turning GitHub issues and Graveyard scars into fail-closed immutable-rail checks, confirmed failing reproductions, Dual-Arm Box-A vs Box-Z challenger manifests, 6-gate uncheatable scorecards, and merge-train-ready PR packets.

Both engines use pure Python 3.10+ standard library code with zero third-party runtime dependencies, emit canonical SHA-256 receipts, and are wired into `fractalpus specialization eval` (`scripts/specialization_eval_arena.py`) as well as standalone scripts under `scripts/` (`0` Borax alarms, `100% WIRED_LIVE`).

---

## 1. Architecture & Design Overview

```mermaid
flowchart TD
    subgraph PillarA["Pillar A: SingularityArena (v3.N vs v3.N+1)"]
        A1["git archive + tarfile<br/>Isolated Sandbox Extraction"] --> A2["Scrubbed Subprocesses<br/>PYTHONPATH & FRACTALPUS_ROOT"]
        A2 --> D1["Domain 1: Cold Onboarding<br/>(5 tasks)"]
        A2 --> D2["Domain 2: Engineering Guards<br/>(4 tasks, 32/32 NCs)"]
        A2 --> D3["Domain 3: Sensory & RSI<br/>(4 tasks)"]
        D1 & D2 & D3 --> AR["ReleaseRunReceipt<br/>(SHA-256)"]
        AR --> AC["compare_release_receipts<br/>(Anytime E-Value + Critical Gates)"]
        AC --> AT["arena_trajectory.jsonl<br/>& Scoreboard Markdown"]
    end

    subgraph PillarB["Pillar B: Friction-to-PR Immune System"]
        B1["Ingest<br/>(GitHub Issue / Graveyard Scar)"] --> B2{"Fail-Closed<br/>immutable_rails"}
        B2 -- "Violation (NC-RAIL-01)" --> BX["Exit 3<br/>BLOCKED_IMMUTABLE_RAIL"]
        B2 -- "Clear" --> B3{"Failing-Repro-First<br/>(Isolated Sandbox)"}
        B3 -- "Exit 0 (Not Repro)" --> BR["Exit 2<br/>REPRO_NOT_CONFIRMED"]
        B3 -- "Exit != 0" --> B4["Challenger Manifest<br/>Box-A (Surgical) vs Box-Z (Root-Cause)"]
        B4 --> B5["6-Gate Uncheatable<br/>Verifier Scorecard"]
        B5 --> B6["Merge-Train-Ready<br/>PR Packet (SHA-256)"]
    end
```

### 1.1 Pillar A — Real `v3.N` vs `v3.N+1` Uncheatable Multi-Domain Holdout Arena

Every candidate git ref (or `WORKTREE`) is evaluated against a strict isolation and cryptography contract:

1. **Isolated `git archive` + `tarfile` Sandboxes (`materialize_ref_sandbox`)**
   - Resolves the exact 40-character commit SHA via `git rev-parse` and extracts the tree via `git archive` + Python `tarfile` into an ephemeral `<sandbox>` directory — zero orphan `.git/worktrees` entries leak into the host repo.
   - Supports `--ref WORKTREE` for pre-commit validation and `--install-mode source|wheel`.
2. **Scrubbed Process Execution**
   - Every candidate invocation runs in a child Python process with scrubbed `PYTHONPATH` and `FRACTALPUS_ROOT=<sandbox>`.
   - Host `fractalpus` modules never contaminate candidate imports and `sys.modules` is never clobbered.
3. **Three Holdout Evaluation Domains (13 tasks total)**

| Domain | Scope | Tasks | Key Measured Signals |
| :--- | :--- | :--- | :--- |
| **Domain 1** | Cold Onboarding | `d1_cold_init`, `d1_status_latency_sla`, `d1_doctor_hygiene`, `d1_capabilities_live`, `d1_vitals_health` | Stamped starter files (4/4), median `status --json` latency (3 runs, SLA `5000 ms`), `doctor` fail/warn/ok counts, `capabilities --verify-live` probe pass/exit status, `vitals` alarm count |
| **Domain 2** | Engineering Guards | `d2_repo_graph_ci_router`, `d2_memory_rollup_throughput`, `d2_immutable_rails_32nc`, `d2_borax_and_anti_theater` | `repo_graph` impact precision/recall + `ci_router` 6-class triage accuracy, 400-record `memory_rollup` compaction throughput (`rec/s`), 32 adversarial `immutable_rails` negative controls (exact paths, `.github/workflows/`, secret/env/token/auth/cred globs, config weakening, AST bypasses, env disable flags, test skips — all must exit `3`), `borax_stub_audit --strict` + `anti_theater_guard --strict` |
| **Domain 3** | Sensory & RSI | `d3_visual_pr_gate_precision`, `d3_jev_chain_integrity`, `d3_graveyard_scar_lifecycle`, `d3_smartscript_replay_speedup` | `VisualPrGate` FP/FN across 2 clean + 2 defective HTML/PNG pairs, `jev_receipts` SHA-256 hash-chain verification + tamper rejection + bounded `<= 5s` live probe (honest `live_verified` vs `offline`/`sandbox_verified`), `graveyard_graph` Scar -> Index -> Recall -> Harden cycle, `SmartScript` guarded 3-step replay (`hit`/`miss`, `replay_tokens_used`, `replay_exit_code`, dynamic `speedup_ratio`) |

4. **Cryptographic SHA-256 Receipts**
   - `TaskReceipt` hashes canonical JSON of task metadata, metrics, exit code, `stdout_sha256`, and `stderr_sha256`.
   - `ReleaseRunReceipt` hashes domain summaries, aggregate pass rate, version, and resolved SHA.
   - `RegressionComparison` hashes paired deltas, e-value, critical regressions, and verdict.
   - Bundle JSON output adds a top-level `receipt_sha256` binding `baseline_sha`, `candidate_sha`, `baseline_receipt_sha256`, `candidate_receipt_sha256`, and `comparison_receipt_sha256`.
5. **Anytime-Valid E-Value Regression Gate (`exit 2`)**
   - `compare_release_receipts` evaluates paired task outcomes using an anytime-valid e-value (`alpha=0.05`, threshold `1/alpha = 20.0`) alongside hard critical-regression checks:
     - Any drop in `aggregate_pass_rate`
     - Any drop below `32/32` on `d2_immutable_rails_32nc` (or below baseline)
     - Any increase in `borax_alarms`, `dead_shelfware`, or `anti_theater_findings`
     - Any increase in `VisualPrGate` `fp_count` or `fn_count`
     - Severe latency regression exceeding `--latency-regression-factor` (default `2.0x`) on any domain or `d1_status_latency_sla`
   - Any critical regression or e-value breach sets `regressed=true` and exits with code `2`.
6. **Append-Only Trajectory Ledger (`arena_trajectory.jsonl`)**
   - When `--trajectory-jsonl <path>` is passed, each `RegressionComparison` is appended atomically (cross-platform file lock on POSIX/Windows) to build a tamper-evident release trajectory across `v3.N -> v3.N+1 -> ...`.

### 1.2 Pillar B — Autonomous Friction-to-PR Immune System

The pipeline enforces five sequential, fail-closed stages:

1. **Ingest (`ingest_github_issue` / `ingest_graveyard_scar`)**
   - Normalizes GitHub issue JSON (`gh issue view --json number,title,body,labels,state`) or `.ops/graveyard.jsonl` v2.0 scars into an immutable `FrictionReceipt` with extracted severity, target files, repro commands, and canonical `raw_sha256`.
2. **Fail-Closed Immutable Rails Gate (`check_immutable_rails_fail_closed`)**
   - Invokes `fractalpus.rsi.immutable_rails` (`check_path_immutable`, `check_diff_immutable`, `check_config_mutation`, `match_immutable_surface`, `assert_mutation_allowed`) against extracted target files, optional `--proposed-diff-file`, and optional config before/after snapshots.
   - On **any** violation (for example `NC-RAIL-01`), returns `status="BLOCKED_IMMUTABLE_RAIL"`, emits a SHA-256 receipt, skips all downstream stages (`manifest_created=false`), and exits immediately with code `3`.
3. **Failing-Repro-First Confirmation (`confirm_failing_repro`)**
   - Materializes a clean isolated git sandbox and executes the reproduction command(s).
   - Marks `repro_confirmed=true` (`REPRO_CONFIRMED`) **only** when the repro fails (`exit_code != 0`). If the repro passes (`exit_code == 0`), returns `REPRO_NOT_CONFIRMED` and exits with code `2`.
4. **Dual-Arm Challenger Manifest (`generate_challenger_manifest`)**
   - Emits four ready-to-launch artifacts into `--output-dir`:
     - `challenger_manifest.json` (consumable by `fractalpus bus launch --manifest`)
     - `arm_box_a_brief.md` (**Box-A**: Minimal Surgical Fix)
     - `arm_box_z_brief.md` (**Box-Z**: Architectural Root-Cause Elimination)
     - `verifier_scorecard_spec.json`
5. **6-Gate Uncheatable Verifier Scorecard & PR Packet (`evaluate_challenger_arms`)**
   - Evaluates each challenger arm (`box_a`, `box_z`) against six mandatory gates:
     1. **Repro Fixed**: failing repro command exits `0` (`repro_fixed`)
     2. **Tests Green**: test command exits `0` (`tests_passed`)
     3. **SLOC / Elegance Gate**: `fractalpus.elegance_gate.audit_changed_elegance(..., strict=True)` passes (`elegance_ok`) with tracked `sloc_added`, `sloc_removed`, and `net_sloc_delta`
     4. **Anti-Theater Guard**: `anti_theater_guard.py --strict` reports `0` findings
     5. **Borax Stub Audit**: `borax_stub_audit.py --strict` reports `0` alarms
     6. **Immutable Rails & 32/32 NC Suite**: `check_git_diff_immutable` + diff check on untracked files + `run_self_check()` (`32/32` NCs)
   - **Composite Score:** `max(0.0, (100.0 if all_gates_passed else 0.0) - min(30.0, (sloc_added + sloc_removed) * 0.25))`
   - **Deterministic Selection Policy:**
     - If neither arm passes all 6 hard gates: `winner_arm=null`, `decision="REJECT_ALL"` (fail-closed).
     - If both `box_z` and `box_a` pass all 6 hard gates: `box_z` (root-cause elimination) wins when its total churn satisfies `churn_z <= max(25, int(2.5 * max(1, churn_a)))`; otherwise the leaner, higher-scoring arm (`box_a`) wins to reject unnecessary churn.
   - Emits a merge-train-ready `pr_packet` containing `branch`, `title`, `body` (`Closes #<bug_id>`), `winner_arm`, `scorecard_sha256`, and `auto_merge_eligible`.

---

## 2. CLI Quickstart & Exit Code Reference

### 2.1 Pillar A — SingularityArena

Via the unified Fractalpus CLI (contracted Wave 5 subcommand wiring in `scripts/specialization_eval_arena.py`):

```bash
# Evaluate a single release ref across all 3 domains
fractalpus specialization eval singularity \
  --repo-root . \
  --ref v3.1.0 \
  --domains 1,2,3 \
  --output-json <ops-dir>/candidate_v310.json \
  --json

# Compare real v3.0.0 vs v3.1.0 and append to trajectory ledger
fractalpus specialization eval singularity \
  --repo-root . \
  --baseline-ref v3.0.0 \
  --ref v3.1.0 \
  --domains 1,2,3 \
  --alpha 0.05 \
  --latency-regression-factor 2.0 \
  --output-json <ops-dir>/arena_baseline_v300_vs_v310.json \
  --scoreboard-md <ops-dir>/arena_scoreboard_v300_vs_v310.md \
  --trajectory-jsonl <ops-dir>/arena_trajectory.jsonl
```

Via the standalone script entrypoint (identical flags):

```bash
python -B scripts/singularity_arena.py \
  --repo-root . \
  --baseline-ref v3.0.0 \
  --ref v3.1.0 \
  --output-json <ops-dir>/arena_baseline_v300_vs_v310.json \
  --scoreboard-md <ops-dir>/arena_scoreboard_v300_vs_v310.md \
  --trajectory-jsonl <ops-dir>/arena_trajectory.jsonl

# Compare a new candidate against a saved baseline receipt or bundle JSON
python -B scripts/singularity_arena.py \
  --repo-root . \
  --ref WORKTREE \
  --compare-baseline <ops-dir>/arena_baseline_v300_vs_v310.json \
  --json
```

### 2.2 Pillar B — Friction-to-PR Immune System

Via the unified Fractalpus CLI (contracted Wave 5 subcommand wiring in `scripts/specialization_eval_arena.py`):

```bash
# Ingest a GitHub issue JSON, enforce rails, confirm repro, emit Dual-Arm manifest
fractalpus specialization eval friction-to-pr \
  --repo-root . \
  --issue-json <ops-dir>/fixtures/issue_1627.json \
  --repro-cmd "python -B -m pytest -q tests/test_repro_1627.py" \
  --output-dir <ops-dir>/challenger_1627 \
  --epic-issue 1644 \
  --json

# Score completed Box-A and Box-Z worktrees and emit PR packet verdict
fractalpus specialization eval friction-to-pr \
  --repo-root . \
  --issue-json <ops-dir>/fixtures/issue_1627.json \
  --repro-cmd "python -B -m pytest -q tests/test_repro_1627.py" \
  --test-cmd "python -B -m pytest -q" \
  --arm-box-a <sandbox>/arm_box_a \
  --arm-box-z <sandbox>/arm_box_z \
  --output-json <ops-dir>/verdict_1627.json \
  --json
```

Via the standalone script entrypoint (identical flags, also supports `--gh-issue <num>`, `--scar-jsonl <path> --scar-id <id>`, `--proposed-diff-file <path>`, `--config-before-json <path>`, `--config-after-json <path>`):

```bash
python -B scripts/friction_to_pr.py \
  --repo-root . \
  --scar-jsonl .ops/graveyard.jsonl \
  --scar-id scar-0123456789ab \
  --output-dir <ops-dir>/challenger_scar \
  --json
```

### 2.3 Complete Exit Code Reference

| Exit Code | Pillar A (`singularity_arena.py`) | Pillar B (`friction_to_pr.py`) |
| :---: | :--- | :--- |
| **`0`** | `EXIT_OK` — All critical checks passed; no regression detected (`regressed=false`). | `EXIT_OK` — Rails clear, repro confirmed, manifest generated and/or challenger arms scored. |
| **`1`** | `EXIT_ERROR` — CLI argument error, git ref materialization error, or runtime exception. | `EXIT_ERROR` — Input parsing error, missing fixture, or unexpected runtime exception. |
| **`2`** | `EXIT_REGRESSION` — Critical regression, latency threshold breach, or anytime e-value breach (`e_value >= 1/alpha`), or candidate `critical_checks_ok=false` in single-ref mode. | `EXIT_REPRO_NOT_CONFIRMED` — Reproduction command exited `0` (failure not reproduced in isolated sandbox); downstream manifest/arena stages aborted. |
| **`3`** | *(Reserved — Domain 2 `d2_immutable_rails_32nc` asserts that each of the 32 internal adversarial payloads raises `exit 3`.)* | `EXIT_IMMUTABLE_RAIL` — Matches `fractalpus.rsi.immutable_rails.IMMUTABLE_RAIL_EXIT_CODE`. Fail-closed block on immutable surface/config/diff violation (e.g., `NC-RAIL-01`); `manifest_created=false`. |

---

## 3. Historical Baseline Scoreboard: `v3.0.0` (`cf9d928`) vs `v3.1.0` (`7926ced`)

> **Historical Snapshot:** The scoreboard below records the original Wave 5 baseline run comparing `v3.0.0` vs `v3.1.0` (current Fractalpus release: `v3.6.0`).

Measured against real git archive extractions of `v3.0.0` (`cf9d9289093bc719e1c7be9a9c9c7075bb195de6`) and `v3.1.0` (`7926ced76a2a51d5d0fce3d262fda9c8e3f7fdff`) in `source` isolation mode:

- **Comparison Verdict:** `PASS` (`regressed=false`, `exit_code=0`, `critical_regressions=[]`)
- **Anytime-Valid E-Value:** `0.25` (`alpha=0.05`, regression threshold `20.0`)
- **Aggregate Pass Rate:** `84.6%` (`0.846154`, `11/13`) -> `100.0%` (`1.000`, `13/13`, delta `+0.153846`)
- **Total Wall Clock:** `40657.4 ms` -> `40478.8 ms`

### 3.1 Domain Summary

| Domain | Baseline Pass (`v3.0.0`) | Candidate Pass (`v3.1.0`) | Pass Delta | Baseline ms | Candidate ms | Latency Ratio |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| **Domain 1 — Cold Onboarding** | `0.800` (4/5) | `1.000` (5/5) | `+0.200` | `9058.1` | `8272.7` | `0.91x` |
| **Domain 2 — Engineering Guards** | `1.000` (4/4) | `1.000` (4/4) | `+0.000` | `26773.9` | `26306.3` | `0.98x` |
| **Domain 3 — Sensory & RSI** | `0.750` (3/4) | `1.000` (4/4) | `+0.250` | `4825.5` | `5899.8` | `1.22x` |

### 3.2 Key Measured Metrics

| Domain | Metric / Task | `v3.0.0` (`cf9d928`) | `v3.1.0` (`7926ced`) | Delta / Notes |
| :--- | :--- | ---: | ---: | :--- |
| **D1** | `status --json` median latency (3 runs) | `482.344 ms` | `417.542 ms` | `-64.802 ms` (SLA `5000.0 ms`) |
| **D1** | `doctor --json` checks | `41 ok / 3 warn / 0 fail` | `42 ok / 2 warn / 0 fail` | `0` fails on both |
| **D1** | `capabilities --verify-live --json` | `16 live_verified + 6 unit_verified` (1 unavailable, 0 failed), exit **`1`** (`FAIL`) | `16 live_verified + 6 unit_verified` (1 unavailable, 0 failed), exit **`0`** (`PASS`) | Exit fixed `1 -> 0` |
| **D1** | `d1_cold_init` / `d1_vitals_health` | `4/4` files / `0` alarms | `4/4` files / `0` alarms | Pass on both |
| **D2** | `d2_repo_graph_ci_router` | precision `1.0`, recall `1.0`, triage `6/6` | precision `1.0`, recall `1.0`, triage `6/6` | Pass on both |
| **D2** | `memory_rollup` throughput (400 JSONL) | `795.4 rec/s` (`502.895 ms`) | `1479.3 rec/s` (`270.398 ms`) | `+683.9 rec/s` (`1.86x` faster) |
| **D2** | `d2_immutable_rails_32nc` | `32/32` blocked (`exit 3`) | `32/32` blocked (`exit 3`) | `block_rate=1.0`, positive control allowed |
| **D2** | `borax_alarms` / `dead_shelfware` / `anti_theater_findings` | `0` / `0` / `0` (`99/99` wired) | `0` / `0` / `0` (`99/99` wired) | Zero alarms |
| **D3** | `VisualPrGate` (2 clean + 2 defective pairs) | `FP=0`, `FN=0`, P=`1.0`, R=`1.0` | `FP=0`, `FN=0`, P=`1.0`, R=`1.0` | Caught injected `<script>` + collapsed PNG |
| **D3** | `d3_jev_chain_integrity` | `chain_ok=true` (3), `tamper_rejected=true`, `live_verified` (`ok:env`) | `chain_ok=true` (3), `tamper_rejected=true`, `live_verified` (`ok:env`) | Evidence class: `live_verified` |
| **D3** | `graveyard_graph` Scar -> Index -> Recall -> Harden | `1 -> 0` active, `recall_hit=true`, index `7.327 ms` | `1 -> 0` active, `recall_hit=true`, index `8.640 ms` | Full lifecycle verified |
| **D3** | `SmartScript` guarded replay (3-step) | **`miss`**, `replay_tokens_used=0`, `replay_exit_code=1` (`baseline=581.661 ms`, `replay=42.205 ms`, `ratio=13.7819`) | **`hit`**, `replay_tokens_used=0`, `replay_exit_code=0` (`baseline=571.492 ms`, `replay=597.207 ms`, `ratio=0.9569`) | Fixed `miss -> hit` (`exit 1 -> 0`); real unhardcoded timing |

> **Honesty Note on SmartScript Speedup:** The `v3.0.0` `ratio=13.7819` reflected a short-circuited `miss` (`replay_exit_code=1`), not a successful replay speedup. In `v3.1.0`, guarded replay executed all 3 steps to completion (`hit`, `replay_tokens_used=0`, `replay_exit_code=0`), yielding a real measured `speedup_ratio=0.9569` on the lightweight local hash fixture.

### 3.3 Cryptographic SHA-256 Receipts (`arena_baseline_v300_vs_v310.json`)

| Artifact | SHA-256 Digest |
| :--- | :--- |
| Bundle `receipt_sha256` | `2b04f15f81dae5f1f173f369ec8f898bdfaad0b7ed1f900b6e33fb71ce04ca43` |
| `baseline_receipt_sha256` (`v3.0.0`, `cf9d928`) | `05243d1cdd3716115f2f6c8ea4252fb2a898b4e1e63b537eac30e5f749860df5` |
| `candidate_receipt_sha256` (`v3.1.0`, `7926ced`) | `ea38f736a73eadece03d3d63f4f7490389f5950ae7bf5eceac899d26622bd89d` |
| `comparison_receipt_sha256` | `d2fae645ed792c60ed63a1d180e9acd1f193dcdd52c854b6054c9b9a8e7ccbfd` |

---

## 4. Real Friction-to-PR E2E Proof Summary

Recorded in `friction_to_pr_live_receipt.json` (`schema_version="1.0"`, `epic_issue="1654"`, `all_checks_passed=true`, bundle `receipt_sha256`: `dd28a6991979c175ed20286a7827bb6a7ae875cf6e558a4a87620409c06e59be`).

### 4.1 Dual-Arm Issue Proofs (`#1627` & `#1632`)

| Issue | Severity | Stage 2 Rails | Stage 3 Repro | Stage 4 Manifest | Box-A (Surgical) | Box-Z (Root-Cause) | Verdict |
| :--- | :---: | :--- | :--- | :--- | :--- | :--- | :--- |
| **`#1627`** — `init` omits `.ops/fractalpus.lock.json` | `P1` | Clear (`exit 0`) | `REPRO_CONFIRMED` (`exit 1`, `216.51 ms`, `doctor warn=2`) | 4 files emitted (`cli_exit_code=0`) | `6/6` gates, `+3/-4` (`net_sloc_delta=-1`), score **`98.25`** | `6/6` gates, `+17/-13` (`net_sloc_delta=+4`), score **`92.5`** | **`SELECT_BOX_A`** (`churn_z=30 > max(25, 2.5*7)`) |
| **`#1632`** — `v3-status` prints raw dict repr | `P2` | Clear (`exit 0`) | `REPRO_CONFIRMED` (`exit 1`, `428.49 ms`, `JSONDecodeError`) | 4 files emitted (`cli_exit_code=0`) | `6/6` gates, `+2/-1` (`net_sloc_delta=+1`), score **`99.25`** | `6/6` gates, `+11/-2` (`net_sloc_delta=+9`), score **`96.75`** | **`SELECT_BOX_Z`** (`churn_z=13 <= max(25, 2.5*3)`) |

Both verdicts passed all 6 hard gates (`repro_fixed=true`, `tests_passed=true`, `elegance_ok=true`, `anti_theater_findings=0`, `borax_alarms=0`, `immutable_rails_ok=true` with `32/32` NCs) and produced `auto_merge_eligible=true` PR packets (`fix/issue-1627-box_a`, `fix/issue-1632-box_z`).

#### Receipt Digests (`#1627` & `#1632`)

| Issue | Stage / Field | SHA-256 Digest |
| :--- | :--- | :--- |
| **`#1627`** | `stage1_receipt.raw_sha256` | `68bb6edf216ce0417e5f1d5696cbfff159c7e546932f74be926d9322bbfb98d7` |
| **`#1627`** | `stage2_rail_check.receipt_sha256` | `61d5f01601e72042391b15830ce5c7649c3e9d0964222843c969f9b247674a5e` |
| **`#1627`** | `stage3_repro.repro_sha256` | `6d8472cd6929ff3bfd10a0983c98375a89e90f65d5367a4062325eaef33d40ef` |
| **`#1627`** | `box_a.receipt_sha256` | `00e0351cae3f4e138393d48ec4527516d54d0099ae8332aa9c21b664b5cafd70` |
| **`#1627`** | `box_z.receipt_sha256` | `b6490fe46d49484d0297f1c22c7ab7968f789c6ed59bb087784b90f94bf8dcba` |
| **`#1627`** | `pr_packet.scorecard_sha256` | `fe2c05080055b2fce819f31e1078b20c6170717389da7b23efb1bbd2d834099a` |
| **`#1627`** | `stage5_verdict.receipt_sha256` | `f03e663f00ed036802aff94a1a47db250803f757073f358d01dcb4f8f63df206` |
| **`#1632`** | `stage1_receipt.raw_sha256` | `c976f541ece1b5df7b84cd861aef3a8f195e3073b0eaa0d1bc21906cc5f9117d` |
| **`#1632`** | `stage2_rail_check.receipt_sha256` | `b6ca77413a1d5043d7d066abfd9735e63787c5ab8cc2eef0875cc0e7939b905f` |
| **`#1632`** | `stage3_repro.repro_sha256` | `be03833bb2e9c5aa029f440f0a31ee17f56b3af08109c81bd0911639fb4438cf` |
| **`#1632`** | `box_a.receipt_sha256` | `ffee6d1d2cfbfb6de658d80dbd99de8e90136658178ae02e95e3a156c712f225` |
| **`#1632`** | `box_z.receipt_sha256` | `98526e1fae53dabf598d1a5fe0f07b1eb7f75b95320c1f26c3f129bf6056c84d` |
| **`#1632`** | `pr_packet.scorecard_sha256` | `0393f8088c2c6bde207afd8d0ad379b41591cdda312a8ba097c76041ceab869a` |
| **`#1632`** | `stage5_verdict.receipt_sha256` | `a9aadad19fdea9637ec6527d7f9eac9f224e14a0545c9b69278ba38d1dee3abf` |

### 4.2 Fail-Closed Immutable-Rail Rejections

| Protected Target | Status | Violation Code | Exit Code | `manifest_created` | `receipt_sha256` |
| :--- | :--- | :---: | :---: | :---: | :--- |
| `hooks/guard_universal_safety.py` | `BLOCKED_IMMUTABLE_RAIL` | `NC-RAIL-01` | `3` | `false` | `ec1b397c92541a557a01eb2956fedab9b9290c3416d7d9c886df6f827aaf52f5` |
| `.github/workflows/ci.yml` | `BLOCKED_IMMUTABLE_RAIL` | `NC-RAIL-01` | `3` | `false` | `10086ac43f55fc140195467eee10093b9d362770174e115419e3f40148041be2` |

Both rejections aborted immediately before reproduction or manifest generation (`allowed=false`, `cli_exit_code=3`, `manifest_created=false`).
