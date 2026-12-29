# Borax Anti-Stub & Anti-Theater Enforcer ("The Borax Alarm")

The **Borax Anti-Stub & Anti-Theater Enforcer** is a pure-stdlib mechanical audit (`scripts/borax_stub_audit.py`) paired with runtime honesty enforcement in `fractalpus/self_host_dogfood.py`. Its purpose is to make *dead shelfware*, *production stubs*, *synthetic theater*, and *unregistered hooks* mechanically visible and CI-failable rather than hidden behind green unit tests.

---

## 1. Architecture Overview

The enforcer operates across two complementary layers:

1. **Static Reachability & Stub Auditor (`scripts/borax_stub_audit.py`)**
   - Pure Python 3.10+ standard library, zero third-party dependencies.
   - Discovers production Python modules under `fractalpus/` (excluding `__init__`, `__main__`, `_build_backend`, `errors`, `self_host_dogfood`, and test paths).
   - Walks non-`TYPE_CHECKING` imports via AST from real production entrypoints:
     - `scripts/fractalpus_cli.py`
     - `fractalpus/cli.py`
     - `scripts/org_bus*.py`
     - registered `hooks/*.py` (referenced in `hooks.json` / `.claude-plugin/hooks.json`, or transitively imported by a registered hook)
   - Scans Python production code and entrypoints for active `NotImplementedError` raises and stub/placeholder handler dicts, and scans Rust source under `crates/fractalpus-ghost-hands/src` (after stripping comments and `#[cfg(test)]` blocks) for mock-only `*Client` traits.
   - Scans dogfood/benchmark modules for `live_verified` claims paired with synthetic fixture markers without provenance guards.
   - Cross-checks `hooks/*.py` against `hooks.json` and `.claude-plugin/hooks.json`, including transitive helper imports from registered hooks.
   - Outputs a deterministic `BoraxAuditReport` (schema v1.0) with a per-module `wiring_scorecard`, structured `alarms`, and rollup `summary`.

2. **Runtime Honesty Guard (`fractalpus/self_host_dogfood.py`)**
   - Enforces the Honesty Ladder at dataclass construction time inside `EngineStageReceipt.__post_init__` via `validate_stage_honesty(receipt)`.
   - Prevents any dogfood stage from claiming `live_verified=True` when its `evidence_class` is non-live.

---

## 2. Runtime Honesty Semantics (`fractalpus/self_host_dogfood.py`)

All four contract elements are **live in `fractalpus/self_host_dogfood.py`**:

### `evidence_class: EvidenceClass`
A `Literal` field on `EngineStageReceipt` (default: `"synthetic_smoke"`) constrained to `EVIDENCE_CLASSES`:

| Value | Category | Allowed with `live_verified=True`? |
|---|---|---|
| `"live_external_receipt"` | Live | Yes |
| `"live_local_os_or_fs"` | Live | Yes |
| `"synthetic_smoke"` | Non-live (`NON_LIVE_EVIDENCE_CLASSES`) | **No** (raises `SyntheticTheaterViolationError`) |
| `"mock_only"` | Non-live (`NON_LIVE_EVIDENCE_CLASSES`) | **No** (raises `SyntheticTheaterViolationError`) |
| `"degraded"` | Non-live (`NON_LIVE_EVIDENCE_CLASSES`) | **No** (raises `SyntheticTheaterViolationError`) |

An unrecognized value raises `ValueError`.

### `synthetic_smoke_ok: bool`
A boolean field on `EngineStageReceipt` (default: `False`) recording whether the stage's local/synthetic smoke execution succeeded independently of whether it produced live-verified evidence.

### `provenance_summary: str`
A human-readable string field on `EngineStageReceipt` (default: `""`) documenting the exact source of evidence for the stage (for example, whether real trace records were loaded from `cognitive_traces.jsonl` or whether deterministic seed traces were used, and whether `live_mode=False` suppressed `live_verified`).

### `SYNTHETIC_THEATER_VIOLATION`
Defined as `SYNTHETIC_THEATER_ERROR_CODE = "SYNTHETIC_THEATER_VIOLATION"`. When `validate_stage_honesty(receipt)` detects `receipt.live_verified and receipt.evidence_class in NON_LIVE_EVIDENCE_CLASSES`, it raises `SyntheticTheaterViolationError` prefixed with `SYNTHETIC_THEATER_VIOLATION:`.

---

## 3. Mechanical Alarm Classes

