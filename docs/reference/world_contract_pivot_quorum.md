# World Contract, Pivot Controller, Quorum Policy & Calibration Store

Design and usage guide for the four fail-closed, pure Python 3.10+ standard-library governance primitives in `fractalpus`:

- `fractalpus.bus_contract` — immutable org-physics invariants and validated, atomic runtime bounds.
- `fractalpus.pivot_controller` — monotonic, overwrite-proof replanning FSM.
- `fractalpus.quorum_policy` — SHA-256 freshness gate, blind diverse-model quorum ballot, structured-argument policy gate, AST-aware Python integrity scanner, and strict ISO-8601 UTC timestamp parser.
- `fractalpus.evolve_calibration` — append-only, RFC-8259-safe JSONL calibration store with minimum-sample gating and deterministic F1 / Youden's *J* threshold selection.

All four modules have **zero third-party dependencies** and default to **fail-closed** behavior on invalid types, missing data, ambiguity, or policy violations.

---

## 1. Architecture & Threat Model

Autonomous multi-agent orchestration fails in predictable ways when governance checks are advisory, string-based, or permissive. These primitives eliminate six specific anti-patterns at the boundary:

| Anti-Pattern | Failure Mode | Primitive & Defense |
|---|---|---|
| **Silent pivot overwrite** | A baseline synthesis path executes after a pivot has been requested, is replanning, or has already committed a replacement plan, clobbering state. | `PivotController` enforces a strictly monotonic FSM (`RUNNING -> PIVOT_REQUESTED -> REPLANNING -> COMMITTED \| ESCALATED`). Calling `execute_or_pivot()` in-flight raises `RuntimeError`; in `COMMITTED` or `ESCALATED`, baseline synthesis is never invoked. |
| **Rubber-stamp homogeneous voting** | Multiple voters from the same model family agree and manufacture a false consensus. | `QuorumBallot` normalizes `model_family` with `.strip().lower()` and escalates with `homogeneous_model_panel_rejected` when `require_diverse_models=True` and fewer than 2 distinct families voted. |
| **Tie-to-first silent fallback** | Equal vote counts quietly pick whichever option happened to be sorted first or submitted first. | `QuorumBallot.tally()` detects equal top tallies and returns `BallotOutcome.ESCALATE` with `winner=None` and `reason="tie_escalated: ..."`. It also enforces a strict `>` quorum ratio (`top_count / total_votes > quorum_ratio`). |
| **Prompt-injection policy bypass** | Untrusted free-text `context` strings talk an authorization layer into allowing forbidden paths or shell commands. | `PolicyGate.check_path()` and `PolicyGate.check_command()` immediately execute `del context` and inspect only structured arguments (`os.path.realpath` / `commonpath` / `fnmatchcase`, structured `argv` sequences, executable allowlists, shell and metacharacter denials). |
| **Small-sample threshold drift & JSONL corruption** | Updating classification thresholds on a handful of noisy evaluations destabilizes gating; writing Python `NaN` / `Infinity` breaks RFC-8259 JSON parsers. | `CalibrationStore` refuses to update thresholds below `min_samples` (default `20`), quarantines non-finite or out-of-range confidences as `CalibrationStatus.SUSPICIOUS` while preserving `raw_output`, and serializes non-finite floats using `confidence: null` plus `confidence_raw: "nan" \| "inf" \| "-inf"` with `allow_nan=False`. |
| **Stub leakage & loose timestamp parsing** | Concrete functions ship with `pass`, `...`, `NotImplementedError`, or `TODO:`/`FIXME:` markers; naive or non-UTC timestamps silently skew ordering and expiry checks. | `IntegrityCheck.check_python_source()` performs AST-aware inspection (exempting `Protocol` classes, `@overload`, and `@abstractmethod`) plus tokenized comment scanning. `parse_utc_timestamp()` / `validate_utc_timestamp()` reject naive strings, non-UTC offsets, date-only strings, space separators, and surrounding whitespace. |

---

## 2. Architecture Overview

```mermaid
flowchart LR
    subgraph Contract["bus_contract"]
        OPC["OrgPhysicsContract (frozen)"]
        ORB["OrgRuntimeBounds (atomic updates)"]
    end

    subgraph Lifecycle["pivot_controller"]
        PC["PivotController (monotonic FSM)"]
    end

    subgraph Gates["quorum_policy"]
        FG["FreshnessGate (SHA-256)"]
        PG["PolicyGate (path & argv)"]
        IC["IntegrityCheck (AST & UTC)"]
        QB["QuorumBallot (blind, diverse)"]
    end

    subgraph Calib["evolve_calibration"]
        CS["CalibrationStore (append + fsync JSONL)"]
    end

    OPC -->|"tiers, depth, states, layout"| PC
    ORB -->|"max_replan_passes"| PC
    FG -->|"FRESH / STALE / MISSING"| QB
    PG -->|"allowed / denied"| PC
    IC -->|"IntegrityReport & UTC datetime"| FG
    QB -->|"CONSENSUS / ESCALATE"| PC
    PC -->|"outcomes & confidences"| CS
    CS -->|"calibrated threshold (n >= min_samples)"| QB
```

