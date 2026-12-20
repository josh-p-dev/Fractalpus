# Fractalpus CUL Lab & Offline Verification

Offline visualization and verification tooling for **Cross-Agent Transfer (`cul`)** traces using the `trace-v1` and `predict-v1` wire contracts.

## 1. Quick Verification Commands

Run from the repository root:

```bash
node docs/cul/check.mjs --self-test
node docs/cul/replay-tests/run_replay_tests.mjs
```

- `check.mjs --self-test`: validates the `trace-v1` / `predict-v1` validator logic against built-in positive and negative cases.
- `run_replay_tests.mjs`: runs offline replay parity checks across fixtures to confirm validator-vs-viewer agreement.

## 2. Opening the Offline Lab

Open `docs/cul/Fractalpus-CUL-Lab.html` locally in any modern browser.
- **Zero network access**: runs completely offline under a strict CSP (`default-src 'none'; connect-src 'none'`).
- **Loading traces**: use the file controls to load a `trace-v1` NDJSON file and an optional `predict-v1` JSON sidecar. Both are parsed strictly as inert data.
- **Built-in demos** (kept clearly separated):
  - **Cross-Agent Transfer Demo**: structured multi-agent handoff trace demonstrating `transfer` linkage and verification.
  - **Illustrative Seed Demo**: minimal synthetic walkthrough for exploring the timeline and state transitions.
- **Keyboard shortcuts**:
  - `ArrowLeft` / `ArrowRight`: step backward / forward one event.
  - `Home` / `End`: jump to the first / last event.
  - `Space`: play / pause timeline playback.

## 3. Wire Contracts (`trace-v1` & `predict-v1`)

### `trace-v1` (UTF-8 NDJSON, no BOM, one run per file, JSON Schema 2020-12)

Every line MUST contain the **exact 16 keys**:

| Key | Role |
|---|---|
| `v` | Schema version (`trace-v1`) |
| `run` | Run identifier (constant within a file) |
| `seq` | Strictly monotonic sequence number |
| `t_us` | Timestamp in microseconds |
| `source` | Event origin (e.g. `sim`, `qt`, `win_fixture`) |
| `agent` | Acting agent identifier |
| `task` | Task identifier |
| `seat` | Seat / slot identifier |
| `epoch` | Epoch counter |
| `scene` | Scene identifier |
| `target` | Target identifier |
| `branch` | Branch identifier |
| `approval` | Approval linkage reference (or `null` where unused) |
| `kind` | One of the 7 event kinds below |
| `ref` | Prior-event linkage reference (or `null` where unused) |
| `reason` | Structured reason string (or `null` where unused) |

#### Event Kinds (7)

| `kind` | Required Linkage | Key Invariants |
|---|---|---|
| `observe` | `ref: null`, `approval: null`, `reason: null` | Establishes observed state for subsequent choices/actions. |
| `approve` | `ref` -> prior `observe`, `approval: null` (or self-id per schema), `reason` optional/null | Records an approval event for a specific run/task/branch context. |
| `dispatch` | `ref` -> prior `observe`/`approve`, `approval` -> matching `approve`, `reason: null` | Dispatches an action; remains unresolved until matched by `verify` or `block`. |
| `verify` | `ref` -> prior `dispatch`, `approval` matching dispatch if required, `reason` per outcome | Independent confirmation closing a prior `dispatch`. |
| `block` | `ref` -> prior event, `approval` per context, `reason` non-empty | Explicitly records a blocked transition or gate failure. |
| `yield` | `ref` -> prior event, `approval` per context, `reason` non-empty | Releases ownership/seat cleanly without completion. |
| `transfer` | `ref` -> prior event, `approval` per context, `reason` non-empty | Hands off task/seat ownership across agents/epochs. |

### `predict-v1` (JSON sidecar)

Must contain the **exact 4 keys**:

| Key | Constraint |
|---|---|
| `v` | Schema version (`predict-v1`) |
| `run` | Must match the paired `trace-v1` `run` |
| `observe` | Reference to an `observe` event in the trace |
| `choices` | Array of `1..8` objects `{ branch, target, expect }` with **distinct** `branch` values |

### Outcome Distinction

- **`wrong_effects`**: transport-valid trace, but the observed/verified outcome fails the expected gate.
- **`unresolved_dispatches`**: transport-valid trace containing one or more `dispatch` events without a closing `verify`.
- **Transition rejection**: invalid event structure, missing/extra keys, broken `ref`/`approval` linkage, or violated sequence/invariant rules.

## 4. Honest Limits & Non-Claims

- **Time & Evidence Sources**:
  - `sim`: simulated clock and synthetic events.
  - `qt`, `win_fixture`: measured runtime callbacks from test harnesses.
  - `verify`: independent confirmations of prior dispatches.
- **No Unfounded Inference**: the lab and validator never infer pointer trajectories, pixel evidence, or physical throughput from missing fields.
- **Approvals Are Not Replay Authorization**: recorded `approve` events document historical trace state only and never authorize live or automated replay.

## 5. Rust Producer Interop Workflow (`W11-N`)

1. Place producer-emitted `trace-v1` NDJSON files (and optional `predict-v1` sidecars) under `docs/cul/fixtures/`.
2. Include a companion provenance metadata JSON alongside each fixture recording:
   - git SHA
   - exact command used to generate the trace
   - environment summary
3. Run both verification commands to confirm validator-vs-viewer parity:

```bash
node docs/cul/check.mjs --self-test
node docs/cul/replay-tests/run_replay_tests.mjs
```

## 6. Rollback Condition

All changes in this workstream are strictly scoped to `docs/cul/**`. To roll back, revert the `W11-O-2` commit or PR.
