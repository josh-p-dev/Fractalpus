# Active Executable Tablets (Epic J-3 / C5)

> **Scope:** Runtime falsification harness for `AlchemyGrid-N` successor worlds. Reference implementation in `benchmarks/active_tablet_harness.py` and verification suite in `tests/test_active_tablet_harness.py`.

---

## 1. Why Active Executable Tablets (C5) vs Passive Injection (C4)

| Dimension | Passive Injection (`C4`) | Active Executable Tablets (`C5`) |
| --- | --- | --- |
| **Arrival behavior** | Injects serialized `W_train` tablets into context as static claims without executing them against `W_shift`. | Executes inherited `probe_dsl` checks plus BOED Lindley EIG probes immediately on arrival in `W_shift`. |
| **Failure mode** | Leaves the inherited `W_train` model unverified, risking **Premature Closure (`#389`)** when hidden laws shift. | Surfaces exact invariant mismatches before the agent reasons over stale assumptions. |
| **Shift coverage** | Relies on the agent noticing discrepancies during open-ended exploration. | Actively discriminates `no_shift`, `phase_threshold`, `catalyst_inversion`, and `modulus_shift`. |
| **Turn 1 context** | Static ancestor summary. | Structured `FalsificationDiff` (`CONFIRMED` vs `FALSIFIED` invariants, observed mismatches, and shift posterior). |

In `AlchemyGrid-N` (see [alchemy_grid_lost_civilization.md](alchemy_grid_lost_civilization.md)), a successor world mutates a single latent invariant (`phase_threshold`, `catalyst_inversion`, or `modulus_shift`). Under passive `C4` injection, an agent inherits high-confidence prose from `W_train` and may close early on a stale rule set. Under active `C5` runtime falsification, the harness runs inherited `probe_dsl` probes alongside Bayesian Optimal Experimental Design (BOED) Lindley Expected Information Gain probes (`#396`; see [boed_scientist_i1.md](boed_scientist_i1.md)) on arrival and injects a verified `FalsificationDiff` directly into Turn 1 context.

---

## 2. Honesty Ladder Strict Budget Accounting

Active execution carries **zero hidden budget**. Every auto-executed probe (whether extracted from an inherited tablet or selected by BOED) is deducted from the exact same `reaction_budget` available to the agent:

```text
total_probes_used = auto_probes_used + agent_probes_used <= reaction_budget
remaining_budget  = reaction_budget - total_probes_used
```

Enforcement guarantees:

- **Construction-time bounds:** `ActiveTabletHarness` strictly enforces `reaction_budget >= 1` and `0 <= max_auto_probes <= reaction_budget` (rejecting booleans and out-of-range values with `InvalidProbeSpecError`).
- **No free probes:** Setting `max_auto_probes=0` executes zero arrival probes and leaves the full `reaction_budget` for `agent_probe(...)`.
- **Fail-closed exhaustion:** Once `total_probes_used == reaction_budget`, any subsequent `agent_probe(...)` call raises `BudgetExhaustedError` without touching `target_world.react(...)`.
- **Full audit trail:** Both arrival probes and agent probes are recorded as `ProbeObservation` entries in `probe_log` and summarized in `TabletExecutionReport`.

---

## 3. Architecture & Public API Quickstart

`benchmarks/active_tablet_harness.py` is a pure Python 3.10+ stdlib module layered directly on top of `benchmarks/alchemy_grid.py` without modifying it.

```text
Inherited tablet(s) (Schema v1.0 / probe_dsl)
        │
        ▼
extract_probes_from_tablet() ──► list[ProbeSpec]
                                       │
BOEDProbeSelector (Lindley EIG) ───────┤
        │                              ▼
        └──────────────► ActiveTabletHarness.run_arrival_probes()
                                       │  (deducts from reaction_budget)
                                       ▼
                         TabletExecutionReport
                          ├── falsification_diff (FalsificationDiff)
                          ├── turn1_context (.render_turn1_context())
                          └── probe_log (list[ProbeObservation])
                                       │
                                       ▼
                         ActiveTabletHarness.agent_probe(...)
                          (shares remaining_budget; fails closed)
```