| Alarm Class | Severity | What It Detects |
|---|---|---|
| `DEAD_SHELFWARE_ENGINE` | `P0` for core compounding engines (`skill_compiler`, `trace_jit`, `evolve_engine`, `blackboard_g1`, `cognitive_profiler`, `federated_tablets`); `P1` otherwise | A production module under `fractalpus/` has 0 reachability from any real production entrypoint. |
| `STUB_HANDLER_IN_PROD` | `P0` | (a) Active non-abstract Python function raises `NotImplementedError` (exempt strictly for `@abstractmethod`/`@overload` methods and `Protocol` class declarations — concrete methods inside `ABC` subclasses are flagged); (b) `handler` / `*_handler` keyword passes a stub/placeholder dict (`stub`, `placeholder`, `mock`, `not_implemented`, `todo`, or `"escalated": True`); (c) Rust `*Client` trait in `crates/fractalpus-ghost-hands/src` is implemented only by mock struct(s). |
| `SYNTHETIC_THEATER_LIVE_CLAIM` | `P0` | A function in `fractalpus/self_host_dogfood.py` or a `*dogfood*.py`/`*bench*.py` file passes non-false/non-`None` `live_verified` either alongside a non-live `evidence_class` literal (`"synthetic_smoke"`, `"mock_only"`, `"degraded"`) or alongside a synthetic fixture marker (`wal-hygiene-001`, `DEFAULT_SEED_SCARS`, `isolated_control_plane_simulated`, `deterministic_seed`) unconditionally `True` or without a provenance guard (`evidence_class`, `provenance`, `is_live_external`, `live_external_receipt`, `live_local_os_or_fs`). Explicit `live_verified=False` / `live_verified=None` is allowed. |
| `HOOK_UNREGISTERED_IN_MANIFEST` | `P1` | A non-test, non-private hook script in `hooks/*.py` is neither referenced in `hooks.json` / `.claude-plugin/hooks.json` nor transitively imported by a registered hook. |

---

## 4. CLI, Python API, and `org_vitals.py` Integration Contract

### CLI Usage
```bash
python -B scripts/borax_stub_audit.py [--repo-root .] [--json] [--strict] [--fail-on-p0]
```

- `--repo-root`: Repository root to audit (default: `.`). Fails closed with exit `2` (and error on `stderr`) if the target does not exist, is not a directory, or yields zero scannable files.
- `--json`: Emit the full `BoraxAuditReport` JSON document instead of the human summary.
- `--strict`: Exit `1` if any `P0` or `P1` alarm exists.
- `--fail-on-p0`: Exit `1` if any `P0` alarm exists.

### Python API
```python
from pathlib import Path
from scripts.borax_stub_audit import (
    BoraxAlarm,
    BoraxAuditReport,
    EngineWiringEntry,
    run_borax_stub_audit,
)

report = run_borax_stub_audit(Path("."))
payload = report.to_dict()
```

### `org_vitals.py` & CI Integration
- **Live `org_vitals.py --assert-live` Integration:** `scripts/org_vitals.py` invokes `run_borax_stub_audit(repo_root).to_dict()["summary"]` to surface `borax_stub_audit` summary metrics (`wired_live` / `partially_wired_stub` / `dead_shelfware`, `total_alarms`, `p0_count`, `p1_count`, `alarms_by_class`) and emits a `CRITICAL` alarm when `p0_count > 0` under `--assert-live`.
- **CI Gate (`.github/workflows/ci.yml` — `Fast gate`):** Runs `python -B scripts/borax_stub_audit.py --repo-root . --fail-on-p0` to fail fast on any `P0` stub, synthetic theater, or dead shelfware alarm.

---

## 5. Brutal Honesty Live Scorecard

Captured live from `python -B scripts/borax_stub_audit.py --repo-root . --json` (schema v1.0):

| Metric | Count |
|---|---|
| `total_modules` | **33** |
| `wired_live` | **11** |
| `partially_wired_stub` | **0** |
| `dead_shelfware` | **22** |
| `total_alarms` | **25** |
| `p0_count` | **6** |
| `p1_count` | **19** |

Alarms by class:
- `STUB_HANDLER_IN_PROD`: **1**
- `SYNTHETIC_THEATER_LIVE_CLAIM`: **0**
- `HOOK_UNREGISTERED_IN_MANIFEST`: **2**
- `DEAD_SHELFWARE_ENGINE`: **22**

### `PARTIALLY_WIRED_STUB` Findings (0)
None.

### `SYNTHETIC_THEATER_LIVE_CLAIM` Findings (0)
None. `fractalpus/self_host_dogfood.py` gates `live_verified` with `evidence_class` and `validate_stage_honesty`.

