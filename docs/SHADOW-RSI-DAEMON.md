# Shadow RSI Daemon (`fractalpus.shadow_rsi_daemon`)

The Shadow RSI Daemon is an offline, read-only, anytime-valid program-mutating loop for Fractalpus control-plane policies. It mines sanitized historical run telemetry for MAST friction bottlenecks, mutates pure-Python policy programs inside a 3D MAP-Elites archive, replays candidate policies against baselines, and gates promotion proposals using an anytime-valid `SymmetricEProcess`.

## Architecture Overview

1. **Telemetry Mining & Sanitization (`fractalpus.rsi.telemetry_miner`)**
   - `TelemetryMiner.mine_run_dirs(run_dirs, max_records=500)` produces a `TraceBundle` with `sanitized=True`.
   - `TelemetryMiner.sanitize_text(text)` strips usernames, Windows/POSIX home paths, API tokens, and private repository names before any trace or bottleneck enters the bundle.
2. **MAP-Elites Policy Mutation (`fractalpus.rsi.policy_mutator`, `fractalpus.evolve_engine`)**
   - `PolicyMutator` mutates pure-Python policy functions across four surfaces (`WATCH_BACKOFF`, `GEAR_HYSTERESIS`, `RETRY_ESCALATION`, `BUDGET_PACING`).
   - `MapElitesArchive3D` indexes candidates across `(quality_lift, cost_efficiency, complexity_parsimony)` normalized to `[0.0, 1.0]`.
3. **Borax AST Safety Checks (`validate_policy_ast`)**
   - Every mutated policy program must pass `validate_policy_ast(source_code, expected_fn) -> (ok, reason, ast_node_count)` before compilation or replay.
   - Rejects imports, `exec`/`eval`/`open`/`__import__`, dunder attribute access, unbounded loops, and non-pure operations.
   - `PolicyMutator.compile_sandboxed(program)` executes in an isolated namespace with zero builtins I/O.
4. **Anytime-Valid Gating (`fractalpus.evolve_calibration`)**
   - `SymmetricEProcess(alpha=0.05, p1=0.75)` (re-exported from `fractalpus.eval_firewall`) provides optional-stopping-safe sequential hypothesis testing.
   - `evaluate_paired_eprocess(outcomes, alpha=0.05, p1=0.75) -> EProcessVerdict` evaluates `(win, loss, tie)` tuples and returns:
     - `e_value`: promotion e-value
     - `demotion_e_value`: demotion e-value
     - `p_anytime`: anytime-valid p-value (`min(1.0, 1.0 / max(e_value, 1e-12))`)
     - `verdict`: `"PROMOTE"`, `"REJECT"`, or `"INCONCLUSIVE"`
     - `wins`, `losses`, `ties`: decisive and tied counts
     - `effect_size`: win rate over decisive pairs (`wins / (wins + losses)`, or `0.5` when 0 decisive pairs)
     - `ci_95`: Wilson 95% confidence interval `(low, high)` (returns `(0.0, 1.0)` when 0 decisive pairs)

## Schemas

### `ShadowProposal`
Frozen dataclass representing a single policy mutation proposal:
- `proposal_id: str`
- `surface: str`
- `program_id: str`
- `parent_id: str | None`
- `diff: str` (unified diff against parent/baseline)
- `e_value: float`
- `p_anytime: float`
- `verdict: str` (`"PROMOTE" | "REJECT" | "INCONCLUSIVE"`)
- `effect_size: float`
- `ci_95: tuple[float, float]`
- `reason_and_expiry: str`
- `quality_lift: float`
- `cost_efficiency: float`
- `complexity_parsimony: float`
- `borax_ok: bool`
- `to_dict() -> dict[str, Any]`

### `ShadowCycleReport`
Frozen dataclass summarizing a full `ShadowRSIDaemon.run_cycle(...)` execution:
- `cycle_id: str`
- `bundle_id: str`
- `generations: int`
- `alpha: float`
- `proposals: tuple[ShadowProposal, ...]`
- `archive_occupancy: dict[str, Any]`
- `promoted_count: int`
- `rejected_count: int`
- `inconclusive_count: int`
- `to_dict() -> dict[str, Any]`

When `output_dir` is provided to `ShadowRSIDaemon.run_cycle(...)`, it writes:
- `shadow_cycle_report.json` (backward-compatible v1 report)
- `shadow_v2_cycle_report.json` (v2 report with `version: "2.0"`, `e_threshold`, `genealogy`, and `promotion_diagnosis`)
- `trace_bundle.json`
- `proposals/<proposal_id>.json`

## Shadow RSI v2 (Multi-Generation DGM Loop)

`ShadowRSIDaemon.run_cycle(...)` defaults to `generations=5` (configurable) and runs a Darwin Godel Machine (DGM) stepping-stone loop:
1. **Diverse Stepping-Stone Sampling:** Samples elites from `MapElitesArchive3D` across generations (`best_entries` / diverse cells) as parents and optional crossover partners.
2. **Bottleneck-Guided & Structural Mutation:** Passes mined bottlenecks and optional partner to `PolicyMutator.mutate(...)` (using `inspect.signature` for backward compatibility).
3. **Continuous Anytime-Valid Peeking:** Evaluates candidate generations sequentially with `SymmetricEProcess(alpha=alpha)` without Type-I error inflation.
4. **Stepping-Stone Genealogy:** Tracks `program_id`, `parent_id`, `secondary_parent_id`, `generation`, `mutation_op`, and `e_value` in `shadow_v2_cycle_report.json`.
5. **Honest Promotion Diagnosis:** When 0 candidates exceed `e >= 1/alpha`, reports `promoted_count: 0` honestly alongside `promotion_diagnosis` (`e_threshold`, `max_e_value`, `record_count`, `candidate_count`, `reason`).

## CLI Usage

```bash
python -I -m fractalpus.shadow_rsi_daemon \
  --runs-dir <ops_dir>/runs \
  --output-dir <ops_dir>/runs/w19c_receipts \
  --generations 5 \
  --alpha 0.05
```
