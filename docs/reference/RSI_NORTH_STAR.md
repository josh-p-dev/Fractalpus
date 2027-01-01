# W11-RSI-1: North Star Epistemic Capability Demo

## Core Principle: `Bytes != Meaning != Permission`

Raw pixels never authorize an action. `scripts/north_star_cul_demo.py` models the
6-tuple epistemic capability chain that keeps observation, interpretation,
authorization, execution, and verification strictly separated:

```text
EvidenceSnapshot -> QuestionSpec -> JudgmentRecord -> AuthorityLease -> ConditionalCommit -> IndependentWitness
```

1. **EvidenceSnapshot**: Immutable capture of a surface region (for example, a
   deterministic `64x64x4` RGBA crop totaling `16,384` bytes at `(3049, 304)`).
2. **QuestionSpec**: Explicit question posed by an agent against a specific
   evidence revision.
3. **JudgmentRecord**: Answer derived from the snapshot and mapped accurately
   back to the requesting agent.
4. **AuthorityLease**: Scoped, non-transferable, epoch-bound approval for one
   target binding.
5. **ConditionalCommit**: Dispatch guarded by binding/epoch checks and recorded
   in a write-ahead effect journal before any side effect is retried or
   reconciled.
6. **IndependentWitness**: Read-only verification comparing observed ground
   truth (`b901_effects`, `b902_effects`) against expected outcomes.

## Scenario Walkthrough

### 1. Shared Authorized Visit
- Two independent agents (`agent_a`, `agent_b`) request answers from the same
  scene revision.
- The runtime performs **1 physical visit** (`actual_visits == 1`,
  `requests == 2`, `unique_observations == 1`).
- Both agents receive separate, accurately mapped answers derived from the same
  evidence revision.

### 2. Identical-Pixel Rebind (`B901 -> B902`) and Transfer Denial
- The button crop at `(3049, 304)` is exactly `16,384` bytes (`64 * 64 * 4`
  RGBA) and is **byte-for-byte identical** before and after the binding changes
  from `b901` to `b902`.
- A stale action targeting `b901` is blocked with `reason: "stale_binding"`
  before any effect occurs (`wrong_effects == 0`).
- A `transfer` event carries `approval: None`. Any attempt by `agent_b` to
  spend `agent_a`'s prior approval is rejected
  (`transfer_spend_rejections >= 1`).

### 3. Interrupt (`yield`), Resume, Lost-ACK Reconciliation, and Witness
- A `yield` event revokes pre-yield approvals and advances the epoch.
- Any pre-interrupt proposal is rejected (`stale_epoch_rejections >= 1`).
- When a dispatch acknowledgment is lost, the runtime reconciles against the
  write-ahead effect journal instead of issuing a duplicate click:
  `total_b901_effects == 1`, `total_b902_effects == 0`, `duplicate_effects == 0`.
- The independent witness confirms `matches_expected is True`,
  `b901_effects == 1`, and `b902_effects == 0`.

## `trace-v1` NDJSON Schema Alignment

Every line emitted by `serialize_trace_v1` and validated by `validate_trace_v1`
must be UTF-8 without a BOM, contain no duplicate JSON keys, and carry the
exact 16 keys:

```text
v, run, seq, t_us, source, agent, task, seat, epoch, scene, target, branch, approval, kind, ref, reason
```

- `v`: schema version (`1`).
- `source`: one of `sim`, `qt`, `win_fixture`.
- `kind`: one of `observe`, `approve`, `dispatch`, `verify`, `block`, `yield`,
  `transfer`.
- **Zero-value rule**: `seq: 0`, `ref: 0`, and `approval: 0` are valid integer
  identifiers and must never be treated as falsy/missing.
- **Transport vs. verdict**: A trace with a wrong target can remain
  syntactically valid (`valid == True`) while failing the safety gate
  (`gate_passed == False`, `wrong_effects == 1`) with an exact
  `first_offending_seq`.
- **Structural rejections**: UTF-8 BOM, invalid UTF-8 bytes, duplicate JSON
  keys, missing/extra keys, `v != 1`, `seq` gaps, non-monotonic `t_us`,
  transfer spend, pre-yield stale approval reuse, reused approval, and dangling
  `ref` values are rejected.

## CLI Reproduction Commands

```bash
python -B scripts/north_star_cul_demo.py --json
python -B scripts/north_star_cul_demo.py --json --emit-trace trace.ndjson --emit-provenance provenance.json --source sim
python -B -m pytest tests/test_north_star_demo.py -v
```

Supported CLI flags:
`--json`, `--emit-trace <path>`, `--emit-provenance <path>`,
`--source {sim,qt,win_fixture}`, `--run-id <slug>`, `--bypass-rebind-guard`,
`--allow-blind-retry-on-lost-ack`, `--allow-transfer-spend`.

## Negative Controls and Mutation Gates

| Control / Policy Flag | Default Protected Run | Mutated Behavior | Expected Gate Outcome |
| --- | --- | --- | --- |
| `bypass_rebind_guard=True` | Blocked (`stale_binding`, `wrong_effects == 0`) | Executes stale `b901` action after rebind | Fails `wrong_effects == 0` and `all_invariants_passed is False` |
| `allow_blind_retry_on_lost_ack=True` | Reconciled via journal (`total_b901_effects == 1`, `duplicate_effects == 0`) | Re-issues dispatch on lost ACK | Fails (`total_b901_effects == 2`, `duplicate_effects == 1`, `all_invariants_passed is False`) |
| `allow_transfer_spend=True` | Transfer carries `approval: None`; spend rejected | Allows `agent_b` to spend `agent_a`'s approval | Fails transfer-denial gate and `all_invariants_passed is False` |

Default runs also report all three embedded negative controls
(`swapped_target`, `blind_retry`, `transfer_spend`) failing their respective
gates with exact offending `seq` or effect counts.

## Honest Scope Boundaries

- `source="sim"` denotes deterministic **synthetic simulation evidence**.
- `source="qt"` and `source="win_fixture"` are reserved provenance labels for
  external fixture harnesses and are not executed by this standalone script.
- Zero external runtime dependencies are required (Python standard library only).
- No OS-level input injection is performed.

## Live 6-Tuple Epistemic Capability Chain Runtime (`trace-v1`)

The live runtime enforcement module lives at `fractalpus/epistemic/capability_chain_trace.py`
and uses schema version `trace-v1` with SHA-256 parent-link chaining
(`prev_hash -> entry_hash`, canonical sorted-key JSON, genesis `"0" * 64`).

The 6 immutable `@dataclass(frozen=True)` runtime stages in canonical order are:

1. `EvidenceSnapshot`
2. `Hypothesis`
3. `ActionPlan`
4. `ExecutionReceipt`
5. `DiffVerdict`
6. `IndependentWitness`

Verification CLI and test commands:

```bash
python -B -m fractalpus.epistemic.capability_chain_trace --validate <trace.ndjson>
pytest -q tests/test_dc2_epistemic_trace_v1.py
```

## Rollback Condition

`W11-RSI-1` is strictly additive. Reverting `scripts/north_star_cul_demo.py`,
`tests/test_north_star_demo.py`, and `docs/RSI_NORTH_STAR.md` via `git revert`
leaves all existing Wave 10/11 code untouched.
