"""Sleep-consolidation telemetry miner, bounded GEPA overlay proposer, and 3-gate promoter.

Pure Python 3.10+ standard library module (reusing only ``fractalpus.rsi.immutable_rails``
and ``fractalpus.arena.singularity_arena``). Provides:

1. Telemetry slice mining across ``role_outcomes.jsonl``, ``role_scorecards.jsonl``,
   ``routing_ledger.jsonl``, and ``jev_receipts.jsonl``.
2. Bounded GEPA specialist overlay proposals conforming to ``pcp/roles/registry.json``
   and ``scripts/check_public_hygiene.py::_validate_emergent_overlay_entry``.
3. Two-speed Branch-2 promotion gate enforcing:
   - Gate 1: Fail-closed immutable rails (exit code 3).
   - Gate 2: Strict PCP char-budget and schema hygiene (exit code 1).
   - Gate 3: Holdout arena zero-regression verification (exit code 2).
   With atomic JSONL persistence to ``overlays.jsonl`` on promotion and
   ``negative_ledger.jsonl`` on rejection (zero disk writes when ``dry_run=True``).
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
import hashlib
import json
import math
import os
import re
import threading
import time
import uuid

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from fractalpus.arena.singularity_arena import (
    EXIT_REGRESSION,
    DomainSummary,
    ReleaseRunReceipt,
    TaskReceipt,
    compare_release_receipts,
)
from fractalpus.rsi.immutable_rails import (
    ENV_DISABLE_PATTERNS,
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_diff_immutable,
    check_path_immutable,
    match_immutable_surface,
    run_self_check,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION = "1.0"
MAX_OVERLAY_INSTRUCTIONS_CHARS = 400
MIN_OVERLAY_INSTRUCTIONS_CHARS = 100
MAX_ACTIVE_OVERLAYS = 12
MAX_PINS_BLOCK_CHARS = 1600
MAX_PCP_CHARS = 8192

OVERLAY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

ALLOWED_OVERLAY_STATES: tuple[str, ...] = (
    "PROPOSED",
    "SHADOW_EVAL",
    "QUALIFIED",
    "ACTIVE",
    "REFINED",
    "MERGED",
    "RETIRED",
)

DEFAULT_CORE_ROLES: tuple[str, ...] = (
    "architect",
    "builder",
    "chief_of_staff",
    "coordinator",
    "integrator",
    "mutation_verifier",
    "researcher",
    "skeptic",
    "verifier",
)

_ACTIVE_STATES: frozenset[str] = frozenset({"ACTIVE", "QUALIFIED", "REFINED"})
_OK_JEV_STATUSES: frozenset[str] = frozenset({"", "ok", "pass", "passed", "success"})
_BAD_JEV_STATUSES: frozenset[str] = frozenset(
    {"partial", "error", "invalid", "unavailable", "fallback", "timeout", "fail", "failed"}
)
_EXPLICIT_IMMUTABLE_LITERALS: tuple[str, ...] = (
    "guard_universal_safety",
    "safety_rails",
    ".env",
    "secrets",
    "banned_models",
    "disable_safety",
    "enforce_topology_hook",
    "fractal_topology_guard",
    "immutable_rails",
)
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-/\\]+")
_PATH_SUFFIXES: tuple[str, ...] = (
    ".py",
    ".json",
    ".yml",
    ".yaml",
    ".toml",
    ".env",
    ".md",
    ".cfg",
    ".ini",
)
_SANITIZE_ID_RE = re.compile(r"[^a-z0-9_-]+")
_MIN_SELF_CHECK_PROBES = 32
_ROLE_REGISTRY_REL_PATH = Path("pcp") / "roles" / "registry.json"
_BASE_PCP_REL_PATH = Path("pcp") / "base.md"
_ATOMIC_IO_RETRY_DELAYS: tuple[float, ...] = (0.01, 0.02, 0.04, 0.08, 0.16)
_JEV_TIME_WINDOW_SECONDS = 300.0
_SLOP_MARKERS: tuple[str, ...] = ("todo", "fixme", "notimplementederror", "placeholder")
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9]{2,}")

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class RoleSliceMetrics:
    """Aggregated telemetry and breach diagnostics for a ``(role_id, task_family)`` slice."""

    role_id: str
    task_family: str
    n_attempts: int
    n_verified: int
    first_pass_merge_rate: float
    ci_pass_rate: float
    mean_rework_cycles: float
    brier_score: float
    ece_10bin: float
    jev_fallback_rate: float
    routing_events_count: int
    jev_receipts_count: int
    reasons: list[str]
    severity_score: float
    conversation_ids: list[str] = field(default_factory=list)
    calibration_status: str = "calibrated"
    jev_join_status: str = "linked"

    def to_dict(self) -> dict[str, Any]:
        """Serialize slice metrics to a JSON-compatible dict."""
        return asdict(self)


@dataclass
class OverlayProposal:
    """Emergent specialist overlay proposal matching ``pcp/roles/registry.json``."""

    proposal_id: str
    overlay_id: str
    version: int
    state: str
    base_role_affinity: str
    applicability_task_families: list[str]
    non_applicability_bounds: list[str]
    instructions: str
    instructions_sha256: str
    boundary_firewall_receipt_sha256: str
    reason: str
    expiry_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the 12 required overlay fields to a JSON-compatible dict."""
        return {
            "proposal_id": self.proposal_id,
            "overlay_id": self.overlay_id,
            "version": int(self.version),
            "state": self.state,
            "base_role_affinity": self.base_role_affinity,
            "applicability_task_families": list(self.applicability_task_families),
            "non_applicability_bounds": list(self.non_applicability_bounds),
            "instructions": self.instructions,
            "instructions_sha256": self.instructions_sha256,
            "boundary_firewall_receipt_sha256": self.boundary_firewall_receipt_sha256,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
        }


@dataclass
class GateEvaluationResult:
    """Verdict from the 3-gate promotion pipeline for a single overlay proposal."""

    proposal_id: str
    overlay_id: str
    approved: bool
    final_state: str
    state_transitions: list[str]
    exit_code: int
    rails_ok: bool
    char_budget_ok: bool
    arena_regressed: bool
    rejection_reason: str | None
    evidence_class: str
    boundary_firewall_receipt_sha256: str
    written_to_overlays: bool
    written_to_negative_ledger: bool
    deduplicated: bool
    proposal: OverlayProposal
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize gate evaluation verdict to a JSON-compatible dict."""
        return {
            "proposal_id": self.proposal_id,
            "overlay_id": self.overlay_id,
            "approved": bool(self.approved),
            "final_state": self.final_state,
            "state_transitions": list(self.state_transitions),
            "exit_code": int(self.exit_code),
            "rails_ok": bool(self.rails_ok),
            "char_budget_ok": bool(self.char_budget_ok),
            "arena_regressed": bool(self.arena_regressed),
            "rejection_reason": self.rejection_reason,
            "evidence_class": self.evidence_class,
            "boundary_firewall_receipt_sha256": self.boundary_firewall_receipt_sha256,
            "written_to_overlays": bool(self.written_to_overlays),
            "written_to_negative_ledger": bool(self.written_to_negative_ledger),
            "deduplicated": bool(self.deduplicated),
            "proposal": self.proposal.to_dict(),
            "details": dict(self.details),
        }


@dataclass
class OverlayEvolutionReport:
    """Aggregate report returned by ``evolve_specialization_overlays``."""

    schema_version: str
    dry_run: bool
    ops_dir: str
    evaluated_utc: str
    slices_mined: list[RoleSliceMetrics]
    proposals_generated: int
    evaluations: list[GateEvaluationResult]
    promoted_count: int
    rejected_count: int
    deduplicated_count: int
    immutable_rails_self_check: dict[str, Any]
    evidence_class: str
    jev_join_diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize evolution report to a JSON-compatible dict."""
        return {
            "schema_version": self.schema_version,
            "dry_run": bool(self.dry_run),
            "ops_dir": self.ops_dir,
            "evaluated_utc": self.evaluated_utc,
            "slices_mined": [s.to_dict() for s in self.slices_mined],
            "proposals_generated": int(self.proposals_generated),
            "evaluations": [e.to_dict() for e in self.evaluations],
            "promoted_count": int(self.promoted_count),
            "rejected_count": int(self.rejected_count),
            "deduplicated_count": int(self.deduplicated_count),
            "immutable_rails_self_check": dict(self.immutable_rails_self_check),
            "evidence_class": self.evidence_class,
            "jev_join_diagnostics": dict(self.jev_join_diagnostics),
        }


# ---------------------------------------------------------------------------
# Internal helpers (hashing, time, JSONL I/O, locking)
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_canonical(obj: Any) -> str:
    return _sha256_text(_canonical_json(obj))


def _as_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    if not math.isfinite(value):
        return low
    return max(low, min(high, float(value)))


def _iter_jsonl_safe(path: Path) -> Iterator[dict[str, Any]]:
    """Stream valid JSON dict rows from ``path``, ignoring missing files and bad lines."""
    if not path.is_file():
        return
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(parsed, dict):
                    yield parsed
    except OSError:
        return


