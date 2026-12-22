# Dispatch-Time Topology Router (`scripts/dispatch_topology_router.py`)

Pure-stdlib CLI tool implementing **Addendum V** (`#368` / `#1227`): feed real blind-eval race outcomes back into a JSONL calibration ledger to recommend which org topology (`flat_dag_successor`, `fractalpus_4tier`, or `heterarchy`) to hire at dispatch time.

No historical race outcomes are hardcoded or seeded in code.

## Subcommands

### 1. `predict`
Recommends a topology using **only** dispatch-time features:
- `--files` (int): number of files in scope
- `--shared-contracts` (int): number of shared interfaces/contracts
- `--prior-art-hit` (flag): whether prior art was found
- `--estimated-steps` (int): estimated implementation steps
- `--risk` (`low` | `medium` | `high`)
- `--features-json` (optional): JSON object, `@path`, or `-` (stdin)
- `--ledger` (optional): JSONL ledger path for calibration
- `--json`: pretty-print JSON output

Outputs:
- `topology`: `flat_dag_successor` | `fractalpus_4tier` | `heterarchy`
- `confidence`: float
- `rule_id` & `rationale`: explicit rule citation (no vibes)
- `prediction_overhead_ms`: measured router overhead
- `sample_size_honesty`: `"low_confidence_few_samples"` when ledger has `< 10` real races, otherwise `"calibrated_sufficient_samples"`

### 2. `record`
Appends a blind-eval race outcome record to an explicit JSONL ledger:
```bash
python scripts/dispatch_topology_router.py record \
  --ledger races.jsonl \
  --task-id 1413 \
  --features-json '{"files": 1, "shared_contracts": 0, "prior_art_hit": true, "estimated_steps": 8, "risk": "low"}' \
  --outcomes-json '{"flat_dag_successor": 103.6, "fractalpus_4tier": 152.39, "heterarchy": 222.268}' \
  --json
```

### 3. `evaluate`
Evaluates dispatch-time predictions (zero leakage) against all recorded races in `--ledger`, reporting:
- `total_races`
- `hit_rate`
- `avg_regret_seconds` (vs oracle winner)
- `per_topology_wins`
- `sample_size_honesty`
- `records_evaluated`

## Zero-Leakage Rule
Both `predict` and `record` strictly reject post-hoc outcome fields inside dispatch-time `features`, including:
`elapsed_seconds`, `winner`, `rank`, `outcomes`, `pass_rate`, `regret_seconds`, `actual_topology`, `duration_seconds`, `latency_seconds`, `oracle_winner`, `oracle_elapsed_seconds`, `score`, `scores`, `metrics`, `results`, `race_outcomes`.

Unexpected CLI flags in `predict` are also rejected with a non-zero exit code.

## `#1413` Example Verification
Using `#1413` numbers (`flat_dag_successor` `103.6s` 1st, `fractalpus_4tier` `152.39s` 2nd, `heterarchy` `222.268s` 3rd) in a temporary ledger:
```bash
python scripts/dispatch_topology_router.py evaluate --ledger races.jsonl --json
```
Reports `hit_rate: 1.0`, `avg_regret_seconds: 0.0`, `per_topology_wins: {"flat_dag_successor": 1, "fractalpus_4tier": 0, "heterarchy": 0}`, and `sample_size_honesty: "low_confidence_few_samples"`.