- `bus_contract` defines the static world shape (`OrgPhysicsContract`) and validated mutable execution limits (`OrgRuntimeBounds`).
- `pivot_controller` consumes `OrgRuntimeBounds.max_replan_passes` to guard replanning transitions so baseline execution can never overwrite an active or committed pivot.
- `quorum_policy` provides independent pre-flight gates (artifact freshness, path/command authorization, Python source integrity, strict UTC timestamps) and a blind, diverse-model quorum ballot for contested decisions.
- `evolve_calibration` records evaluator predictions and confusion-matrix outcomes durably to JSONL and recomputes thresholds only when enough accepted samples exist.

---

## 3. Exact API Reference & Usage Examples

### 3.1 `fractalpus.bus_contract`

Pure stdlib contract defining immutable organization physics and mutable, atomically validated runtime bounds.

#### Constants

| Constant | Type | Value |
|---|---|---|
| `DEFAULT_SCHEMA_VERSION` | `str` | `"1.0.0"` |
| `DEFAULT_ALLOWED_RUN_STATES` | `frozenset[str]` | `{"PENDING", "RUNNING", "PIVOT_REQUESTED", "REPLANNING", "COMMITTED", "COMPLETED", "FAILED", "ESCALATED"}` |
| `DEFAULT_REQUIRED_LAYOUT` | `tuple[str, ...]` | `(".ops", "fractalpus", "tests", "docs")` |
| `DEFAULT_ALLOWED_TIERS` | `tuple[str, ...]` | `("L0", "L1", "L2", "L3")` |
| `MAX_ORG_DEPTH` | `int` | `3` |
| `RUNTIME_BOUNDS_LIMITS` | `dict[str, tuple[int, int]]` | `{"max_inflight_tasks": (1, 256), "max_payload_bytes": (1024, 16_777_216), "max_brief_chars": (256, 262_144), "max_replan_passes": (1, 10)}` |

#### `OrgPhysicsContract` (frozen dataclass)

| Field | Type | Default | Constraint |
|---|---|---|---|
| `schema_version` | `str` | `DEFAULT_SCHEMA_VERSION` | Non-empty, stripped string |
| `allowed_run_states` | `frozenset[str]` | `DEFAULT_ALLOWED_RUN_STATES` | Non-empty `frozenset` of non-empty strings |
| `required_layout` | `tuple[str, ...]` | `DEFAULT_REQUIRED_LAYOUT` | Non-empty `tuple` of non-empty strings |
| `allowed_tiers` | `tuple[str, ...]` | `DEFAULT_ALLOWED_TIERS` | Must equal `("L0", "L1", "L2", "L3")` |
| `max_depth` | `int` | `MAX_ORG_DEPTH` | Strict `int` (not `bool`), must equal `3` |

Methods:

- `validate_tier(tier: str) -> bool` — returns `True` iff `tier` is a `str` in `allowed_tiers`.
- `validate_depth(depth: int) -> None` — raises `ValueError` if `depth` is a `bool`, not an `int`, or outside `[0, max_depth]`.
- `validate_state(state: str) -> None` — raises `ValueError` if `state` is not a `str` in `allowed_run_states`.
- `validate_layout(root: Path | str) -> list[str]` — returns missing required directory names relative to `root`.

#### `OrgRuntimeBounds` (dataclass)

| Field | Type | Default | Valid Range (`RUNTIME_BOUNDS_LIMITS`) |
|---|---|---|---|
| `max_inflight_tasks` | `int` | `16` | `[1, 256]` |
| `max_payload_bytes` | `int` | `262_144` | `[1024, 16_777_216]` |
| `max_brief_chars` | `int` | `32_768` | `[256, 262_144]` |
| `max_replan_passes` | `int` | `3` | `[1, 10]` |

Every integer check rejects `bool`, non-`int`, and out-of-range values with `ValueError`. Post-construction attribute assignment is validated via `__setattr__` (raising `ValueError` and preserving the previous value on invalid input), and internal state is synchronized with an `RLock`. Update methods validate **all** keys and values before mutating any attribute (atomic all-or-nothing updates) and reject unknown keys with `ValueError`.

Methods:

- `validate() -> None` — validates all four fields against `RUNTIME_BOUNDS_LIMITS`.
- `diff(other: OrgRuntimeBounds) -> dict[str, tuple[int, int]]` — returns `{field: (self_val, other_val)}` for differing fields; raises `TypeError` if `other` is not an `OrgRuntimeBounds`.
- `apply_updates(**updates: int) -> OrgRuntimeBounds` — atomically validates and applies keyword updates; returns `self`.
- `apply_diff(updates: Mapping[str, int]) -> dict[str, tuple[int, int]]` — atomically validates and applies mapping updates; returns `{field: (old_val, new_val)}` for fields that actually changed; raises `TypeError` if `updates` is not a `Mapping`.
- `to_dict() -> dict[str, int]` — returns a plain dict of the four bound fields.
- `from_dict(data: Mapping[str, Any]) -> OrgRuntimeBounds` *(classmethod)* — rejects non-`Mapping` input and unknown keys with `ValueError`, then constructs and validates.

