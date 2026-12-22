# Three-Way Topology Race CLI (`scripts/topology_race.py`)

Addendum V (Epic `#1227`) harness comparing three orchestration topologies on equal budgets, rotated run order, isolated per-contestant state, and anonymized judge scoring.

## Topologies
- `fractalpus_4tier`: 4-tier hierarchy with delegation, recovery, and coordination overhead.
- `flat_dag_successor`: direct claim/patch/integrate route aligned with `#1399` (`benchmarks/anti_fractalpus_sim.py`).
- `heterarchy`: overlapping local decision leases with TTL and authority transfer (`__exit__` context manager). Gracefully imports `scripts/heterarchy_lease.py` when present; otherwise uses its pure-stdlib `DecisionLease` adapter.

## Usage
```powershell
# Run full race + emit #1403/#1398 feedback JSON
$env:PYTHONPATH=""
python scripts/topology_race.py --topology all --scenario all --state-dir .ops/topology_race --feedback-json .ops/topology_race/feedback.json

# Resume from checkpoint (zero duplicate work)
python scripts/topology_race.py --topology all --scenario all --state-dir .ops/topology_race --resume

# Heterarchy authority-transfer ablation
python scripts/topology_race.py --topology heterarchy --scenario crash_coronation --disable-authority-transfer
```

## Scenarios
- `rehearsal_1389_1404` (**REHEARSAL — excluded from scored holdouts**): reconstructs shortening `pcp/levels/l2.md` where a test checks for the literal `swarm{action:"add"`.
- `disjoint_fixes`, `coupled_changes`, `mixed_emergent`: scored benchmark scenarios.
- `crash_coronation`: interrupts the lease holder, delivers its late decision after reassignment, verifies exactly one valid decision survives, unrelated work continues, and the council dissolves.

## Honesty Guarantees
- `evidence_mode` is strictly `"simulated"` unless real worker invocations, real diffs, and independent test runs occurred.
- If `heterarchy` finishes third overall, the first line of the text report explicitly states: `RESULT: heterarchy finished THIRD (3rd of 3).`