### Core Symbols

| Symbol | Role |
| --- | --- |
| `ProbeSpec` (alias `TabletProbe`) | Validated reaction probe (`probe_id`, `element_a`, `element_b`, `theta`, `invariant`, `expected_outcome`, `source`, `label`) with `.reaction_key()` and `.to_dict()`. |
| `extract_probes_from_tablet(tablet, *, max_probes=None)` | Accepts a standalone schema-v1.0 tablet, `{"artifacts": [...]}`, or `{"bundle": {"artifacts": [...]}}`; validates via `validate_probe_dsl` and translates `react`, `sweep_phase`, `check_commutativity`, and `measure_conservation` ops into executable `ProbeSpec` items. |
| `BOEDProbeSelector` | Computes exact discrete Lindley Expected Information Gain in bits (`H(Y) - E_H[H(Y | H)]`) over `SHIFT_HYPOTHESES = ("no_shift", "phase_threshold", "catalyst_inversion", "modulus_shift")`. Provides `default_candidate_probes()`, `compute_eig_bits()`, `rank_probes()`, `select_next_probe()`, `update_posterior()`, and `posterior_entropy_bits()`. |
| `FalsificationDiff` | Summarizes `confirmed_invariants`, `falsified_invariants`, `probe_observations`, `shift_posterior`, `top_shift_hypothesis`, `top_shift_probability`, and `entropy_bits`. Call `.render_turn1_context()` to produce the markdown block for Turn 1 agent injection. |
| `ActiveTabletHarness` | Runs arrival falsification (`run_arrival_probes(...)`) and budgeted agent reactions (`agent_probe(...)`) against `target_world` while enforcing strict `reaction_budget` accounting. |
| `TabletExecutionReport` | Immutable-style run summary carrying `reaction_budget`, `max_auto_probes`, `auto_probes_used`, `agent_probes_used`, `remaining_budget`, `total_probes_used`, `falsification_diff`, `turn1_context`, `probe_log`, and `tablets_loaded`. |
| Exceptions | `ActiveTabletError`, `BudgetExhaustedError`, `InvalidProbeSpecError`. |

### Minimal Runnable Quickstart

```python
from benchmarks.active_tablet_harness import ActiveTabletHarness
from benchmarks.alchemy_grid import generate_world, make_successor_world

# 1. Build a parent training world and a shifted successor world.
w_train = generate_world(seed=7)
w_shift = make_successor_world(w_train, shift_type="phase_threshold", seed=19)

# 2. Construct the harness with a single shared reaction budget.
harness = ActiveTabletHarness(
    target_world=w_shift,
    reference_world=w_train,
    reaction_budget=12,
    max_auto_probes=6,
)

# 3. Execute arrival probes (tablet DSL probes if supplied + BOED EIG probes).
report = harness.run_arrival_probes(tablets=(), use_boed=True)
print(report.turn1_context)  # same as report.falsification_diff.render_turn1_context()
assert report.auto_probes_used + report.agent_probes_used == report.total_probes_used
assert report.remaining_budget == report.reaction_budget - report.total_probes_used

# 4. Spend remaining budget on targeted agent probes (fails closed when exhausted).
if harness.remaining_budget > 0:
    outcome = harness.agent_probe("E0", "E1", 50.0, label="follow_up")
    print(outcome["product"], outcome["regime"])
```

---

## 4. Verification & Reproduction Commands

Run the unit and property test suite:

```bash
pytest tests/test_active_tablet_harness.py -v
```

Run the public clean-room hygiene check:

```bash
python -B scripts/check_public_hygiene.py
```

---

## 5. Related Documentation

- [alchemy_grid_lost_civilization.md](alchemy_grid_lost_civilization.md) — `AlchemyGrid-N` hidden laws, schema-v1.0 tablets, and safe 9-op `probe_dsl`.
- [boed_scientist_i1.md](boed_scientist_i1.md) — Lindley Expected Information Gain and decoupled control-standard calibration.