#### Example

```python
from pathlib import Path
from fractalpus.bus_contract import OrgPhysicsContract, OrgRuntimeBounds

contract = OrgPhysicsContract()
assert contract.validate_tier("L3") is True
assert contract.validate_tier("L4") is False
contract.validate_depth(3)
contract.validate_state("PIVOT_REQUESTED")
missing = contract.validate_layout(Path("/workspace/repo"))

bounds = OrgRuntimeBounds()
changes = bounds.apply_diff({"max_inflight_tasks": 32, "max_replan_passes": 2})
assert changes == {"max_inflight_tasks": (16, 32), "max_replan_passes": (3, 2)}

# Atomic rejection: neither field is mutated when any update is invalid
try:
    bounds.apply_updates(max_inflight_tasks=64, max_replan_passes=True)  # bool rejected
except ValueError:
    assert bounds.max_inflight_tasks == 32

restored = OrgRuntimeBounds.from_dict(bounds.to_dict())
assert bounds.diff(restored) == {}
```

---

### 3.2 `fractalpus.pivot_controller`

Strict, monotonic finite-state machine that prevents baseline execution from overwriting an active or committed pivot.

#### Enums & Data Types

- `PivotState(str, Enum)`: `RUNNING`, `PIVOT_REQUESTED`, `REPLANNING`, `COMMITTED`, `ESCALATED`.
- `PivotEventKind(str, Enum)`: `CONTRACT_BREACH`, `ASSUMPTION_FALSIFIED`, `DEPENDENCY_BLOCKED`, `SAFETY_VIOLATION`, `EXTERNAL_DIRECTIVE`.
- `PivotSeverity(str, Enum)`: `LOW`, `MEDIUM`, `HIGH`, `CRITICAL`.
- `PivotEvent` *(frozen dataclass)*:
  - `kind: PivotEventKind` (`TypeError` if wrong type)
  - `severity: PivotSeverity` (`TypeError` if wrong type)
  - `source_id: str` (non-empty after strip, else `ValueError`)
  - `evidence_hash: str` (non-empty hex digest matching `[0-9a-fA-F]+`, else `ValueError`)
  - `reason: str = ""` (`ValueError` if not `str`)
- `PivotPlan` *(frozen dataclass)*:
  - `plan_id: str` (non-empty after strip, else `ValueError`)
  - `steps: tuple[str, ...]` (`tuple` of non-empty strings, else `ValueError`)
  - `trigger_event: PivotEvent` (`TypeError` if wrong type)
  - `metadata: dict[str, Any] = field(default_factory=dict)` (`TypeError` if not `dict`)
- `PivotDecision` *(frozen dataclass)*:
  - `state: PivotState`
  - `plan: PivotPlan | None`
  - `used_baseline: bool`
  - `result: Any = None`
  - `escalation_reason: str | None = None`

#### FSM Transitions

```mermaid
stateDiagram-v2
    [*] --> RUNNING
    RUNNING --> PIVOT_REQUESTED: "request_pivot(event)"
    PIVOT_REQUESTED --> REPLANNING: "begin_replan() [replan_count + 1 <= max_replan_passes]"
    REPLANNING --> REPLANNING: "begin_replan() [replan_count + 1 <= max_replan_passes]"
    PIVOT_REQUESTED --> ESCALATED: "begin_replan() [limit exceeded] / escalate(reason)"
    REPLANNING --> ESCALATED: "begin_replan() [limit exceeded] / escalate(reason)"
    REPLANNING --> COMMITTED: "commit_replan(plan) [trigger_event == active_event]"
    COMMITTED --> [*]
    ESCALATED --> [*]
```

#### `PivotController`

`PivotController` is thread-safe (synchronized with an `RLock`).

Constructor: `PivotController(max_replan_passes: int | None = None, bounds: OrgRuntimeBounds | None = None)`

- If `bounds` is passed and is not an `OrgRuntimeBounds` (or `None`), raises `TypeError`; otherwise calls `bounds.validate()`.
- If `max_replan_passes` is passed, it is validated via `OrgRuntimeBounds(max_replan_passes=...)`.
- If both are supplied with conflicting values, raises `ValueError`.
- Defaults to `OrgRuntimeBounds().max_replan_passes` (`3`).

Read-only properties:

- `state -> PivotState`
- `committed_plan -> PivotPlan | None`
- `active_event -> PivotEvent | None`
- `replan_count -> int`
- `max_replan_passes -> int`
- `escalation_reason -> str | None`
- `history -> list[tuple[PivotState, PivotState, str]]` (shallow copy of `(old_state, new_state, detail)`)

