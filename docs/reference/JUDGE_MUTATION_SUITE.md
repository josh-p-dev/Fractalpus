# Judge Mutation Suite (`#368` / `#1442`)

> Addendum VI #3 — mutation-testing the evaluator itself so every architecture's defining mechanism is proven load-bearing.

## Purpose

A passing benchmark only matters if the judge actually catches broken mechanisms. The judge mutation suite deliberately breaks each architecture's defining mechanism and proves the evaluator **fails closed** whenever that mechanism is necessary.

## Zero On-Disk Source Mutation Guarantee

All mutants are injected at test time via:

- `monkeypatch`
- subclassing
- in-memory `EventLog` / dataclass perturbation
- isolated `tmp_path` copies

Repo source files under `scripts/` are **never** modified on disk.

## Core Mutants

| # | Mutant | Target | Mutation Mechanism | Expected Evaluator Detection |
| - | ------ | ------ | ------------------ | ---------------------------- |
| 1 | `transfer_if_stronger_disabled` | `scripts/heterarchy_lease.py` | Monkeypatch `transfer_if_stronger` to return `False` (Addendum VI bug) | Detects missing `A -> B` transfer and missing late-decision rejection |
| 2 | `stale_owner_accepted` | `scripts/heterarchy_lease.py` / `scripts/heterarchy_replay.py` | Stale/expired owner submits a late decision | Replay auditor flags `late_decision_accepted` / `expired_unresolved_lease` and exits `1` under `--strict` |
| 3 | `missing_council_dissolved` | `scripts/heterarchy_replay.py` | Drop `council_dissolved` from a resolved event log | Replay auditor flags `unclosed_lease`, clears `last_manager_unnecessary_at`, and exits `1` under `--strict` |
| 4 | `missing_causal_link_gating` | `scripts/octopus_cycle.py` | Disable `causal_link_to_c` check in a `tmp_path` copy of `octopus_cycle.py` | Catches the false causal claim and missing `REFUSED:` line |
| 5 | `race_judge_false_positive_pass` | `scripts/live_topology_race.py` | Mutate `AcceptanceResult.passed` to return `True` on failing probes | Kills the silent false-positive pass and confirms `_build_report()` returns `winner: None` when no contestant passes |

## Kill-Rate Contract

- **5 / 5 (100%)** mutants killed is required for CI pass.
- Any surviving mutant means the evaluator has a blind spot and fails the suite.

## Verification

```powershell
pytest -q tests/test_judge_mutation.py
python scripts/anti_theater_guard.py --repo-root . --strict
```