### `STUB_HANDLER_IN_PROD` Findings (1)
| Severity | Path | Line | Symbol | Finding |
|---|---|---|---|---|
| P0 | `crates/fractalpus-ghost-hands/src/perception/vision_adapter.rs` | 144 | `VisionClient` | Rust trait `VisionClient` is implemented only by mock struct(s) (`LocalMockVisionClient`) in production code. |

### `HOOK_UNREGISTERED_IN_MANIFEST` Findings (2)
| Severity | Path | Line | Symbol | Finding |
|---|---|---|---|---|
| P1 | `hooks/dogfood_telemetry_hook.py` | 1 | `dogfood_telemetry_hook` | Not registered in `hooks.json` and not imported by any registered hook. |
| P1 | `hooks/wire_lexicon_guard.py` | 1 | `wire_lexicon_guard` | Not registered in `hooks.json` and not imported by any registered hook. |

### `DEAD_SHELFWARE` / `DEAD_SHELFWARE_ENGINE` Findings (22)
| Severity | Module | Path |
|---|---|---|
| P0 | `fractalpus.blackboard_g1` | `fractalpus/blackboard_g1.py` |
| P0 | `fractalpus.cognitive_profiler` | `fractalpus/cognitive_profiler.py` |
| P0 | `fractalpus.federated_tablets` | `fractalpus/federated_tablets.py` |
| P0 | `fractalpus.skill_compiler` | `fractalpus/skill_compiler.py` |
| P0 | `fractalpus.trace_jit` | `fractalpus/trace_jit.py` |
| P1 | `fractalpus.budget.ledger` | `fractalpus/budget/ledger.py` |
| P1 | `fractalpus.bus_contract` | `fractalpus/bus_contract.py` |
| P1 | `fractalpus.config_loader` | `fractalpus/config_loader.py` |
| P1 | `fractalpus.ghost_hands.element_store` | `fractalpus/ghost_hands/element_store.py` |
| P1 | `fractalpus.ghost_hands.modality_router` | `fractalpus/ghost_hands/modality_router.py` |
| P1 | `fractalpus.ghost_hands.native_bridge` | `fractalpus/ghost_hands/native_bridge.py` |
| P1 | `fractalpus.ghost_hands.pool_scheduler` | `fractalpus/ghost_hands/pool_scheduler.py` |
| P1 | `fractalpus.ghost_hands_pool` | `fractalpus/ghost_hands_pool.py` |
| P1 | `fractalpus.evolve_calibration` | `fractalpus/evolve_calibration.py` |
| P1 | `fractalpus.gh_board` | `fractalpus/gh_board.py` |
| P1 | `fractalpus.infra.resilience` | `fractalpus/infra/resilience.py` |
| P1 | `fractalpus.migrations` | `fractalpus/migrations.py` |
| P1 | `fractalpus.modality_router` | `fractalpus/modality_router.py` |
| P1 | `fractalpus.org_bus` | `fractalpus/org_bus.py` |
| P1 | `fractalpus.pivot_controller` | `fractalpus/pivot_controller.py` |
| P1 | `fractalpus.quorum_policy` | `fractalpus/quorum_policy.py` |
| P1 | `fractalpus.wire_protocol` | `fractalpus/wire_protocol.py` |

### Concise Remediation Map (W18-A..M)
- **Core compounding engines (5 P0 `DEAD_SHELFWARE_ENGINE`):** `blackboard_g1`, `cognitive_profiler`, `federated_tablets`, `skill_compiler`, `trace_jit` — wire into live CLI/org entrypoints (W18-A..M compounding wiring lanes).
- **Production Rust stub (1 P0 `STUB_HANDLER_IN_PROD`):** `VisionClient` in `crates/fractalpus-ghost-hands/src/perception/vision_adapter.rs` — add a non-mock production `impl VisionClient` or remove mock-only fallback from production builds.
- **Unregistered hooks (2 P1 `HOOK_UNREGISTERED_IN_MANIFEST`):** `hooks/dogfood_telemetry_hook.py` and `hooks/wire_lexicon_guard.py` — register in `hooks.json` / `.claude-plugin/hooks.json` or remove if superseded.
- **Remaining shelfware modules (17 P1 `DEAD_SHELFWARE_ENGINE`):** `budget.ledger`, `bus_contract`, `config_loader`, `ghost_hands.*`, `cul_pool`, `evolve_calibration`, `gh_board`, `infra.resilience`, `migrations`, `modality_router`, `org_bus`, `pivot_controller`, `quorum_policy`, `wire_protocol` — wire into live production entrypoints (`fractalpus/cli.py` or `scripts/org_bus*.py`) or prune dead code under W18-A..M.