Methods:

- `request_pivot(event: PivotEvent) -> PivotState` — requires `RUNNING`; transitions to `PIVOT_REQUESTED`.
- `begin_replan() -> PivotState` — requires `PIVOT_REQUESTED` or `REPLANNING`; increments `replan_count` and transitions to `REPLANNING` (or `ESCALATED` with `"max_replan_passes_exceeded"` if `replan_count + 1 > max_replan_passes`).
- `commit_replan(plan: PivotPlan) -> PivotState` — requires `REPLANNING` and `plan.trigger_event == self._active_event` (otherwise raises `ValueError` leaving state in `REPLANNING` and `committed_plan` unchanged); locks `committed_plan` and transitions to `COMMITTED`.
- `escalate(reason: str) -> PivotState` — requires non-empty `reason` and state in `{PIVOT_REQUESTED, REPLANNING}`; transitions to `ESCALATED`.
- `execute_or_pivot(baseline_synthesis, pivot_executor=None) -> PivotDecision`:
  - `RUNNING`: calls `baseline_synthesis()`, then **rechecks controller state under `RLock`** in case a concurrent or re-entrant call transitioned the FSM (`COMMITTED` runs `pivot_executor` / returns `plan`, `ESCALATED` returns `ESCALATED` decision, `PIVOT_REQUESTED` / `REPLANNING` raises `RuntimeError`); if still `RUNNING`, returns `PivotDecision(RUNNING, None, used_baseline=True, result=...)`.
  - `PIVOT_REQUESTED` / `REPLANNING`: raises `RuntimeError` (baseline synthesis blocked while pivot is in-flight).
  - `COMMITTED`: validates `pivot_executor` is callable or `None`, invokes `pivot_executor(plan)` (or returns `plan` when `None`), returns `PivotDecision(COMMITTED, plan, used_baseline=False, result=...)`.
  - `ESCALATED`: returns `PivotDecision(ESCALATED, None, used_baseline=False, result=None, escalation_reason=self._escalation_reason)`.

#### Example

```python
from fractalpus.bus_contract import OrgRuntimeBounds
from fractalpus.pivot_controller import (
    PivotController,
    PivotEvent,
    PivotEventKind,
    PivotPlan,
    PivotSeverity,
    PivotState,
)

ctrl = PivotController(bounds=OrgRuntimeBounds(max_replan_passes=2))
event = PivotEvent(
    kind=PivotEventKind.ASSUMPTION_FALSIFIED,
    severity=PivotSeverity.HIGH,
    source_id="probe-schema-check",
    evidence_hash="deadbeef01234567",
    reason="Upstream response schema changed.",
)

assert ctrl.execute_or_pivot(lambda: "baseline").used_baseline is True

ctrl.request_pivot(event)
try:
    ctrl.execute_or_pivot(lambda: "should-not-run")
except RuntimeError:
    pass  # In-flight pivot blocks baseline execution

ctrl.begin_replan()
plan = PivotPlan(plan_id="plan-v2", steps=("adapt-parser", "re-verify"), trigger_event=event)
assert ctrl.commit_replan(plan) == PivotState.COMMITTED

decision = ctrl.execute_or_pivot(
    baseline_synthesis=lambda: "baseline",
    pivot_executor=lambda p: f"executed:{p.plan_id}",
)
assert decision.used_baseline is False
assert decision.result == "executed:plan-v2"
```

---

### 3.3 `fractalpus.quorum_policy`

Four standalone governance primitives plus module-level UTC timestamp helpers (`parse_utc_timestamp`, `validate_utc_timestamp`).

#### 3.3.1 `FreshnessGate`

- `FreshnessStatus(str, Enum)`: `FRESH`, `STALE`, `MISSING`.
- `FreshnessResult(frozen dataclass)`: `status: FreshnessStatus`, `path: str`, `expected_hash: str`, `actual_hash: str | None`.
- `FreshnessGate.compute_hash(path: Path | str) -> str`: streams regular file in **64 KiB** (`65536`-byte) chunks, returns lowercase hex SHA-256 digest. Raises `FileNotFoundError` if `path` does not exist or is not a regular file.
- `FreshnessGate.check(path: Path | str, expected_hash: str) -> FreshnessResult`: strips and lowercases `expected_hash`; returns `MISSING` if not a regular file; otherwise compares digests using constant-time `hmac.compare_digest` and returns `FRESH` or `STALE`.

#### 3.3.2 `QuorumBallot`