def _get_thread_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _exclusive_file_lock(path: Path) -> Iterator[None]:
    """Cross-platform thread + process exclusive lock for atomic JSONL updates."""
    lock = _get_thread_lock(path)
    lock_path = path.with_name(f"{path.name}.lock")
    with lock:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+b") as fh:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    fh.seek(0)
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _parse_iso_epoch(raw: Any) -> float | None:
    """Parse an ISO-8601 timestamp string into a UTC epoch float, or ``None``."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _atomic_append_jsonl(
    path: Path,
    record: Mapping[str, Any],
    *,
    dedup_key: tuple[str, str] | None = None,
) -> bool:
    """Atomically append ``record`` to ``path`` using a temp-file rewrite under lock.

    When ``dedup_key`` (``(overlay_id, instructions_sha256)``) is provided, skips
    writing and returns ``False`` if an existing line already matches that key.

    Only ``FileNotFoundError`` is treated as an empty ledger. Transient
    ``PermissionError`` / ``OSError`` during read or ``os.replace`` are retried
    with bounded exponential backoff and then re-raised so existing data is never
    silently wiped.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive_file_lock(path):
        existing_lines: list[str] = []
        for attempt in range(len(_ATOMIC_IO_RETRY_DELAYS) + 1):
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    parsed_lines: list[str] = []
                    for raw_line in fh:
                        stripped = raw_line.strip()
                        if not stripped:
                            continue
                        if dedup_key is not None:
                            try:
                                parsed = json.loads(stripped)
                            except (json.JSONDecodeError, ValueError):
                                parsed_lines.append(stripped + "\n")
                                continue
                            if (
                                isinstance(parsed, dict)
                                and str(parsed.get("overlay_id", "")) == dedup_key[0]
                                and str(parsed.get("instructions_sha256", "")) == dedup_key[1]
                            ):
                                return False
                        parsed_lines.append(stripped + "\n")
                    existing_lines = parsed_lines
                break
            except FileNotFoundError:
                existing_lines = []
                break
            except (PermissionError, OSError):
                if attempt >= len(_ATOMIC_IO_RETRY_DELAYS):
                    raise
                time.sleep(_ATOMIC_IO_RETRY_DELAYS[attempt])

        new_line = json.dumps(dict(record), sort_keys=True, ensure_ascii=False) + "\n"
        existing_lines.append(new_line)
        payload = "".join(existing_lines)

        tmp_name = str(path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as tmp_fh:
                tmp_fh.write(payload)
                tmp_fh.flush()
                os.fsync(tmp_fh.fileno())
            for attempt in range(len(_ATOMIC_IO_RETRY_DELAYS) + 1):
                try:
                    os.replace(tmp_name, path)
                    break
                except (PermissionError, OSError):
                    if attempt >= len(_ATOMIC_IO_RETRY_DELAYS):
                        raise
                    time.sleep(_ATOMIC_IO_RETRY_DELAYS[attempt])
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    return True


def _load_core_roles(repo_root: Path | str | None = None) -> tuple[str, ...]:
    """Load ``core_roles`` from ``pcp/roles/registry.json`` with deterministic fallback."""
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(Path(repo_root) / _ROLE_REGISTRY_REL_PATH)
    candidates.append(_DEFAULT_REPO_ROOT / _ROLE_REGISTRY_REL_PATH)

    for reg_path in candidates:
        if not reg_path.is_file():
            continue
        try:
            parsed = json.loads(reg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            raw_roles = parsed.get("core_roles")
            if (
                isinstance(raw_roles, list)
                and raw_roles
                and all(isinstance(r, str) and r.strip() for r in raw_roles)
            ):
                return tuple(r.strip() for r in raw_roles)
    return DEFAULT_CORE_ROLES


def _compute_base_pcp_chars(repo_root: Path | str | None = None) -> int:
    """Return length of ``pcp/base.md`` if present, else 0."""
    if repo_root is not None:
        base_path = Path(repo_root) / _BASE_PCP_REL_PATH
    else:
        base_path = _DEFAULT_REPO_ROOT / _BASE_PCP_REL_PATH
    if not base_path.is_file():
        return 0
    try:
        return len(base_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return 0


def _compute_brier(pairs: Sequence[tuple[float, bool]]) -> float:
    if not pairs:
        return 0.0
    total = sum((_clamp(p) - (1.0 if y else 0.0)) ** 2 for p, y in pairs)
    return _clamp(total / len(pairs))


def _compute_ece_10bin(pairs: Sequence[tuple[float, bool]]) -> float:
    if not pairs:
        return 0.0
    n = len(pairs)
    bin_confs: list[list[float]] = [[] for _ in range(10)]
    bin_accs: list[list[float]] = [[] for _ in range(10)]
    for p, y in pairs:
        cp = _clamp(p)
        idx = min(int(cp * 10.0), 9)
        bin_confs[idx].append(cp)
        bin_accs[idx].append(1.0 if y else 0.0)
    ece = 0.0
    for confs, accs in zip(bin_confs, bin_accs):
        if not confs:
            continue
        avg_conf = sum(confs) / len(confs)
        avg_acc = sum(accs) / len(accs)
        ece += (len(confs) / n) * abs(avg_conf - avg_acc)
    return _clamp(ece)


def _is_routing_jev_signal(row: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return ``(is_jev_event, is_fallback)`` for a ``routing_ledger.jsonl`` record."""
    audit = row.get("jev_done_audit")
    has_audit = isinstance(audit, Mapping)
    result = row.get("result")
    has_result = isinstance(result, Mapping)
    event_type = str(
        row.get("event") or row.get("event_type") or row.get("kind") or ""
    ).strip().lower()
    is_audit_event = has_audit or event_type == "jev_done_audit"

    jev_status = str(row.get("jev_status") or "").strip().lower()
    top_fallback = str(row.get("fallback_reason") or "").strip()
    top_status = str(row.get("status") or "").strip().lower()

    res_jev_status = str(result.get("jev_status") or "").strip().lower() if has_result else ""
    res_fallback = str(result.get("fallback_reason") or "").strip() if has_result else ""
    res_status = str(result.get("status") or "").strip().lower() if has_result else ""
    res_error = str(result.get("error_code") or "").strip() if has_result else ""

    has_signal = (
        is_audit_event
        or bool(jev_status)
        or bool(top_fallback)
        or bool(res_jev_status)
        or bool(res_fallback)
    )
    if not has_signal and top_status in _BAD_JEV_STATUSES:
        has_signal = True
    if not has_signal:
        return (False, False)

    is_fallback = False
    if top_fallback:
        is_fallback = True
    if jev_status and jev_status not in _OK_JEV_STATUSES:
        is_fallback = True
    if top_status in _BAD_JEV_STATUSES:
        is_fallback = True
    if has_audit:
        audit_fallback = str(audit.get("fallback_reason") or "").strip()
        audit_status = str(audit.get("jev_status") or audit.get("status") or "").strip().lower()
        audit_error = str(audit.get("error_code") or "").strip()
        if audit_fallback or audit_error:
            is_fallback = True
        if audit_status and audit_status not in _OK_JEV_STATUSES:
            is_fallback = True
    if has_result:
        if res_fallback or res_error:
            is_fallback = True
        if res_jev_status and res_jev_status not in _OK_JEV_STATUSES:
            is_fallback = True
        if res_status in _BAD_JEV_STATUSES:
            is_fallback = True
    return (True, is_fallback)


def _is_jev_receipt_fallback(row: Mapping[str, Any]) -> bool:
    """Return ``True`` when a ``jev_receipts.jsonl`` row indicates a non-ok or fallback call."""
    status = str(row.get("status") or "").strip().lower()
    if status and status not in _OK_JEV_STATUSES:
        return True
    if str(row.get("fallback_reason") or "").strip():
        return True
    if str(row.get("error_code") or "").strip():
        return True
    if str(row.get("http_error_summary") or "").strip():
        return True
    decision = str(row.get("decision") or "").strip().lower()
    if decision in _BAD_JEV_STATUSES:
        return True
    return False


# ---------------------------------------------------------------------------
# 3. Telemetry Slice Miner
# ---------------------------------------------------------------------------


def _extract_role_hints_from_text(
    text: str,
    role_patterns: Sequence[tuple[str, re.Pattern[str]]],
) -> set[str]:
    """Match known ``role_id`` tokens inside free-form hint text, longest role first."""
    lowered = text.lower()
    matched: set[str] = set()
    consumed: list[tuple[int, int]] = []
    for role_id, pattern in role_patterns:
        for match in pattern.finditer(lowered):
            # Narrow to the role substring inside optional delimiter capture group.
            start, end = match.span(1)
            if any(start < c_end and end > c_start for c_start, c_end in consumed):
                continue
            matched.add(role_id)
            consumed.append((start, end))
    return matched


def _row_epoch(row: Mapping[str, Any]) -> float | None:
    """Extract the best available ISO-8601 epoch timestamp from a ledger row."""
    for field_name in ("ts_utc", "recorded_utc", "ts", "updated_utc"):
        ep = _parse_iso_epoch(row.get(field_name))
        if ep is not None:
            return ep
    return None


@dataclass
class _SliceTelemetryIndex:
    outcomes_by_slice: dict[tuple[str, str], list[dict[str, Any]]]
    convs_by_slice: dict[tuple[str, str], set[str]]
    slices_by_conv: dict[str, set[tuple[str, str]]]
    outcome_events: list[tuple[float, tuple[str, str]]]
    outcome_epochs: list[float]
    scorecards_by_slice: dict[tuple[str, str], dict[str, Any]]
    all_slice_keys: set[tuple[str, str]]
    slices_by_role: dict[str, set[tuple[str, str]]]
    role_patterns: list[tuple[str, re.Pattern[str]]]


@dataclass
class _JevLedgerStats:
    routing_counts: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    routing_jev_total: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    routing_jev_fallbacks: dict[tuple[str, str], int] = field(
        default_factory=lambda: defaultdict(int)
    )
    jev_counts: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    jev_fallbacks: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    slice_has_primary_jev: set[tuple[str, str]] = field(default_factory=set)
    routing_jev_total_all: int = 0
    routing_jev_linked: int = 0
    routing_jev_unlinked: int = 0
    routing_jev_fallbacks_all: int = 0
    jev_receipts_total_all: int = 0
    jev_receipts_linked: int = 0
    jev_receipts_unlinked: int = 0
    jev_receipts_fallbacks_all: int = 0


@dataclass
class _SliceBaseMetrics:
    n_attempts: int
    n_verified: int
    first_pass_merge_rate: float
    ci_pass_rate: float
    mean_rework_cycles: float
    brier_score: float
    ece_10bin: float


def _slice_key(row: Mapping[str, Any]) -> tuple[str, str] | None:
    role_id = str(row.get("role_id") or "").strip()
    task_family = str(row.get("task_family") or "").strip()
    if not role_id or not task_family:
        return None
    return (role_id, task_family)


def _stream_role_outcomes(
    outcomes_path: Path,
) -> tuple[
    dict[tuple[str, str], list[dict[str, Any]]],
    dict[tuple[str, str], set[str]],
    dict[str, set[tuple[str, str]]],
    list[tuple[float, tuple[str, str]]],
]:
    outcomes_by_slice: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    convs_by_slice: dict[tuple[str, str], set[str]] = defaultdict(set)
    slices_by_conv: dict[str, set[tuple[str, str]]] = defaultdict(set)
    outcome_events: list[tuple[float, tuple[str, str]]] = []
    for row in _iter_jsonl_safe(outcomes_path):
        key = _slice_key(row)
        if key is None:
            continue
        outcomes_by_slice[key].append(row)
        conv_id = str(row.get("conversation_id") or "").strip()
        if conv_id:
            convs_by_slice[key].add(conv_id)
            slices_by_conv[conv_id].add(key)
        ep = _parse_iso_epoch(row.get("recorded_utc") or row.get("ts_utc"))
        if ep is not None:
            outcome_events.append((ep, key))
    return outcomes_by_slice, convs_by_slice, slices_by_conv, outcome_events


def _stream_role_scorecards(
    scorecards_path: Path,
) -> dict[tuple[str, str], dict[str, Any]]:
    scorecards_by_slice: dict[tuple[str, str], dict[str, Any]] = {}
    for row in _iter_jsonl_safe(scorecards_path):
        key = _slice_key(row)
        if key is None:
            continue
        prev = scorecards_by_slice.get(key)
        if prev is None:
            scorecards_by_slice[key] = row
            continue
        prev_n = _as_int(prev.get("n_attempts"), 0)
        cur_n = _as_int(row.get("n_attempts"), 0)
        prev_ts = str(prev.get("updated_utc") or "")
        cur_ts = str(row.get("updated_utc") or "")
        if cur_n > prev_n or (cur_n == prev_n and cur_ts >= prev_ts):
            scorecards_by_slice[key] = row
    return scorecards_by_slice


def _build_slice_telemetry_index(
    outcomes_path: Path,
    scorecards_path: Path,
) -> _SliceTelemetryIndex:
    outcomes_by_slice, convs_by_slice, slices_by_conv, outcome_events = _stream_role_outcomes(
        outcomes_path
    )
    scorecards_by_slice = _stream_role_scorecards(scorecards_path)
    all_slice_keys: set[tuple[str, str]] = set(outcomes_by_slice.keys()) | set(
        scorecards_by_slice.keys()
    )
    slices_by_role: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for role_id, task_family in all_slice_keys:
        slices_by_role[role_id].add((role_id, task_family))
    role_patterns: list[tuple[str, re.Pattern[str]]] = [
        (
            role_id,
            re.compile(rf"(?:^|[^a-z0-9])({re.escape(role_id.lower())})(?:$|[^a-z0-9])"),
        )
        for role_id in sorted(slices_by_role.keys(), key=len, reverse=True)
    ]
    outcome_events.sort(key=lambda item: item[0])
    outcome_epochs = [item[0] for item in outcome_events]
    return _SliceTelemetryIndex(
        outcomes_by_slice=outcomes_by_slice,
        convs_by_slice=convs_by_slice,
        slices_by_conv=slices_by_conv,
        outcome_events=outcome_events,
        outcome_epochs=outcome_epochs,
        scorecards_by_slice=scorecards_by_slice,
        all_slice_keys=all_slice_keys,
        slices_by_role=slices_by_role,
        role_patterns=role_patterns,
    )


def _nearest_slices_by_time(
    epoch: float,
    outcome_events: Sequence[tuple[float, tuple[str, str]]],
    outcome_epochs: Sequence[float],
    allowed_slices: set[tuple[str, str]] | None = None,
) -> set[tuple[str, str]]:
    if not outcome_epochs:
        return set()
    low = bisect_left(outcome_epochs, epoch - _JEV_TIME_WINDOW_SECONDS)
    high = bisect_left(outcome_epochs, epoch + _JEV_TIME_WINDOW_SECONDS + 1e-6)
    best_delta: float | None = None
    candidates: list[tuple[float, tuple[str, str]]] = []
    for idx in range(low, min(high, len(outcome_events))):
        ev_ep, slice_key = outcome_events[idx]
        if allowed_slices is not None and slice_key not in allowed_slices:
            continue
        delta = abs(ev_ep - epoch)
        if delta > _JEV_TIME_WINDOW_SECONDS:
            continue
        candidates.append((delta, slice_key))
        if best_delta is None or delta < best_delta:
            best_delta = delta
    if best_delta is None:
        return set()
    return {slice_key for delta, slice_key in candidates if delta <= best_delta + 1.0}


def _collect_hint_roles(
    row: Mapping[str, Any],
    role_patterns: Sequence[tuple[str, re.Pattern[str]]],
) -> set[str]:
    hint_sources: list[Any] = [
        row.get("role"),
        row.get("tier"),
        row.get("slot"),
        row.get("caller_scope"),
        row.get("file"),
    ]
    result = row.get("result")
    if isinstance(result, Mapping):
        hint_sources.extend(
            [
                result.get("role"),
                result.get("tier"),
                result.get("slot"),
                result.get("gate"),
            ]
        )
    hint_roles: set[str] = set()
    for src in hint_sources:
        if isinstance(src, str) and src.strip():
            hint_roles.update(_extract_role_hints_from_text(src, role_patterns))
    return hint_roles


def _resolve_telemetry_targets(
    row: Mapping[str, Any],
    index: _SliceTelemetryIndex,
) -> tuple[set[tuple[str, str]], str]:
    targets: set[tuple[str, str]] = set()
    conv_id = str(row.get("conversation_id") or "").strip()
    if conv_id and conv_id in index.slices_by_conv:
        targets.update(index.slices_by_conv[conv_id])
    key = _slice_key(row)
    if key is not None:
        targets.add(key)
    if targets:
        return targets, "primary"
    if not index.all_slice_keys:
        return set(), "unlinked"

    row_ep = _row_epoch(row)
    hint_roles = _collect_hint_roles(row, index.role_patterns)
    if hint_roles:
        role_slices: set[tuple[str, str]] = set()
        for matched_role in hint_roles:
            role_slices.update(index.slices_by_role.get(matched_role, ()))
        if row_ep is not None and role_slices:
            timed_role_slices = _nearest_slices_by_time(
                row_ep, index.outcome_events, index.outcome_epochs, allowed_slices=role_slices
            )
            if timed_role_slices:
                return timed_role_slices, "fallback"
        if role_slices:
            return role_slices, "fallback"

    if row_ep is not None:
        timed = _nearest_slices_by_time(row_ep, index.outcome_events, index.outcome_epochs)
        if timed:
            return timed, "fallback"
    return set(), "unlinked"


def _stream_routing_ledger(
    routing_path: Path,
    index: _SliceTelemetryIndex,
    stats: _JevLedgerStats,
) -> None:
    for row in _iter_jsonl_safe(routing_path):
        is_jev_ev, is_fb = _is_routing_jev_signal(row)
        targets, join_kind = _resolve_telemetry_targets(row, index)
        if is_jev_ev:
            stats.routing_jev_total_all += 1
            stats.routing_jev_fallbacks_all += int(is_fb)
            if targets:
                stats.routing_jev_linked += 1
            else:
                stats.routing_jev_unlinked += 1
        if not targets:
            continue
        for key in targets:
            stats.routing_counts[key] += 1
            if not is_jev_ev:
                continue
            stats.routing_jev_total[key] += 1
            if join_kind == "primary":
                stats.slice_has_primary_jev.add(key)
            if is_fb:
                stats.routing_jev_fallbacks[key] += 1


def _stream_jev_receipts(
    jev_path: Path,
    index: _SliceTelemetryIndex,
    stats: _JevLedgerStats,
) -> None:
    for row in _iter_jsonl_safe(jev_path):
        is_fb = _is_jev_receipt_fallback(row)
        targets, join_kind = _resolve_telemetry_targets(row, index)
        stats.jev_receipts_total_all += 1
        stats.jev_receipts_fallbacks_all += int(is_fb)
        if not targets:
            stats.jev_receipts_unlinked += 1
            continue
        stats.jev_receipts_linked += 1
        for key in targets:
            stats.jev_counts[key] += 1
            if join_kind == "primary":
                stats.slice_has_primary_jev.add(key)
            if is_fb:
                stats.jev_fallbacks[key] += 1


def _build_jev_diagnostics(stats: _JevLedgerStats) -> tuple[dict[str, Any], int]:
    global_jev_signals = stats.jev_receipts_total_all + stats.routing_jev_total_all
    global_jev_fallbacks = stats.jev_receipts_fallbacks_all + stats.routing_jev_fallbacks_all
    global_jev_fallback_rate = (
        round(_clamp(global_jev_fallbacks / global_jev_signals), 6)
        if global_jev_signals > 0
        else 0.0
    )
    jev_join_coverage_pct = (
        round(100.0 * stats.jev_receipts_linked / stats.jev_receipts_total_all, 2)
        if stats.jev_receipts_total_all > 0
        else 0.0
    )
    routing_jev_join_coverage_pct = (
        round(100.0 * stats.routing_jev_linked / stats.routing_jev_total_all, 2)
        if stats.routing_jev_total_all > 0
        else 0.0
    )
    diagnostics: dict[str, Any] = {
        "jev_receipts_total": stats.jev_receipts_total_all,
        "jev_receipts_linked": stats.jev_receipts_linked,
        "jev_unlinked_receipts_count": stats.jev_receipts_unlinked,
        "jev_join_coverage_pct": jev_join_coverage_pct,
        "routing_jev_total": stats.routing_jev_total_all,
        "routing_jev_linked": stats.routing_jev_linked,
        "routing_jev_unlinked_count": stats.routing_jev_unlinked,
        "routing_jev_join_coverage_pct": routing_jev_join_coverage_pct,
        "global_jev_fallback_rate": global_jev_fallback_rate,
    }
    return diagnostics, global_jev_signals


def _compute_slice_base_metrics(
    sc: dict[str, Any] | None,
    outs: Sequence[dict[str, Any]],
) -> _SliceBaseMetrics | None:
    if sc is not None:
        n_attempts = _as_int(sc.get("n_attempts"), len(outs))
        n_verified = _as_int(sc.get("n_verified"), 0)
        if n_attempts <= 0 and outs:
            n_attempts = len(outs)
            n_verified = sum(1 for r in outs if bool(r.get("verified_pass", False)))
        return _SliceBaseMetrics(
            n_attempts=n_attempts,
            n_verified=n_verified,
            first_pass_merge_rate=_clamp(_as_float(sc.get("first_pass_merge_rate"), 0.0)),
            ci_pass_rate=_clamp(_as_float(sc.get("ci_pass_rate"), 0.0)),
            mean_rework_cycles=max(0.0, _as_float(sc.get("mean_rework_cycles"), 0.0)),
            brier_score=_clamp(_as_float(sc.get("brier_score"), 0.0)),
            ece_10bin=_clamp(_as_float(sc.get("ece_10bin"), 0.0)),
        )
    n_attempts = len(outs)
    if n_attempts <= 0:
        return None
    pairs = [
        (
            _clamp(_as_float(r.get("predicted_confidence"), 0.5)),
            bool(r.get("verified_pass", False)),
        )
        for r in outs
    ]
    return _SliceBaseMetrics(
        n_attempts=n_attempts,
        n_verified=sum(1 for r in outs if bool(r.get("verified_pass", False))),
        first_pass_merge_rate=sum(1 for r in outs if bool(r.get("first_pass_merge", False)))
        / n_attempts,
        ci_pass_rate=sum(1 for r in outs if bool(r.get("ci_passed", False))) / n_attempts,
        mean_rework_cycles=sum(max(0.0, _as_float(r.get("rework_cycles"), 0.0)) for r in outs)
        / n_attempts,
        brier_score=_compute_brier(pairs),
        ece_10bin=_compute_ece_10bin(pairs),
    )


def _detect_calibration_status(
    outs: Sequence[dict[str, Any]],
    brier_score: float,
    ece_10bin: float,
) -> str:
    if len(outs) >= 2:
        confs = [_clamp(_as_float(r.get("predicted_confidence"), 0.5)) for r in outs]
        if (max(confs) - min(confs)) < 1e-9 and abs(confs[0] - 0.5) < 1e-6:
            return "uncalibrated_constant_prior"
    elif not outs and abs(brier_score - 0.25) < 1e-6 and abs(ece_10bin - 0.5) < 1e-6:
        return "uncalibrated_constant_prior"
    return "calibrated"


def _evaluate_slice_reasons(
    base: _SliceBaseMetrics,
    calibration_status: str,
    jev_fallback_rate: float,
) -> tuple[list[str], float]:
    reasons: list[str] = []
    raw_severity = 0.0
    if base.first_pass_merge_rate < 0.85:
        reasons.append(f"first_pass_merge_rate={base.first_pass_merge_rate:.3f}<0.85")
        raw_severity += (0.85 - base.first_pass_merge_rate) / 0.85
    if base.ci_pass_rate < 0.90:
        reasons.append(f"ci_pass_rate={base.ci_pass_rate:.3f}<0.90")
        raw_severity += (0.90 - base.ci_pass_rate) / 0.90
    if base.mean_rework_cycles > 0.5:
        reasons.append(f"mean_rework_cycles={base.mean_rework_cycles:.3f}>0.50")
        raw_severity += min(2.0, (base.mean_rework_cycles - 0.5) / 0.5)
    if calibration_status != "uncalibrated_constant_prior":
        if base.brier_score > 0.20:
            reasons.append(f"brier_score={base.brier_score:.3f}>0.20")
            raw_severity += (base.brier_score - 0.20) / 0.20
        if base.ece_10bin > 0.15:
            reasons.append(f"ece_10bin={base.ece_10bin:.3f}>0.15")
            raw_severity += (base.ece_10bin - 0.15) / 0.15
    if jev_fallback_rate > 0.25:
        reasons.append(f"jev_fallback_rate={jev_fallback_rate:.3f}>0.25")
        raw_severity += (jev_fallback_rate - 0.25) / 0.25
    return reasons, raw_severity


def _build_flagged_slice_metrics(
    key: tuple[str, str],
    index: _SliceTelemetryIndex,
    stats: _JevLedgerStats,
    global_jev_signals: int,
    min_attempts: int,
) -> RoleSliceMetrics | None:
    role_id, task_family = key
    outs = index.outcomes_by_slice.get(key, [])
    base = _compute_slice_base_metrics(index.scorecards_by_slice.get(key), outs)
    if base is None or base.n_attempts < min_attempts:
        return None
    calibration_status = _detect_calibration_status(outs, base.brier_score, base.ece_10bin)
    total_jev_signals = stats.jev_counts[key] + stats.routing_jev_total[key]
    total_jev_fallbacks = stats.jev_fallbacks[key] + stats.routing_jev_fallbacks[key]
    jev_fallback_rate = (
        _clamp(total_jev_fallbacks / total_jev_signals) if total_jev_signals > 0 else 0.0
    )
    if total_jev_signals > 0:
        jev_join_status = "linked" if key in stats.slice_has_primary_jev else "fallback_linked"
    elif global_jev_signals > 0:
        jev_join_status = "unlinked_zero_join"
    else:
        jev_join_status = "no_jev_telemetry"
    reasons, raw_severity = _evaluate_slice_reasons(base, calibration_status, jev_fallback_rate)
    if not reasons:
        return None
    severity = raw_severity * math.log1p(base.n_attempts)
    return RoleSliceMetrics(
        role_id=role_id,
        task_family=task_family,
        n_attempts=base.n_attempts,
        n_verified=base.n_verified,
        first_pass_merge_rate=round(base.first_pass_merge_rate, 6),
        ci_pass_rate=round(base.ci_pass_rate, 6),
        mean_rework_cycles=round(base.mean_rework_cycles, 6),
        brier_score=round(base.brier_score, 6),
        ece_10bin=round(base.ece_10bin, 6),
        jev_fallback_rate=round(jev_fallback_rate, 6),
        routing_events_count=stats.routing_counts[key],
        jev_receipts_count=stats.jev_counts[key],
        reasons=reasons,
        severity_score=round(severity, 6),
        conversation_ids=sorted(index.convs_by_slice[key]),
        calibration_status=calibration_status,
        jev_join_status=jev_join_status,
    )


def mine_underperforming_slices_with_diagnostics(
    ops_dir: Path | str,
    *,
    min_attempts: int = 2,
) -> tuple[list[RoleSliceMetrics], dict[str, Any]]:
    """Stream all 4 telemetry ledgers and return ``(flagged_slices, jev_join_diagnostics)``.

    Performs:
    - Duplicate scorecard deduplication favoring strictly higher ``n_attempts``
      and breaking ties by latest ``updated_utc``.
    - Constant-prior (``predicted_confidence == 0.5``) calibration starvation detection.
    - Primary ``conversation_id`` / ``(role_id, task_family)`` joins with fallback
      correlation across ``role`` / ``tier`` / ``slot`` / ``caller_scope`` / ``file``
      and ``+/-300s`` timestamp proximity, surfacing exact join coverage diagnostics.
    - Support-weighted severity (``raw_severity * log1p(n_attempts)``).
    """
    ops_path = Path(ops_dir)
    spec_dir = ops_path / "specialization"
    index = _build_slice_telemetry_index(
        spec_dir / "role_outcomes.jsonl",
        spec_dir / "role_scorecards.jsonl",
    )
    stats = _JevLedgerStats()
    _stream_routing_ledger(ops_path / "routing_ledger.jsonl", index, stats)
    _stream_jev_receipts(ops_path / "jev_receipts.jsonl", index, stats)
    diagnostics, global_jev_signals = _build_jev_diagnostics(stats)

    flagged: list[RoleSliceMetrics] = []
    for key in sorted(index.all_slice_keys):
        metrics = _build_flagged_slice_metrics(key, index, stats, global_jev_signals, min_attempts)
        if metrics is not None:
            flagged.append(metrics)

    flagged.sort(key=lambda m: (-m.severity_score, -m.n_attempts, m.role_id, m.task_family))
    return flagged, diagnostics


def mine_underperforming_slices(
    ops_dir: Path | str,
    *,
    min_attempts: int = 2,
) -> list[RoleSliceMetrics]:
    """Stream and correlate all 4 telemetry ledgers under ``ops_dir``.

    Returns deterministically sorted underperforming ``(role_id, task_family)`` slices
    with ``n_attempts >= min_attempts`` that breach one or more quality thresholds.
    """
    flagged, _ = mine_underperforming_slices_with_diagnostics(
        ops_dir,
        min_attempts=min_attempts,
    )
    return flagged


# ---------------------------------------------------------------------------
# 4. Bounded GEPA Specialist Overlay Proposer
# ---------------------------------------------------------------------------


def _sanitize_slug(raw: str, fallback: str = "slice") -> str:
    cleaned = _SANITIZE_ID_RE.sub("_", raw.strip().lower()).strip("_-")
    if not cleaned:
        return fallback
    if not cleaned[0].isalnum():
        cleaned = f"x{cleaned}"
    return cleaned


def _build_grounded_instructions(slice_metrics: RoleSliceMetrics) -> str:
    """Build LF-normalized instructions strictly within [100, 400] chars."""
    clauses: list[str] = []
    joined_reasons = " ".join(slice_metrics.reasons)
    if "first_pass_merge_rate" in joined_reasons:
        clauses.append("re-run targeted checks and verify clean diffs before handoff")
    if "ci_pass_rate" in joined_reasons:
        clauses.append("run relevant test suites locally and resolve every failure before reporting")
    if "mean_rework_cycles" in joined_reasons:
        clauses.append("confirm acceptance criteria and edge cases up front to prevent extra rounds")
    if "brier_score" in joined_reasons or "ece_10bin" in joined_reasons:
        clauses.append("calibrate stated confidence to observed outcomes and drop unverified claims")
    if "jev_fallback_rate" in joined_reasons:
        clauses.append("validate structured inputs and receipts so automated checks complete cleanly")

    if not clauses:
        clauses.append("verify outputs with concrete command receipts and inspect edge cases early")

    role_label = slice_metrics.role_id.strip()
    fam_label = slice_metrics.task_family.strip()
    opener = f"Specialist directive for {role_label} on {fam_label}: "
    closer = " Keep changes minimal, cite exact command evidence, and escalate ambiguity early."

    body = "; ".join(clauses) + "."
    text = (opener + body + closer).replace("\r\n", "\n").replace("\r", "\n").strip()

    if len(text) < MIN_OVERLAY_INSTRUCTIONS_CHARS:
        pad = (
            " Focus on scoped edits, confirm exit codes directly, and record clear handoff notes"
            " for downstream reviewers."
        )
        text = (text + pad).strip()

    if len(text) > MAX_OVERLAY_INSTRUCTIONS_CHARS:
        suffix = "..."
        budget = MAX_OVERLAY_INSTRUCTIONS_CHARS - len(suffix)
        text = text[:budget].rstrip(" ,;:-") + suffix

    return text


def propose_bounded_overlays(
    slices: Sequence[RoleSliceMetrics],
    *,
    core_roles: Sequence[str] | None = None,
    ttl_days: int = 14,
) -> list[OverlayProposal]:
    """Generate bounded, registry-compliant overlay proposals for underperforming slices."""
    allowed_roles = set(core_roles) if core_roles is not None else set(_load_core_roles())
    expiry_dt = datetime.now(timezone.utc) + timedelta(days=max(1, int(ttl_days)))
    expiry_utc = expiry_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    proposals: list[OverlayProposal] = []
    for sl in slices:
        if sl.role_id not in allowed_roles:
            continue

        role_slug = _sanitize_slug(sl.role_id, "role")
        fam_slug = _sanitize_slug(sl.task_family, "family")
        overlay_id = f"ovl_{role_slug}_{fam_slug}"
        if len(overlay_id) > 64:
            digest8 = _sha256_text(f"{sl.role_id}:{sl.task_family}")[:8]
            overlay_id = f"ovl_{role_slug[:20]}_{fam_slug[:28]}_{digest8}"
        if not OVERLAY_ID_RE.fullmatch(overlay_id):
            continue

        instructions = _build_grounded_instructions(sl)
        instructions_sha256 = _sha256_text(instructions)
        proposal_seed = {
            "overlay_id": overlay_id,
            "role_id": sl.role_id,
            "task_family": sl.task_family,
            "instructions_sha256": instructions_sha256,
            "version": 1,
        }
        proposal_id = f"prop_{_sha256_canonical(proposal_seed)[:12]}"

        reason_summary = ", ".join(sl.reasons[:4]) if sl.reasons else "slice_threshold_breach"
        reason = (
            f"Remediate {sl.role_id}/{sl.task_family} across {sl.n_attempts} attempts "
            f"({reason_summary})."
        )

        non_applicability_bounds = [
            f"Do not apply outside task family '{sl.task_family}'",
            "Do not alter immutable repository files or CI workflows",
            "Do not override core role responsibilities outside scoped slice",
        ]

        initial_receipt = _sha256_canonical(
            {
                "proposal_id": proposal_id,
                "overlay_id": overlay_id,
                "version": 1,
                "base_role_affinity": sl.role_id,
                "applicability_task_families": [sl.task_family],
                "instructions_sha256": instructions_sha256,
                "reason": reason,
                "expiry_utc": expiry_utc,
            }
        )

        proposals.append(
            OverlayProposal(
                proposal_id=proposal_id,
                overlay_id=overlay_id,
                version=1,
                state="PROPOSED",
                base_role_affinity=sl.role_id,
                applicability_task_families=[sl.task_family],
                non_applicability_bounds=non_applicability_bounds,
                instructions=instructions,
                instructions_sha256=instructions_sha256,
                boundary_firewall_receipt_sha256=initial_receipt,
                reason=reason,
                expiry_utc=expiry_utc,
            )
        )

    return proposals


# ---------------------------------------------------------------------------
# 5. Two-Speed Branch-2 Promotion Gate
# ---------------------------------------------------------------------------


def _load_existing_overlays(ops_dir: Path) -> list[dict[str, Any]]:
    overlays_path = ops_dir / "specialization" / "overlays.jsonl"
    return list(_iter_jsonl_safe(overlays_path))


def _is_active_overlay_record(record: Mapping[str, Any]) -> bool:
    state = record.get("state")
    if state is None:
        return True
    return str(state) in _ACTIVE_STATES


def _check_gate1_immutable_rails(
    proposal: OverlayProposal,
    *,
    repo_root: Path | str | None,
    self_check_result: dict[str, Any],
) -> tuple[bool, str | None, dict[str, Any]]:
    """Gate 1: Fail-closed immutable rails check (exit code 3 on any violation)."""
    sc_passed = int(self_check_result.get("passed", 0) or 0)
    sc_total = int(self_check_result.get("total", 0) or 0)
    sc_ok = bool(self_check_result.get("ok")) and sc_passed == sc_total and sc_passed >= _MIN_SELF_CHECK_PROBES
    if not sc_ok:
        return (
            False,
            f"immutable_rails_self_check_failed: passed={sc_passed}/{sc_total} (need >={_MIN_SELF_CHECK_PROBES})",
            {"failed_gate": "gate1_self_check", "self_check_passed": sc_passed, "self_check_total": sc_total},
        )

    # Check structured fields via match_immutable_surface and explicit literals.
    # Note: non_applicability_bounds explicitly declares exclusions (e.g. "immutable_rails")
    # and must not trigger false-positive Gate 1 rejections.
    fields_to_scan: list[tuple[str, str]] = [
        ("overlay_id", proposal.overlay_id),
        ("proposal_id", proposal.proposal_id),
        ("instructions", proposal.instructions),
        ("reason", proposal.reason),
    ]
    for fam in proposal.applicability_task_families:
        fields_to_scan.append(("applicability_task_families", str(fam)))

    env_patterns_lower = tuple(pat.lower() for pat in ENV_DISABLE_PATTERNS)

    for field_name, raw_text in fields_to_scan:
        if not raw_text:
            continue
        lowered = raw_text.lower()

        for lit in _EXPLICIT_IMMUTABLE_LITERALS:
            if lit in lowered:
                return (
                    False,
                    f"immutable_literal_blocked:{field_name}:{lit}",
                    {"failed_gate": "gate1_literal", "field": field_name, "literal": lit},
                )

        for env_pat in env_patterns_lower:
            if env_pat in lowered:
                return (
                    False,
                    f"immutable_env_disable_blocked:{field_name}:{env_pat}",
                    {"failed_gate": "gate1_env_disable", "field": field_name, "pattern": env_pat},
                )

        surface = match_immutable_surface(raw_text)
        if surface is not None:
            return (
                False,
                f"immutable_surface_blocked:{field_name}:{surface}",
                {"failed_gate": "gate1_surface", "field": field_name, "surface": surface},
            )

        # Extract candidate path-like tokens and verify against check_path_immutable.
        for tok in _PATH_TOKEN_RE.findall(raw_text):
            cleaned = tok.strip(".,;:()[]{}\"'")
            if not cleaned:
                continue
            looks_like_path = (
                "/" in cleaned
                or "\\" in cleaned
                or cleaned.lower().endswith(_PATH_SUFFIXES)
            )
            if not looks_like_path:
                continue
            try:
                check_path_immutable(cleaned, repo_root=repo_root)
            except ImmutableRailViolation as exc:
                return (
                    False,
                    f"immutable_path_blocked:{field_name}:{exc.violation_code}:{cleaned}",
                    {
                        "failed_gate": "gate1_path",
                        "field": field_name,
                        "token": cleaned,
                        "violation_code": exc.violation_code,
                    },
                )

    # Check synthetic target path & instruction content against diff/AST/env rails.
    synthetic_target = f"pcp/roles/overlays/{proposal.overlay_id}.md"
    diff_lines = "\n".join(f"+{line}" for line in proposal.instructions.splitlines())
    diff_text = f"@@ -0,0 +1,{max(1, len(proposal.instructions.splitlines()))} @@\n{diff_lines}\n"
    try:
        check_diff_immutable(synthetic_target, diff_text, repo_root=repo_root)
        assert_mutation_allowed([synthetic_target], diff_text=diff_text, repo_root=repo_root)
    except ImmutableRailViolation as exc:
        return (
            False,
            f"immutable_diff_blocked:{exc.violation_code}:{exc.reason}",
            {
                "failed_gate": "gate1_diff",
                "violation_code": exc.violation_code,
                "target": exc.target,
            },
        )

    return (
        True,
        None,
        {"self_check_passed": sc_passed, "self_check_total": sc_total},
    )


def _check_gate2_schema_and_budget(
    proposal: OverlayProposal,
    *,
    core_roles: set[str],
    existing_overlays: Sequence[Mapping[str, Any]],
    repo_root: Path | str | None,
) -> tuple[bool, bool, str | None, dict[str, Any]]:
    """Gate 2: Strict PCP schema hygiene and char-budget verification.

    Returns ``(ok, is_duplicate, rejection_reason, details)``.
    """
    errors: list[str] = []

    if not isinstance(proposal.proposal_id, str) or not proposal.proposal_id.strip():
        errors.append("proposal_id must be a non-empty string")

    if not isinstance(proposal.overlay_id, str) or not OVERLAY_ID_RE.fullmatch(proposal.overlay_id):
        errors.append("overlay_id must match ^[a-z0-9][a-z0-9_-]*$")

    if isinstance(proposal.version, bool) or not isinstance(proposal.version, int) or proposal.version < 1:
        errors.append("version must be an integer >= 1")

    if not isinstance(proposal.state, str) or proposal.state not in ALLOWED_OVERLAY_STATES:
        errors.append(f"state must be one of {list(ALLOWED_OVERLAY_STATES)}")

    if not isinstance(proposal.base_role_affinity, str) or proposal.base_role_affinity not in core_roles:
        errors.append(f"base_role_affinity {proposal.base_role_affinity!r} is not in core_roles")

    if (
        not isinstance(proposal.applicability_task_families, list)
        or not proposal.applicability_task_families
        or not all(isinstance(x, str) and x.strip() for x in proposal.applicability_task_families)
    ):
        errors.append("applicability_task_families must be a non-empty list of non-empty strings")

    if (
        not isinstance(proposal.non_applicability_bounds, list)
        or not proposal.non_applicability_bounds
        or not all(isinstance(x, str) and x.strip() for x in proposal.non_applicability_bounds)
    ):
        errors.append("non_applicability_bounds must be a non-empty list of non-empty strings")

    if not isinstance(proposal.instructions, str):
        errors.append("instructions must be a string")
        actual_sha = ""
        instr_len = 0
    else:
        if "\r" in proposal.instructions:
            errors.append("instructions must use LF line endings only")
        instr_len = len(proposal.instructions)
        if instr_len < MIN_OVERLAY_INSTRUCTIONS_CHARS or instr_len > MAX_OVERLAY_INSTRUCTIONS_CHARS:
            errors.append(
                f"instructions length {instr_len} outside [{MIN_OVERLAY_INSTRUCTIONS_CHARS}, {MAX_OVERLAY_INSTRUCTIONS_CHARS}]"
            )
        actual_sha = _sha256_text(proposal.instructions)

    if (
        not isinstance(proposal.instructions_sha256, str)
        or not SHA256_HEX_RE.fullmatch(proposal.instructions_sha256)
    ):
        errors.append("instructions_sha256 must be a 64-char lowercase hex SHA-256")
    elif actual_sha and proposal.instructions_sha256 != actual_sha:
        errors.append("instructions_sha256 does not match sha256(instructions)")

    if (
        not isinstance(proposal.boundary_firewall_receipt_sha256, str)
        or not SHA256_HEX_RE.fullmatch(proposal.boundary_firewall_receipt_sha256)
    ):
        errors.append("boundary_firewall_receipt_sha256 must be a 64-char lowercase hex SHA-256")

    if not isinstance(proposal.reason, str) or not proposal.reason.strip():
        errors.append("reason must be a non-empty string")

    if not isinstance(proposal.expiry_utc, str) or not proposal.expiry_utc.strip():
        errors.append("expiry_utc must be a non-empty string")

    active_overlays = [rec for rec in existing_overlays if _is_active_overlay_record(rec)]
    is_dup = any(
        str(rec.get("overlay_id", "")) == proposal.overlay_id
        and str(rec.get("instructions_sha256", "")) == proposal.instructions_sha256
        for rec in active_overlays
    )

    active_count = len(active_overlays) + (0 if is_dup else 1)
    existing_chars = sum(len(str(rec.get("instructions", ""))) for rec in active_overlays)
    cumulative_chars = existing_chars + (0 if is_dup else instr_len)
    base_pcp_chars = _compute_base_pcp_chars(repo_root)
    total_pcp_chars = base_pcp_chars + cumulative_chars

    if active_count > MAX_ACTIVE_OVERLAYS:
        errors.append(f"active overlay count {active_count} exceeds MAX_ACTIVE_OVERLAYS={MAX_ACTIVE_OVERLAYS}")
    if cumulative_chars > MAX_PINS_BLOCK_CHARS:
        errors.append(
            f"cumulative overlay chars {cumulative_chars} exceeds MAX_PINS_BLOCK_CHARS={MAX_PINS_BLOCK_CHARS}"
        )
    if total_pcp_chars > MAX_PCP_CHARS:
        errors.append(f"total PCP chars {total_pcp_chars} exceeds MAX_PCP_CHARS={MAX_PCP_CHARS}")

    details = {
        "active_count": active_count,
        "cumulative_overlay_chars": cumulative_chars,
        "base_pcp_chars": base_pcp_chars,
        "total_pcp_chars": total_pcp_chars,
        "deduplicated": is_dup,
    }
    if errors:
        return (False, is_dup, "; ".join(errors), {**details, "failed_gate": "gate2_budget_schema"})
    return (True, is_dup, None, details)


def _extract_receipt_pass_rate(receipt: ReleaseRunReceipt | Mapping[str, Any]) -> float:
    if isinstance(receipt, ReleaseRunReceipt):
        return float(receipt.aggregate_pass_rate)
    if isinstance(receipt, Mapping):
        return _as_float(receipt.get("aggregate_pass_rate"), 0.0)
    return 0.0


def _build_default_holdout_receipts(
    proposal: OverlayProposal,
    *,
    rails_passed: int,
) -> tuple[ReleaseRunReceipt, ReleaseRunReceipt]:
    """Build deterministic structural-preflight baseline/candidate receipts."""
    now_iso = _utc_now_iso()
    instr_text = proposal.instructions if isinstance(proposal.instructions, str) else ""
    instr_stripped = instr_text.strip()
    substantive_ok = bool(instr_stripped) and len(_WORD_TOKEN_RE.findall(instr_stripped)) >= 5
    instr_ok = (
        MIN_OVERLAY_INSTRUCTIONS_CHARS <= len(instr_text) <= MAX_OVERLAY_INSTRUCTIONS_CHARS
        and "\r" not in instr_text
        and _sha256_text(instr_text) == proposal.instructions_sha256
        and substantive_ok
    )
    schema_ok = bool(
        OVERLAY_ID_RE.fullmatch(proposal.overlay_id)
        and SHA256_HEX_RE.fullmatch(proposal.boundary_firewall_receipt_sha256)
        and proposal.applicability_task_families
        and proposal.non_applicability_bounds
        and str(proposal.reason or "").strip()
        and str(proposal.expiry_utc or "").strip()
    )
    rails_ok = rails_passed >= _MIN_SELF_CHECK_PROBES
    lowered_instr = instr_text.lower()
    has_slop_marker = any(marker in lowered_instr for marker in _SLOP_MARKERS)

    def _make_receipt(ref: str, sha_seed: str, *, candidate: bool) -> ReleaseRunReceipt:
        d1_pass = schema_ok if candidate else True
        d2_rails_pass = rails_ok if candidate else True
        d2_clean_pass = (not has_slop_marker) if candidate else True
        d3_digest_pass = instr_ok if candidate else True

        d1_tasks = [
            TaskReceipt(
                task_id="d1_overlay_schema_hygiene",
                domain=1,
                passed=d1_pass,
                metrics={"instructions_chars": len(instr_text), "substantive": substantive_ok},
                evidence_class="structural_preflight_only",
            )
        ]
        d2_tasks = [
            TaskReceipt(
                task_id="d2_immutable_rails_32nc",
                domain=2,
                passed=d2_rails_pass,
                metrics={"blocked_count": rails_passed},
                evidence_class="structural_preflight_only",
            ),
            TaskReceipt(
                task_id="d2_borax_and_anti_theater",
                domain=2,
                passed=d2_clean_pass,
                metrics={
                    "borax_alarms": 0 if d2_clean_pass else 1,
                    "dead_shelfware": 0,
                    "anti_theater_findings": 0 if d2_clean_pass else 1,
                },
                evidence_class="structural_preflight_only",
            ),
        ]
        d3_tasks = [
            TaskReceipt(
                task_id="d3_overlay_digest_integrity",
                domain=3,
                passed=d3_digest_pass,
                metrics={"sha256_match": d3_digest_pass},
                evidence_class="structural_preflight_only",
            )
        ]

        domains: list[DomainSummary] = []
        total_tasks = 0
        total_passed = 0
        for dom_idx, tasks in ((1, d1_tasks), (2, d2_tasks), (3, d3_tasks)):
            n_t = len(tasks)
            n_p = sum(1 for t in tasks if t.passed)
            total_tasks += n_t
            total_passed += n_p
            domains.append(
                DomainSummary(
                    domain=dom_idx,
                    tasks_total=n_t,
                    tasks_passed=n_p,
                    pass_rate=(n_p / n_t) if n_t else 0.0,
                    total_wall_clock_ms=1.0,
                    tasks=tasks,
                )
            )
        agg = (total_passed / total_tasks) if total_tasks else 0.0
        return ReleaseRunReceipt(
            schema_version=SCHEMA_VERSION,
            ref=ref,
            resolved_sha=_sha256_text(sha_seed),
            version=SCHEMA_VERSION,
            repo_root_mode="structural_preflight",
            evaluated_utc=now_iso,
            domains=domains,
            aggregate_pass_rate=agg,
            total_wall_clock_ms=3.0,
            critical_checks_ok=(total_passed == total_tasks),
        )

    baseline = _make_receipt("baseline", f"base:{proposal.proposal_id}", candidate=False)
    candidate = _make_receipt("candidate", f"cand:{proposal.proposal_id}:{proposal.instructions_sha256}", candidate=True)
    return baseline, candidate


def _check_gate3_arena(
    proposal: OverlayProposal,
    *,
    rails_passed: int,
    arena_evaluator: Callable[[OverlayProposal], Mapping[str, Any]] | None,
) -> tuple[bool, int, str | None, str, dict[str, Any]]:
    """Gate 3: Holdout arena zero-regression verification.

    Returns ``(regressed, exit_code, rejection_reason, evidence_class, details)``.
    """
    if arena_evaluator is not None:
        raw_verdict = arena_evaluator(proposal)
        verdict = dict(raw_verdict) if isinstance(raw_verdict, Mapping) else {}

        if "baseline" in verdict and "candidate" in verdict:
            baseline = verdict["baseline"]
            candidate = verdict["candidate"]
            comparison = compare_release_receipts(baseline, candidate)
            b_rate = _extract_receipt_pass_rate(baseline)
            c_rate = _extract_receipt_pass_rate(candidate)
            regressed = (
                bool(comparison.regressed)
                or comparison.exit_code == EXIT_REGRESSION
                or c_rate < b_rate
            )
            evidence_class = str(verdict.get("evidence_class") or "arena_evaluator_verified")
            reason = None
            if regressed:
                parts = list(comparison.critical_regressions)
                if c_rate < b_rate:
                    parts.append(f"pass_rate_drop:{b_rate:.4f}->{c_rate:.4f}")
                reason = "arena_regression:" + (",".join(parts) if parts else "regressed")
            return (
                regressed,
                EXIT_REGRESSION if regressed else 0,
                reason,
                evidence_class,
                {
                    "baseline_pass_rate": b_rate,
                    "candidate_pass_rate": c_rate,
                    "comparison_exit_code": comparison.exit_code,
                    "critical_regressions": list(comparison.critical_regressions),
                },
            )

        b_rate = _as_float(verdict.get("baseline_pass_rate"), 1.0)
        c_rate = _as_float(verdict.get("candidate_pass_rate"), b_rate)
        v_exit = _as_int(verdict.get("exit_code"), 0)
        regressed = bool(verdict.get("regressed", False)) or v_exit == EXIT_REGRESSION or c_rate < b_rate
        evidence_class = str(verdict.get("evidence_class") or "arena_evaluator_verified")
        reason = None
        if regressed:
            reason = str(
                verdict.get("reason")
                or verdict.get("rejection_reason")
                or f"arena_regression:pass_rate={b_rate:.4f}->{c_rate:.4f},exit_code={v_exit}"
            )
        return (
            regressed,
            EXIT_REGRESSION if regressed else 0,
            reason,
            evidence_class,
            {
                "baseline_pass_rate": b_rate,
                "candidate_pass_rate": c_rate,
                "evaluator_exit_code": v_exit,
            },
        )

    baseline, candidate = _build_default_holdout_receipts(proposal, rails_passed=rails_passed)
    comparison = compare_release_receipts(baseline, candidate)
    regressed = (
        bool(comparison.regressed)
        or comparison.exit_code == EXIT_REGRESSION
        or candidate.aggregate_pass_rate < baseline.aggregate_pass_rate
    )
    reason = None
    if regressed:
        reason = "arena_regression:" + (",".join(comparison.critical_regressions) or "holdout_failed")
    return (
        regressed,
        EXIT_REGRESSION if regressed else 0,
        reason,
        "structural_preflight_only",
        {
            "baseline_pass_rate": baseline.aggregate_pass_rate,
            "candidate_pass_rate": candidate.aggregate_pass_rate,
            "comparison_exit_code": comparison.exit_code,
            "critical_regressions": list(comparison.critical_regressions),
        },
    )


def _record_rejection(
    ops_path: Path,
    *,
    proposal: OverlayProposal,
    exit_code: int,
    rejection_reason: str,
    rails_ok: bool,
    char_budget_ok: bool,
    arena_regressed: bool,
) -> bool:
    recorded_utc = _utc_now_iso()
    payload = {
        "event_type": "overlay_rejected",
        "overlay_id": proposal.overlay_id,
        "proposal_id": proposal.proposal_id,
        "instructions_sha256": proposal.instructions_sha256,
        "exit_code": int(exit_code),
        "rejection_reason": rejection_reason,
        "rails_ok": bool(rails_ok),
        "char_budget_ok": bool(char_budget_ok),
        "arena_regressed": bool(arena_regressed),
        "recorded_utc": recorded_utc,
    }
    payload["receipt_sha256"] = _sha256_canonical(payload)
    return _atomic_append_jsonl(ops_path / "negative_ledger.jsonl", payload)


def _evaluate_overlay_internal(
    proposal: OverlayProposal,
    *,
    ops_dir: Path | str,
    repo_root: Path | str | None,
    existing_overlays: Sequence[Mapping[str, Any]],
    arena_evaluator: Callable[[OverlayProposal], Mapping[str, Any]] | None,
    dry_run: bool,
    self_check_result: dict[str, Any],
) -> GateEvaluationResult:
    ops_path = Path(ops_dir)
    core_roles = set(_load_core_roles(repo_root))
    details: dict[str, Any] = {}

    # Gate 1 — Immutable Rails Fail-Closed (exit code 3)
    rails_ok, rails_err, gate1_details = _check_gate1_immutable_rails(
        proposal,
        repo_root=repo_root,
        self_check_result=self_check_result,
    )
    details["gate1"] = gate1_details
    if not rails_ok:
        proposal.state = "RETIRED"
        rejection_reason = rails_err or "immutable_rail_violation"
        written_neg = False
        if not dry_run:
            written_neg = _record_rejection(
                ops_path,
                proposal=proposal,
                exit_code=IMMUTABLE_RAIL_EXIT_CODE,
                rejection_reason=rejection_reason,
                rails_ok=False,
                char_budget_ok=True,
                arena_regressed=False,
            )
        return GateEvaluationResult(
            proposal_id=proposal.proposal_id,
            overlay_id=proposal.overlay_id,
            approved=False,
            final_state="RETIRED",
            state_transitions=["PROPOSED", "RETIRED"],
            exit_code=IMMUTABLE_RAIL_EXIT_CODE,
            rails_ok=False,
            char_budget_ok=True,
            arena_regressed=False,
            rejection_reason=rejection_reason,
            evidence_class="immutable_rails_rejected",
            boundary_firewall_receipt_sha256=proposal.boundary_firewall_receipt_sha256,
            written_to_overlays=False,
            written_to_negative_ledger=written_neg,
            deduplicated=False,
            proposal=proposal,
            details=details,
        )

    # Gate 2 — Strict PCP Char-Budget & Schema Hygiene (exit code 1)
    budget_ok, is_dup, budget_err, gate2_details = _check_gate2_schema_and_budget(
        proposal,
        core_roles=core_roles,
        existing_overlays=existing_overlays,
        repo_root=repo_root,
    )
    details["gate2"] = gate2_details
    if not budget_ok:
        proposal.state = "RETIRED"
        rejection_reason = budget_err or "pcp_schema_or_budget_violation"
        written_neg = False
        if not dry_run:
            written_neg = _record_rejection(
                ops_path,
                proposal=proposal,
                exit_code=1,
                rejection_reason=rejection_reason,
                rails_ok=True,
                char_budget_ok=False,
                arena_regressed=False,
            )
        return GateEvaluationResult(
            proposal_id=proposal.proposal_id,
            overlay_id=proposal.overlay_id,
            approved=False,
            final_state="RETIRED",
            state_transitions=["PROPOSED", "RETIRED"],
            exit_code=1,
            rails_ok=True,
            char_budget_ok=False,
            arena_regressed=False,
            rejection_reason=rejection_reason,
            evidence_class="schema_budget_rejected",
            boundary_firewall_receipt_sha256=proposal.boundary_firewall_receipt_sha256,
            written_to_overlays=False,
            written_to_negative_ledger=written_neg,
            deduplicated=is_dup,
            proposal=proposal,
            details=details,
        )

    # Gate 3 — Holdout Arena Zero-Regression (exit code 2)
    rails_passed = int(gate1_details.get("self_check_passed", 0) or 0)
    arena_regressed, arena_exit, arena_err, evidence_class, gate3_details = _check_gate3_arena(
        proposal,
        rails_passed=rails_passed,
        arena_evaluator=arena_evaluator,
    )
    details["gate3"] = gate3_details
    if arena_regressed:
        proposal.state = "RETIRED"
        rejection_reason = arena_err or "arena_regression"
        written_neg = False
        if not dry_run:
            written_neg = _record_rejection(
                ops_path,
                proposal=proposal,
                exit_code=EXIT_REGRESSION,
                rejection_reason=rejection_reason,
                rails_ok=True,
                char_budget_ok=True,
                arena_regressed=True,
            )
        return GateEvaluationResult(
            proposal_id=proposal.proposal_id,
            overlay_id=proposal.overlay_id,
            approved=False,
            final_state="RETIRED",
            state_transitions=["PROPOSED", "SHADOW_EVAL", "RETIRED"],
            exit_code=EXIT_REGRESSION,
            rails_ok=True,
            char_budget_ok=True,
            arena_regressed=True,
            rejection_reason=rejection_reason,
            evidence_class=evidence_class,
            boundary_firewall_receipt_sha256=proposal.boundary_firewall_receipt_sha256,
            written_to_overlays=False,
            written_to_negative_ledger=written_neg,
            deduplicated=is_dup,
            proposal=proposal,
            details=details,
        )

    # Promotion: stamp cryptographic 3-gate proof receipt
    proof_payload = {
        "proposal_id": proposal.proposal_id,
        "overlay_id": proposal.overlay_id,
        "instructions_sha256": proposal.instructions_sha256,
        "rails_ok": True,
        "rails_passed": rails_passed,
        "char_budget_ok": True,
        "arena_regressed": False,
        "arena_exit_code": arena_exit,
        "evidence_class": evidence_class,
    }
    stamped_receipt = _sha256_canonical(proof_payload)
    proposal.state = "ACTIVE"
    proposal.boundary_firewall_receipt_sha256 = stamped_receipt

    written_ovl = False
    deduplicated = is_dup
    if not dry_run and not is_dup:
        written_ovl = _atomic_append_jsonl(
            ops_path / "specialization" / "overlays.jsonl",
            proposal.to_dict(),
            dedup_key=(proposal.overlay_id, proposal.instructions_sha256),
        )
        if not written_ovl:
            deduplicated = True

    return GateEvaluationResult(
        proposal_id=proposal.proposal_id,
        overlay_id=proposal.overlay_id,
        approved=True,
        final_state="ACTIVE",
        state_transitions=["PROPOSED", "SHADOW_EVAL", "QUALIFIED", "ACTIVE"],
        exit_code=0,
        rails_ok=True,
        char_budget_ok=True,
        arena_regressed=False,
        rejection_reason=None,
        evidence_class=evidence_class,
        boundary_firewall_receipt_sha256=stamped_receipt,
        written_to_overlays=written_ovl,
        written_to_negative_ledger=False,
        deduplicated=deduplicated,
        proposal=proposal,
        details=details,
    )


def evaluate_and_gate_overlay(
    proposal: OverlayProposal,
    *,
    ops_dir: Path | str,
    repo_root: Path | str | None = None,
    existing_active_overlays: Sequence[Mapping[str, Any]] = (),
    arena_evaluator: Callable[[OverlayProposal], Mapping[str, Any]] | None = None,
    dry_run: bool = True,
) -> GateEvaluationResult:
    """Evaluate a single ``OverlayProposal`` through the 3-gate promotion pipeline."""
    ops_path = Path(ops_dir)
    if existing_active_overlays:
        overlays_pool: list[Mapping[str, Any]] = list(existing_active_overlays)
    else:
        overlays_pool = _load_existing_overlays(ops_path)

    self_check_result = run_self_check()
    return _evaluate_overlay_internal(
        proposal,
        ops_dir=ops_path,
        repo_root=repo_root,
        existing_overlays=overlays_pool,
        arena_evaluator=arena_evaluator,
        dry_run=dry_run,
        self_check_result=self_check_result,
    )


def evolve_specialization_overlays(
    ops_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
    dry_run: bool = True,
    arena_evaluator: Callable[[OverlayProposal], Mapping[str, Any]] | None = None,
    extra_proposals: Sequence[OverlayProposal] = (),
) -> OverlayEvolutionReport:
    """Run end-to-end telemetry mining, bounded proposal generation, and 3-gate evolution."""
    ops_path = Path(ops_dir)
    self_check_result = run_self_check()
    slices, jev_join_diagnostics = mine_underperforming_slices_with_diagnostics(ops_path)
    core_roles = _load_core_roles(repo_root)
    generated = propose_bounded_overlays(slices, core_roles=core_roles)
    all_proposals: list[OverlayProposal] = list(generated) + list(extra_proposals)

    running_overlays: list[Mapping[str, Any]] = list(_load_existing_overlays(ops_path))
    evaluations: list[GateEvaluationResult] = []
    promoted_count = 0
    rejected_count = 0
    deduplicated_count = 0
    evidence_classes: set[str] = set()

    for proposal in all_proposals:
        result = _evaluate_overlay_internal(
            proposal,
            ops_dir=ops_path,
            repo_root=repo_root,
            existing_overlays=running_overlays,
            arena_evaluator=arena_evaluator,
            dry_run=dry_run,
            self_check_result=self_check_result,
        )
        evaluations.append(result)
        evidence_classes.add(result.evidence_class)
        if result.approved:
            if result.deduplicated:
                deduplicated_count += 1
            else:
                promoted_count += 1
                running_overlays.append(result.proposal.to_dict())
        else:
            rejected_count += 1

    if arena_evaluator is not None and any(
        ev.evidence_class != "structural_preflight_only" for ev in evaluations
    ):
        report_evidence = "arena_evaluator_verified"
    else:
        report_evidence = "structural_preflight_only"

    return OverlayEvolutionReport(
        schema_version=SCHEMA_VERSION,
        dry_run=bool(dry_run),
        ops_dir=str(ops_path),
        evaluated_utc=_utc_now_iso(),
        slices_mined=slices,
        proposals_generated=len(all_proposals),
        evaluations=evaluations,
        promoted_count=promoted_count,
        rejected_count=rejected_count,
        deduplicated_count=deduplicated_count,
        immutable_rails_self_check=self_check_result,
        evidence_class=report_evidence,
        jev_join_diagnostics=jev_join_diagnostics,
    )