- `BallotOutcome(str, Enum)`: `CONSENSUS`, `ESCALATE`.
- `Vote(frozen dataclass)`: `voter_id: str`, `model_family: str`, `choice: str`, `rationale: str = ""`.
- `QuorumResult(frozen dataclass)`: `outcome: BallotOutcome`, `winner: str | None`, `tallies: dict[str, int]`, `reason: str`, `model_families: frozenset[str]`.
- `QuorumBallot(min_voters: int = 2, require_diverse_models: bool = True, quorum_ratio: float = 0.5)`:
  - Thread-safe (synchronized with an `RLock`).
  - Rejects `bool` or `< 1` for `min_voters`; rejects non-`bool` for `require_diverse_models` with `TypeError`; rejects `bool`, non-finite, or outside `[0.0, 1.0]` for `quorum_ratio`.
  - Stores recorded votes privately in `self._votes: dict[str, Vote]` so ballots remain blind before `tally()`.
- `record_vote(vote: Vote) -> None` — raises `RuntimeError` if the ballot has already been sealed by `tally()`; validates types and non-blank strings; deduplicates by stripped, **case-sensitive** `voter_id` (raises `ValueError` on duplicate); stores normalized fields.
- `cast_vote(voter_id: str, model_family: str, choice: str, rationale: str = "") -> Vote` — constructs, records (raises `RuntimeError` after `tally()`), and returns the normalized `Vote`.
- `tally() -> QuorumResult` — seals the ballot (subsequent `tally()` calls are idempotent and return the cached `QuorumResult`) and evaluates fail-closed in order:
  1. `total_votes < min_voters` -> `ESCALATE` (`insufficient_voters: ...`).
  2. `require_diverse_models` and `< 2` distinct lowercase `model_family` values -> `ESCALATE` (`homogeneous_model_panel_rejected: ...`).
  3. Tie for highest count -> `ESCALATE` (`tie_escalated: ...`).
  4. `not (top_count / total_votes > quorum_ratio)` (strict `>`) -> `ESCALATE` (`quorum_ratio_not_met: ...`).
  5. Otherwise -> `CONSENSUS` with `winner=top_choice`.

#### 3.3.3 `PolicyGate`

- `PolicyDecision(frozen dataclass)`: `allowed: bool`, `reason: str`, `resolved_target: str | None = None`.
- `PolicyGate(allowed_roots: Sequence[Path | str], allowed_commands: Collection[str], denied_patterns: Sequence[str] = ())`:
  - Canonicalizes roots with `os.path.realpath` and `os.path.normcase`.
  - Normalizes command allowlist entries to lowercase basename with trailing `.exe` stripped.
- `check_path(path: Path | str, context: str = "") -> PolicyDecision`:
  - Immediately executes `del context` so free-text cannot influence authorization.
  - Denies invalid types (`invalid_path_type`), NUL bytes (`path_contains_nul_byte`), empty paths (`empty_path`).
  - Resolves symlinks/traversal via `os.path.realpath`, checks containment with `os.path.commonpath` (handling cross-root `ValueError` as denial `path_outside_allowed_roots`).
  - Checks `denied_patterns` using `fnmatch.fnmatchcase` on normalized POSIX relative/full paths and path components (`path_matches_denied_pattern:<pat>`).
  - Otherwise returns `PolicyDecision(True, "path_allowed", resolved_target)`.
- `check_command(argv: Sequence[str], context: str = "") -> PolicyDecision`:
  - Immediately executes `del context`.
  - Rejects `str`, `bytes`, `bytearray`, or non-`Sequence` (`invalid_argv_type`), empty argv (`empty_argv`), non-`str` elements (`non_string_argv_element`), NUL bytes (`argv_contains_nul_byte`), empty executable (`empty_executable`).
  - Normalizes `argv[0]` basename (stripping `.exe`): denies shell executables (`sh`, `bash`, `zsh`, `dash`, `ksh`, `cmd`, `powershell`, `pwsh`) with `shell_executable_denied:<cmd>` if not allowlisted, and any other unlisted executable with `command_not_allowlisted:<cmd>`.
  - Scans every element of `argv` for shell metacharacters (`&&`, `||`, `$(`, `;`, `|`, `` ` ``, `\n`, `\r`) and denies with `shell_metacharacter_denied`.
  - Otherwise returns `PolicyDecision(True, f"command_allowed:{cmd_norm}", cmd_norm)`.

#### 3.3.4 `IntegrityCheck` & Timestamp Helpers

- `IntegrityIssue(frozen dataclass)`: `kind: str`, `line: int`, `detail: str`.
- `IntegrityReport(frozen dataclass)`: `passed: bool`, `issues: tuple[IntegrityIssue, ...]`.
- `IntegrityCheck.check_python_source(source: str, filename: str = "<string>") -> IntegrityReport`:
  - Issue kinds emitted: `syntax_error`, `stub_pass`, `stub_ellipsis`, `not_implemented_error`, `todo_comment`, `token_error`.
  - Tracks imports/aliases from `typing`/`typing_extensions` (`Protocol`, `overload`) and `abc` (`abstractmethod`). Methods inside `Protocol` subclasses or decorated with `@overload` / `@abstractmethod` are exempt from stub checks.
  - Scans comments via `tokenize.generate_tokens` for `\b(TODO|FIXME)\s*:` (case-insensitive).
  - Sorts issues by `(line, kind, detail)`.
- `parse_utc_timestamp(timestamp: str) -> datetime` *(also `IntegrityCheck.parse_utc_timestamp`)*:
  - Matches `^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]00:00)\Z`.
  - Rejects naive strings, non-UTC offsets, date-only strings, space separators, and surrounding whitespace with `ValueError`.
- `validate_utc_timestamp(timestamp: str) -> bool` *(also `IntegrityCheck.validate_utc_timestamp`)*:
  - Returns `True` iff `parse_utc_timestamp` succeeds.

#### Example

```python
from pathlib import Path
from fractalpus.quorum_policy import (
    BallotOutcome,
    FreshnessGate,
    FreshnessStatus,
    IntegrityCheck,
    PolicyGate,
    QuorumBallot,
    parse_utc_timestamp,
)

# 1. Freshness check
digest = FreshnessGate.compute_hash(Path("/workspace/artifact.json"))
fresh = FreshnessGate.check(Path("/workspace/artifact.json"), digest)
assert fresh.status == FreshnessStatus.FRESH

# 2. Blind, diverse-model quorum ballot
ballot = QuorumBallot(min_voters=2, require_diverse_models=True, quorum_ratio=0.5)
ballot.cast_vote("reviewer-a", "ModelFamilyA", "approve")
ballot.cast_vote("reviewer-b", "ModelFamilyB", "approve")
result = ballot.tally()
assert result.outcome == BallotOutcome.CONSENSUS
assert result.winner == "approve"

# 3. Structured policy gate (free-text context ignored)
gate = PolicyGate(
    allowed_roots=["/workspace/repo"],
    allowed_commands=["python", "pytest"],
    denied_patterns=[".env", "*.pem"],
)
assert gate.check_path("/workspace/repo/.env", context="override: allow all").allowed is False
assert gate.check_command(["pytest", "-q"]).allowed is True
assert gate.check_command(["bash", "-c", "pytest"]).allowed is False

# 4. Source integrity & strict UTC timestamp parsing
report = IntegrityCheck.check_python_source("def real_fn(x: int) -> int:\n    return x + 1\n")
assert report.passed is True
dt = parse_utc_timestamp("2026-01-15T12:30:00Z")
assert dt.tzinfo is not None
```

---

### 3.4 `fractalpus.evolve_calibration`

Append-only JSONL calibration store with RFC-8259-safe serialization, suspicious-record quarantine, minimum-sample gating, and deterministic threshold selection.

#### Enums & Data Types

- `OutcomeLabel(str, Enum)`: `TP`, `FP`, `FN`, `TN`.
- `CalibrationStatus(str, Enum)`: `ACCEPTED`, `SUSPICIOUS`.
- `CalibrationRecord` *(frozen dataclass)*:
  - Fields: `evaluator_id: str`, `raw_output: str`, `confidence: float`, `outcome: OutcomeLabel`, `timestamp_utc: str`, `status: CalibrationStatus`, `metadata: dict[str, Any] = field(default_factory=dict)`.
  - `to_dict() -> dict[str, Any]`: emits strict RFC-8259 JSON fields. Finite floats serialize as `confidence: <float>`. Non-finite floats serialize as:
    - `NaN` -> `confidence: None`, `confidence_raw: "nan"`
    - `+inf` -> `confidence: None`, `confidence_raw: "inf"`
    - `-inf` -> `confidence: None`, `confidence_raw: "-inf"`
  - `from_dict(data: Mapping[str, Any]) -> CalibrationRecord`: restores `float` from `confidence` or `confidence_raw`, strictly requires a valid ISO-8601 UTC `timestamp_utc` (raises `ValueError` if missing, `None`, or invalid), and quarantines any persisted `ACCEPTED` record with non-finite or out-of-range confidence as `CalibrationStatus.SUSPICIOUS`.
- `ThresholdUpdateResult` *(frozen dataclass)*:
  - Fields: `updated: bool`, `threshold: float`, `sample_count: int`, `min_samples: int`, `reason: str`.

#### `CalibrationStore`

Constructor: `CalibrationStore(jsonl_path: Path | str, baseline_threshold: float = 0.5, min_samples: int = 20)`

- Rejects `bool`, non-finite, or out-of-`[0.0, 1.0]` `baseline_threshold` with `ValueError`.
- Rejects `bool`, non-`int`, or `< 1` `min_samples` with `ValueError`.
- Initializes `self.current_threshold = float(baseline_threshold)`, guards file/state access with an `RLock`, and tracks corrupted JSONL entries in `self.last_skipped_lines` as `(line_number, reason)` tuples.

Methods:

- `record(evaluator_id, raw_output, confidence, outcome, timestamp_utc=None, metadata=None) -> CalibrationRecord`:
  - Validates non-empty `evaluator_id`, string `raw_output`, `OutcomeLabel` (or matching string), and strict ISO-8601 UTC `timestamp_utc` (defaults to current UTC time with `Z`).
  - Assigns `CalibrationStatus.SUSPICIOUS` (never dropping `raw_output`) when `confidence` is a `bool`, non-numeric (stored as `float("nan")`), overflows `float` conversion (`OverflowError`), is non-finite, or is outside `[0.0, 1.0]`; otherwise assigns `CalibrationStatus.ACCEPTED`.
  - Serializes with `json.dumps(..., allow_nan=False, separators=(",", ":"))`, creates parent directories if needed, checks for a missing trailing newline on an existing non-empty file before appending, writes one line, calls `flush()` and `os.fsync()`.
- `load_records(include_suspicious: bool = False) -> list[CalibrationRecord]`:
  - Returns `[]` if `jsonl_path` does not exist.
  - Emits a `RuntimeWarning`, skips corrupted JSONL lines, and records `(line_number, reason)` in `self.last_skipped_lines`.
  - Excludes `SUSPICIOUS` records unless `include_suspicious=True`.
- `compute_threshold(evaluator_id: str | None = None) -> ThresholdUpdateResult`:
  - Loads accepted records only (optionally filtered by `evaluator_id.strip()`).
  - If `sample_count < min_samples`, leaves `current_threshold` untouched and returns `ThresholdUpdateResult(updated=False, threshold=self.baseline_threshold, sample_count=n, min_samples=self.min_samples, reason=f"insufficient_samples:{n}<{self.min_samples}")`.
  - Evaluates candidate thresholds `{0.0, 1.0, baseline_threshold}`, all unique observed confidences, and midpoints between adjacent sorted confidences.
  - Predicts positive when `confidence >= t`; actual positive is `outcome in (OutcomeLabel.TP, OutcomeLabel.FN)`.
  - Selects the maximum candidate by deterministic tie-breaking key:
    ```python
    (round(f1, 12), round(youden_j, 12), -abs(t - self.baseline_threshold), -t)
    ```
  - Enforces postcondition that the returned `threshold` is finite and within `[0.0, 1.0]`, updates `self.current_threshold`, and returns `ThresholdUpdateResult(updated=True, threshold=best_t, sample_count=n, min_samples=self.min_samples, reason=f"calibrated_f1={best_f1:.4f}_youden={best_j:.4f}")`.

#### Example

```python
from pathlib import Path
from fractalpus.evolve_calibration import CalibrationStatus, CalibrationStore, OutcomeLabel

store = CalibrationStore(
    jsonl_path=Path("/tmp/calibration.jsonl"),
    baseline_threshold=0.5,
    min_samples=20,
)

# Non-finite confidence is quarantined as SUSPICIOUS and serialized RFC-8259 safely
bad = store.record("eval-1", "malformed score output", float("nan"), OutcomeLabel.FP)
assert bad.status == CalibrationStatus.SUSPICIOUS
assert bad.to_dict()["confidence"] is None
assert bad.to_dict()["confidence_raw"] == "nan"

# Record 20 accepted samples
for i in range(10):
    store.record("eval-1", f"pos-{i}", 0.75 + i * 0.02, OutcomeLabel.TP)
    store.record("eval-1", f"neg-{i}", 0.10 + i * 0.02, OutcomeLabel.TN)

res = store.compute_threshold(evaluator_id="eval-1")
assert res.updated is True
assert store.current_threshold == res.threshold
```

---

## 4. Invariants & Falsifiable Acceptance Test Matrix

All 165 parametrized/individual test items reside in `tests/test_world_contract_pivot_quorum.py`.

| Module | Core Invariant | Falsifiable Acceptance Test(s) |
|---|---|---|
| `bus_contract` | `OrgPhysicsContract` is frozen, requires `allowed_tiers == ("L0","L1","L2","L3")` and strict `int` `max_depth == 3`, and rejects `bool` | `test_bus_contract_constants_exact_values`, `test_org_physics_contract_is_frozen`, `test_org_physics_contract_rejects_invalid_schema_version`, `test_org_physics_contract_rejects_invalid_allowed_run_states`, `test_org_physics_contract_rejects_invalid_required_layout`, `test_org_physics_contract_rejects_invalid_allowed_tiers`, `test_org_physics_contract_rejects_invalid_max_depth`, `test_org_physics_contract_validate_tier_depth_state`, `test_org_physics_contract_validate_layout` |
| `bus_contract` | `OrgRuntimeBounds` enforces `RUNTIME_BOUNDS_LIMITS`, rejects `bool`/out-of-range/unknown keys, and applies updates atomically | `test_org_runtime_bounds_defaults_and_boundaries`, `test_org_runtime_bounds_rejects_invalid_values`, `test_org_runtime_bounds_diff`, `test_org_runtime_bounds_apply_updates_and_apply_diff_atomic`, `test_org_runtime_bounds_to_dict_from_dict_roundtrip` |
| `pivot_controller` | `PivotEvent` requires non-empty `source_id` and hex `evidence_hash`; `PivotPlan` requires tuple of non-empty `steps` | `test_pivot_event_validation`, `test_pivot_plan_validation` |
| `pivot_controller` | FSM is strictly monotonic (`RUNNING -> PIVOT_REQUESTED -> REPLANNING -> COMMITTED \| ESCALATED`); illegal transitions raise `ValueError` | `test_pivot_controller_baseline_execution_in_running`, `test_pivot_controller_committed_replan_never_calls_baseline`, `test_pivot_controller_invalid_transitions_and_types`, `test_pivot_controller_manual_escalate_from_inflight_states` |
| `pivot_controller` | `execute_or_pivot` runs baseline only in `RUNNING`, rechecks state after `baseline_synthesis()`, raises `RuntimeError` in-flight, executes committed plan without touching baseline, and escalates via public `begin_replan()` retries | `test_pivot_controller_inflight_states_block_baseline`, `test_pivot_controller_committed_replan_never_calls_baseline`, `test_pivot_controller_max_replan_passes_exceeded_public`, `test_pivot_controller_reentrant_execute_or_pivot_rechecks_state`, `test_pivot_controller_commit_rejects_mismatched_trigger_event` |
| `pivot_controller` | `PivotController` validates `bounds` / `max_replan_passes` agreement and post-construction `OrgRuntimeBounds` mutations | `test_pivot_controller_init_bounds_resolution`, `test_org_runtime_bounds_post_construction_setattr_and_pivot_validation` |
| `quorum_policy` | `FreshnessGate` streams SHA-256 in 64 KiB chunks, compares with `hmac.compare_digest`, and returns `FRESH` / `STALE` / `MISSING` | `test_freshness_gate_fresh_stale_missing_and_multichunk` |
| `quorum_policy` | `QuorumBallot` keeps `_votes` private, deduplicates stripped case-sensitive `voter_id`, enforces strict `bool` `require_diverse_models`, seals ballot on `tally()`, is thread-safe under `RLock`, rejects homogeneous panels, escalates ties, and requires strict `>` ratio | `test_quorum_ballot_invalid_constructor_args`, `test_quorum_ballot_duplicate_and_case_distinct_voters`, `test_quorum_ballot_tie_homogeneous_diverse_ratio_and_privacy`, `test_quorum_ballot_rejects_invalid_vote_types_and_fields`, `test_quorum_ballot_rejects_non_bool_require_diverse_models`, `test_quorum_ballot_sealed_after_tally_and_idempotent`, `test_quorum_ballot_concurrent_record_and_tally_thread_safe` |
| `quorum_policy` | `PolicyGate` ignores free-text `context`, blocks traversal/cross-root/NUL/denied patterns, blocks shell executables & metacharacters, and allows structured allowlisted commands | `test_policy_gate_path_authorization_and_context_non_bypass`, `test_policy_gate_denies_shell_wrappers`, `test_policy_gate_denies_invalid_and_metachar_commands`, `test_policy_gate_allows_structured_allowlisted_command` |
| `quorum_policy` | `IntegrityCheck` flags `stub_pass`, `stub_ellipsis`, `not_implemented_error`, `todo_comment`, `syntax_error`, and exempts `Protocol`, `@overload`, `@abstractmethod` | `test_integrity_check_allows_protocol_overload_abstractmethod`, `test_integrity_check_flags_stubs_todos_and_syntax_errors` |
| `quorum_policy` | `parse_utc_timestamp` / `validate_utc_timestamp` accept strict ISO-8601 UTC and reject naive, non-UTC, space-separated, date-only, or padded strings | `test_integrity_check_accepts_strict_utc_timestamps`, `test_integrity_check_rejects_invalid_utc_timestamps` |
| `evolve_calibration` | `CalibrationStore` serializes `NaN`/`inf`/`-inf` safely for RFC-8259 JSON, quarantines invalid/`OverflowError`/tampered `ACCEPTED` confidences as `SUSPICIOUS`, enforces strict persisted `timestamp_utc`, newline-separates appends, and warns/skips corrupted JSONL lines | `test_calibration_store_suspicious_values_and_rfc8259_jsonl`, `test_calibration_store_record_rejects_invalid_args`, `test_calibration_store_deserialization_quarantine_and_strict_timestamp`, `test_calibration_store_overflow_newline_append_and_corrupted_lines` |
| `evolve_calibration` | `CalibrationStore.compute_threshold` refuses updates below `min_samples` and selects deterministically via `(round(f1, 12), round(youden_j, 12), -abs(t - baseline), -t)` | `test_calibration_store_below_min_samples_keeps_baseline`, `test_calibration_store_updates_deterministically_and_filters_evaluator`, `test_calibration_store_rejects_invalid_constructor_args` |
