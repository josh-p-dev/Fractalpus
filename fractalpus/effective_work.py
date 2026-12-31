"""Evidence shared by the activation gate and the shelfware detector.

Rev 62 Pillar 4 Hard Law:
- Zero invocation (``invoked == 0``) provides ZERO evidence of negative utility.
- Unused capabilities are classified as ``UNREALIZED_POTENTIAL`` / ``INTEGRATION_GAP``
  (unresolved integration, discovery, applicability, or measurement questions) and
  must NEVER be recommended for deletion or Borax composting.
- Retirement requires demonstrated redundancy, harmful performance, or insufficient
  marginal utility AFTER fair, functioning integration and comparative evaluation.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Collection, Iterator, Mapping, Sequence

from .smartscripts.recorder import PROVENANCE_LIVE

PROVENANCE_DRY_RUN = "dry_run"
PROVENANCE_SYNTHETIC = "synthetic_test"
VALID_PROVENANCES: frozenset[str] = frozenset(
    {PROVENANCE_LIVE, PROVENANCE_DRY_RUN, PROVENANCE_SYNTHETIC}
)

DECISION_CONTRACT_SCHEMA = "DecisionContractV1"
DECISION_EFFECT_SCHEMA = "DecisionEffectV1"
DECISION_EFFECT_STATES: tuple[str, ...] = (
    "AVAILABLE",
    "ENABLED",
    "INVOKED",
    "CONSUMED",
    "EFFECTIVE",
)
EFFECTIVENESS_STATES: tuple[str, ...] = (
    "attempted",
    "executed",
    "delivered",
    "consumed",
    "outcome_verified",
)
EXECUTION_MODES: tuple[str, ...] = ("live", "dry_run", "mock")
PLUMBING_CS_METHODS: frozenset[str] = frozenset(
    {"GetConversation", "ListConversations", "GetConversationAnnotations", "Ping", "HealthCheck"}
)
_EXECUTION_MODE_SET: frozenset[str] = frozenset(EXECUTION_MODES)
_EFFECTIVENESS_STATE_MAP: dict[str, str] = {
    "attempted": "attempted",
    "available": "attempted",
    "enabled": "attempted",
    "executed": "executed",
    "invoked": "executed",
    "delivered": "delivered",
    "consumed": "consumed",
    "outcome_verified": "outcome_verified",
    "effective": "outcome_verified",
}
_PLUMBING_CS_RECEIPT_IDS: frozenset[str] = frozenset(
    f"cs:{method}" for method in PLUMBING_CS_METHODS
)

INTEGRATION_BACKLOG_FILENAME = "integration_backlog.json"
INTEGRATION_BACKLOG_SCHEMA_VERSION = "1.0"

LEDGER_PREV_FILENAME = "capability_ledger.prev.jsonl"
MAX_LEDGER_BYTES = 5 * 1024 * 1024  # 5 MiB bounded rotation threshold
HIGH_FREQ_PLUMBING_PHASES: frozenset[str] = frozenset(
    {
        "infra:acquire_permit",
        "infra:record_success",
        "bus_cells:call_cs",
    }
)
_SUPPRESSIBLE_PLUMBING_STATES: frozenset[str] = frozenset(
    {
        "invoked",
        "executed",
    }
)
_PLUMBING_DEDUP_LOCK = threading.Lock()
_PLUMBING_SEEN_KEYS: set[tuple[str, str, str]] = set()
_PLUMBING_SEEN_MAX_KEYS = 4096
_FAILURE_AFTER_PREFIXES: tuple[str, ...] = (
    "denied:",
    "error",
    "fail",
    "rpc_err",
    "timeout",
    "breaker_open",
    "circuit_open",
    "open",
)


@lru_cache(maxsize=512)
def _find_git_root_str(start_str: str) -> str | None:
    """Walk parents looking for a `.git` directory or worktree gitfile without spawning git."""
    cur = start_str
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def anchor_ops_dir(candidate: Path | str | None = None) -> Path:
    """Anchor an `.ops` directory to the outermost `.ops` ancestor or git repo root.

    Prevents nested `.ops/shifts/.../.ops/` directories when a child process runs
    with `cwd` or `output_dir` inside `.ops/`.
    """
    raw = candidate if candidate is not None else Path.cwd() / ".ops"
    raw_str = os.fspath(raw)
    if not os.path.isabs(raw_str):
        raw_str = os.path.abspath(raw_str)
    else:
        raw_str = os.path.normpath(raw_str)

    # Preserve caller's Path class (safe when tests monkeypatch os.name="posix" on Windows).
    path_cls = type(raw) if isinstance(raw, Path) else Path
    parts = path_cls(raw_str).parts
    if ".ops" in parts:
        # Walk up to the OUTERMOST `.ops` directory component so nested
        # `<repo>/.ops/shifts/wave10/.../.ops` collapses to `<repo>/.ops`.
        first_idx = parts.index(".ops")
        return path_cls(*parts[: first_idx + 1])

    git_root_str = _find_git_root_str(raw_str)
    if git_root_str is not None:
        return path_cls(git_root_str) / ".ops"
    return path_cls(raw_str)


def should_suppress_plumbing_event(
    phase: str,
    event_type: str,
    *,
    detail: Mapping[str, Any] | None = None,
    decision_effect: Mapping[str, Any] | None = None,
) -> bool:
    """Return True if a high-frequency successful RPC/permit plumbing event should be suppressed.

    Always preserves failures, errors, denied permits, circuit-breaker opens, and state
    transitions so resilience telemetry stays 100% honest.
    """
    norm_phase = str(phase or "").strip()
    if norm_phase not in HIGH_FREQ_PLUMBING_PHASES:
        return False
    norm_event = str(event_type or "").strip().lower()
    if norm_event not in _SUPPRESSIBLE_PLUMBING_STATES:
        return False

    det = detail if isinstance(detail, Mapping) else {}
    de = decision_effect if isinstance(decision_effect, Mapping) else {}
    containers = (det, de)

    if _has_crash_evidence(list(containers)):
        return False
    if any(src.get("permanently_failed") is True for src in containers):
        return False
    if any(src.get("error") or src.get("reason") for src in containers):
        # Allow benign plumbing detail without error/reason; preserve denied/error reasons.
        return False
    if any(src.get("transitioned") is True or src.get("changed") is True for src in containers):
        # State transitions (e.g. CLOSED -> HALF_OPEN -> CLOSED) are meaningful telemetry.
        return False

    state_val = str(det.get("state") or "").strip().lower()
    if state_val in {"open", "half_open", "permanently_failed"}:
        return False

    bd = de.get("behavioral_delta")
    if isinstance(bd, Mapping):
        if bd.get("changed") is True:
            return False
        after_val = str(bd.get("after") or "").strip().lower()
        if any(after_val.startswith(prefix) for prefix in _FAILURE_AFTER_PREFIXES):
            return False

    after_det = str(det.get("after") or "").strip().lower()
    if any(after_det.startswith(prefix) for prefix in _FAILURE_AFTER_PREFIXES):
        return False

    return True


def should_coalesce_plumbing_row(
    ledger_path: Path | str,
    organ_id: str,
    phase: str,
) -> bool:
    """Return True if a steady-state plumbing row was already emitted once for this key.

    Emits the 1st row per ``(ledger_path, organ_id, phase)`` so wiring/activation
    audits observe live proof, and suppresses all subsequent identical steady-state
    repeats to prevent multi-megabyte RPC plumbing bloat.
    """
    key = (os.fspath(ledger_path), str(organ_id or ""), str(phase or ""))
    with _PLUMBING_DEDUP_LOCK:
        if key in _PLUMBING_SEEN_KEYS:
            return True
        if len(_PLUMBING_SEEN_KEYS) >= _PLUMBING_SEEN_MAX_KEYS:
            _PLUMBING_SEEN_KEYS.clear()
        _PLUMBING_SEEN_KEYS.add(key)
        return False


def reset_plumbing_dedup_cache() -> None:
    """Clear the in-process steady-state plumbing coalescing cache (for tests)."""
    with _PLUMBING_DEDUP_LOCK:
        _PLUMBING_SEEN_KEYS.clear()


def rotate_ledger_if_needed(
    path: Path | str,
    *,
    max_bytes: int = MAX_LEDGER_BYTES,
    prev_name: str = LEDGER_PREV_FILENAME,
) -> bool:
    """Rotate `path` to `path.parent / prev_name` when size reaches or exceeds `max_bytes`."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError(f"max_bytes must be a positive non-bool integer, got {max_bytes!r}")
    ledger_path = Path(path)
    try:
        st = os.stat(ledger_path)
        if st.st_size < max_bytes:
            return False
        prev_path = ledger_path.parent / prev_name
        os.replace(ledger_path, prev_path)
        return True
    except OSError:
        return False

STATUS_UNREALIZED_POTENTIAL = "UNREALIZED_POTENTIAL"
STATUS_INTEGRATION_GAP = "INTEGRATION_GAP"
STATUS_STAGED_DEPENDENCY = "STAGED_DEPENDENCY"
STATUS_ACTIVE_LOW_EFFECT = "ACTIVE_LOW_EFFECT"
STATUS_ACTIVE_EFFECTIVE = "ACTIVE_EFFECTIVE"

DEFAULT_MIN_FAIR_EVAL_INVOCATIONS = 3
DEFAULT_MIN_FAIR_EVAL_WAVES = 2

_COMPARATIVE_RETIRE_VERDICTS: frozenset[str] = frozenset(
    {
        "retire",
        "negative",
        "negative_marginal_utility",
        "insufficient_marginal_utility",
        "redundant",
        "superseded",
        "harmful",
        "regression",
    }
)


def _require_non_negative_int(value: Any, name: str) -> int:
    """Validate a non-bool, finite, non-negative integer count."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a non-bool integer, got {value!r}")
    if value < 0:
        raise ValueError(f"{name} must be non-negative, got {value!r}")
    return value


def classify_organ_utilization(
    *,
    invoked: int,
    effective: int,
) -> dict[str, Any]:
    """Classify an organ into UNREALIZED_POTENTIAL, ACTIVE_LOW_EFFECT, or ACTIVE_EFFECTIVE.

    Zero invocation (``invoked <= 0`` with ``effective <= 0``) is ALWAYS
    ``UNREALIZED_POTENTIAL`` (never evidence of negative utility, never compostable).
    """
    inv = _require_non_negative_int(invoked, "invoked")
    eff = _require_non_negative_int(effective, "effective")
    if inv <= 0:
        return {
            "status": STATUS_UNREALIZED_POTENTIAL,
            "gap_type": STATUS_INTEGRATION_GAP,
            "recommended_action": "diagnose_and_integrate",
            "compost_eligible": False,
            "diagnostic_checks": [
                "check_trigger",
                "check_discovery",
                "check_consumer",
            ],
            "reason": (
                "Zero invocations (invoked=0) provide zero evidence of negative utility; "
                "unresolved integration, discovery, applicability, or measurement gap."
            ),
        }
    if eff > 0:
        return {
            "status": STATUS_ACTIVE_EFFECTIVE,
            "recommended_action": "keep_compounding",
            "compost_eligible": False,
            "diagnostic_checks": [],
            "reason": (
                "Organ is actively invoked and producing verified effective outcomes."
            ),
        }
    return {
        "status": STATUS_ACTIVE_LOW_EFFECT,
        "recommended_action": "investigate_and_comparatively_evaluate",
        "compost_eligible": False,
        "diagnostic_checks": [
            "check_applicability",
            "check_measurement",
            "run_comparative_eval",
        ],
        "reason": (
            "Organ was invoked but produced zero verified effective outcomes; "
            "investigate, tune, and run comparative evaluation before considering retirement."
        ),
    }


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def has_positive_operational_credit(value: Any) -> bool:
    """Return True iff value is a finite, non-bool number strictly greater than 0.0."""
    num = _finite_number(value)
    return num is not None and num > 0.0


def normalize_effectiveness_state(state: Any, *, default: str = "attempted") -> str:
    """Normalize legacy or 5-state lifecycle names into EFFECTIVENESS_STATES."""
    if isinstance(state, str):
        mapped = _EFFECTIVENESS_STATE_MAP.get(state.strip().lower())
        if mapped is not None:
            return mapped
    return default


def normalize_execution_mode(
    value: Any = None,
    *,
    provenance: Any = None,
    detail: Mapping[str, Any] | None = None,
    default: str = "mock",
) -> str:
    """Resolve canonical execution_mode ('live' | 'dry_run' | 'mock'), fail-closed."""
    observed: list[str] = []

    if value is not None:
        if isinstance(value, str):
            cand = value.strip().lower()
            observed.append(cand if cand in _EXECUTION_MODE_SET else "mock")
        else:
            observed.append("mock")

    for src in (detail, provenance):
        if not isinstance(src, Mapping):
            continue
        if "execution_mode" in src and src["execution_mode"] is not None:
            raw_nested = src["execution_mode"]
            if isinstance(raw_nested, str):
                nested_cand = raw_nested.strip().lower()
                observed.append(nested_cand if nested_cand in _EXECUTION_MODE_SET else "mock")
            else:
                observed.append("mock")
        if src.get("synthetic_test") or src.get("fixture"):
            observed.append("mock")
        if src.get("dry_run"):
            observed.append("dry_run")

    if provenance is not None:
        prov_str: str | None = None
        if isinstance(provenance, str):
            prov_str = provenance.strip()
        elif isinstance(provenance, Mapping):
            raw_src = provenance.get("source")
            if isinstance(raw_src, str):
                prov_str = raw_src.strip()
        if prov_str == PROVENANCE_DRY_RUN:
            observed.append("dry_run")
        elif prov_str == PROVENANCE_SYNTHETIC:
            observed.append("mock")
        elif prov_str == PROVENANCE_LIVE:
            observed.append("live")
        elif isinstance(provenance, str) or (
            isinstance(provenance, Mapping) and provenance.get("source") is not None
        ):
            observed.append("mock")

    if not observed:
        return default
    if len(set(observed)) == 1:
        return observed[0]
    if "dry_run" in observed:
        return "dry_run"
    return "mock"


def _is_plumbing_receipt_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    rid = value.strip()
    if rid.startswith("permit:"):
        return True
    if rid in _PLUMBING_CS_RECEIPT_IDS:
        return True
    return any(rid.startswith(f"{prefix}:") for prefix in _PLUMBING_CS_RECEIPT_IDS)


def is_plumbing_receipt(event: Mapping[str, Any] | None) -> bool:
    """Return True if an event is transport/permit plumbing rather than an operational outcome."""
    if not isinstance(event, Mapping):
        return False
    detail = event.get("detail") if isinstance(event.get("detail"), Mapping) else {}
    if event.get("plumbing") is True or detail.get("plumbing") is True:
        return True

    receipt_candidates: list[Any] = [event.get("receipt_id"), detail.get("receipt_id")]
    after_candidates: list[Any] = [event.get("after"), detail.get("after")]

    for container in (event, detail):
        ev_map = container.get("evidence")
        if isinstance(ev_map, Mapping):
            receipt_candidates.append(ev_map.get("receipt_id"))
        de_map = container.get("decision_effect")
        if isinstance(de_map, Mapping):
            receipt_candidates.append(de_map.get("receipt_id"))
            bd_map = de_map.get("behavioral_delta")
            if isinstance(bd_map, Mapping):
                receipt_candidates.append(bd_map.get("receipt_id"))
                after_candidates.append(bd_map.get("after"))

    if any(_is_plumbing_receipt_id(rid) for rid in receipt_candidates):
        return True

    if detail.get("action") == "acquire_permit" and any(
        isinstance(val, str) and val.strip().startswith("permit:")
        for val in after_candidates
    ):
        return True

    method = detail.get("method")
    if isinstance(method, str) and method in PLUMBING_CS_METHODS:
        organ = str(event.get("organ_id") or event.get("capability_id") or "")
        if organ.endswith("cs_transport_cell"):
            return True

    return False


def extract_comparative_evaluation_evidence(
    record: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Extract comparative evaluation evidence (redundancy, harm, negative marginal utility).

    Never treats missing fields or zero invocations as evidence of negative utility.
    """
    result: dict[str, Any] = {
        "evaluated": False,
        "redundant": False,
        "harmful": False,
        "negative_marginal_utility": False,
        "retirement_justified": False,
        "reasons": [],
    }
    if not isinstance(record, Mapping):
        return result

    containers: list[Mapping[str, Any]] = []
    comp_blocks: list[Mapping[str, Any]] = []
    enclosing_estimated = False
    for base in (record, record.get("detail"), record.get("provenance")):
        if not isinstance(base, Mapping):
            continue
        if is_estimated_benefit(base):
            enclosing_estimated = True
        if base.get("comparative_evaluated") is False:
            continue
        containers.append(base)
        for comp_key in ("comparative_evaluation", "comparative_eval"):
            nested = base.get(comp_key)
            if isinstance(nested, Mapping):
                # Rev 62 Pillar 4: explicitly unevaluated comparative blocks MUST NOT
                # authorize retirement even if they carry verdict/harmful/redundant fields.
                if nested.get("evaluated") is False:
                    continue
                comp_blocks.append(nested)
                containers.append(nested)

    reasons: list[str] = []

    def _add_reason(tag: str) -> None:
        if tag not in reasons:
            reasons.append(tag)

    for _block in comp_blocks:
        result["evaluated"] = True

    for src in containers:
        if src.get("comparative_evaluated") is True:
            result["evaluated"] = True
        if src.get("redundant") is True or src.get("demonstrated_redundancy") is True:
            result["evaluated"] = True
            result["redundant"] = True
            _add_reason("demonstrated_redundancy")
        if src.get("harmful") is True or src.get("harmful_performance") is True:
            result["evaluated"] = True
            result["harmful"] = True
            _add_reason("harmful_performance")
        if (
            src.get("negative_marginal_utility") is True
            or src.get("insufficient_marginal_utility") is True
        ):
            result["evaluated"] = True
            result["negative_marginal_utility"] = True
            _add_reason("insufficient_marginal_utility")
        if src.get("comparative_eval_passed") is False:
            result["evaluated"] = True
            result["negative_marginal_utility"] = True
            _add_reason("comparative_eval_failed")

        verdict_raw = src.get("comparative_verdict")
        if verdict_raw is None and src in comp_blocks:
            verdict_raw = src.get("verdict")
        if isinstance(verdict_raw, str):
            norm_v = verdict_raw.strip().lower()
            if norm_v in _COMPARATIVE_RETIRE_VERDICTS:
                result["evaluated"] = True
                if norm_v in {"redundant", "superseded"}:
                    result["redundant"] = True
                    _add_reason("demonstrated_redundancy")
                elif norm_v in {"harmful", "regression"}:
                    result["harmful"] = True
                    _add_reason("harmful_performance")
                else:
                    result["negative_marginal_utility"] = True
                    _add_reason("insufficient_marginal_utility")

        for util_key in ("marginal_utility", "comparative_utility", "utility_delta"):
            num = _finite_number(src.get(util_key))
            if num is not None:
                result["evaluated"] = True
                if num <= 0.0:
                    result["negative_marginal_utility"] = True
                    _add_reason("insufficient_marginal_utility")

        mdl_val = _finite_number(src.get("mdl_delta"))
        if mdl_val is not None:
            result["evaluated"] = True
            if mdl_val < 0.0:
                result["negative_marginal_utility"] = True
                _add_reason("negative_mdl_delta")

        if not enclosing_estimated and not is_estimated_benefit(src):
            mb = src.get("measured_benefit")
            savings_srcs = [mb] if isinstance(mb, Mapping) else [src]
            for ssrc in savings_srcs:
                if is_estimated_benefit(ssrc):
                    continue
                for neg_key in (
                    "saved_ms",
                    "tokens_saved",
                    "saved_tokens",
                    "usd_saved",
                    "cost_saved_usd",
                    "saved_usd",
                ):
                    val = _finite_number(ssrc.get(neg_key))
                    if val is not None and val < 0.0:
                        result["evaluated"] = True
                        result["negative_marginal_utility"] = True
                        _add_reason(f"negative_{neg_key}")

    result["retirement_justified"] = bool(
        result["redundant"]
        or result["harmful"]
        or result["negative_marginal_utility"]
    )
    result["reasons"] = reasons
    return result


def merge_comparative_evaluation_evidence(
    existing: Mapping[str, Any] | None,
    incoming: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Combine two comparative evaluation evidence dicts conservatively."""
    base = dict(existing) if isinstance(existing, Mapping) else {
        "evaluated": False,
        "redundant": False,
        "harmful": False,
        "negative_marginal_utility": False,
        "retirement_justified": False,
        "reasons": [],
    }
    inc = dict(incoming) if isinstance(incoming, Mapping) else {}
    reasons = list(base.get("reasons") or [])
    for r in inc.get("reasons") or []:
        if r not in reasons:
            reasons.append(r)
    merged = {
        "evaluated": bool(base.get("evaluated")) or bool(inc.get("evaluated")),
        "redundant": bool(base.get("redundant")) or bool(inc.get("redundant")),
        "harmful": bool(base.get("harmful")) or bool(inc.get("harmful")),
        "negative_marginal_utility": (
            bool(base.get("negative_marginal_utility"))
            or bool(inc.get("negative_marginal_utility"))
        ),
        "reasons": reasons,
    }
    merged["retirement_justified"] = bool(
        merged["redundant"]
        or merged["harmful"]
        or merged["negative_marginal_utility"]
    )
    return merged


def is_eligible_for_comparative_retirement(
    *,
    invoked: int,
    effective: int,
    observation_waves: int,
    min_fair_eval_invocations: int = DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    min_waves: int = DEFAULT_MIN_FAIR_EVAL_WAVES,
    comparative_evidence: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return ``(eligible, reason)`` for comparative retirement review under Rev 62 Pillar 4.

    Enforces ALL three gates:
    1. ``invoked > 0`` (zero invocation NEVER justifies retirement — it is UNREALIZED_POTENTIAL).
    2. Fair-integration floor: ``invoked >= min_fair_eval_invocations`` across ``>= min_waves``.
    3. Meaningful comparative evaluation demonstrating redundancy, harmful performance,
       or empirically measured negative/insufficient marginal utility.
    """
    inv = _require_non_negative_int(invoked, "invoked")
    eff = _require_non_negative_int(effective, "effective")
    waves = _require_non_negative_int(observation_waves, "observation_waves")
    inv_floor = max(1, _require_non_negative_int(min_fair_eval_invocations, "min_fair_eval_invocations"))
    wave_floor = max(1, _require_non_negative_int(min_waves, "min_waves"))

    if inv <= 0:
        return (False, "zero_invocations_unrealized_potential")
    if waves < wave_floor:
        return (False, f"insufficient_observation_waves_{waves}_of_{wave_floor}")
    if inv < inv_floor:
        return (False, f"below_fair_integration_invocation_floor_{inv}_of_{inv_floor}")

    ev = comparative_evidence if isinstance(comparative_evidence, Mapping) else {}
    if not ev.get("retirement_justified"):
        return (False, "requires_comparative_evaluation_evidence")

    reasons = list(ev.get("reasons") or [])
    if eff > 0 and not (ev.get("harmful") or ev.get("redundant") or ev.get("negative_marginal_utility")):
        return (False, "active_effective_organ_retained")

    tag = "+".join(reasons) if reasons else "comparative_negative_utility"
    return (True, f"fair_eval_comparative_retirement:{tag}")


def is_live_event(event: Mapping[str, Any]) -> bool:
    """Both ledger writers must explicitly identify live execution."""
    provenance = event.get("provenance")
    source = provenance.get("source") if isinstance(provenance, Mapping) else provenance
    if source != PROVENANCE_LIVE:
        return False
    return not any(
        data.get(flag)
        for data in (event, provenance, event.get("detail"))
        if isinstance(data, Mapping)
        for flag in ("dry_run", "fixture", "synthetic_test")
    )


_SAVINGS = {
    "saved_ms": ("saved_ms",),
    "tokens_saved": ("tokens_saved", "saved_tokens"),
    "usd_saved": ("usd_saved", "cost_saved_usd", "saved_usd"),
}


def is_estimated_benefit(data: Mapping[str, Any]) -> bool:
    """An estimate or projection cannot serve as a measurement."""
    return any(
        data.get(flag)
        for flag in ("estimated", "is_estimate", "is_estimated", "projected", "is_projected", "is_projection")
    )


def observed_savings(event: Mapping[str, Any]) -> dict[str, float]:
    """Read measured savings, excluding execution costs and estimated benefits.

    Older live ledger writers put measurements directly on detail or provenance.
    Old dogfood rows used those fields for static estimates, so they require
    explicit measurements even when the enclosing event says live_execution.
    """
    sources = [
        data for data in (event.get("detail"), event.get("provenance"), event)
        if isinstance(data, Mapping)
    ]
    if any(
        is_estimated_benefit(data)
        or data.get("effective") == 0 or data.get("effective_count") == 0
        for data in sources
    ):
        return {}
    measured = [data["measured_benefit"] for data in sources if "measured_benefit" in data]
    if measured:
        sources = [data for data in measured if isinstance(data, Mapping)]
    elif any(data.get("dogfood") for data in sources):
        return {}

    savings: dict[str, float] = {}
    for data in sources:
        if is_estimated_benefit(data):
            continue
        for key, aliases in _SAVINGS.items():
            value = next((data[name] for name in aliases if name in data), None)
            if key == "saved_ms":
                # Legacy brain writers copied ms_saved into saved_ms even for
                # candidate projections and profiler formulas. The duplicate
                # is not independent evidence of elapsed time saved.
                if not measured and value == data.get("ms_saved"):
                    continue
                if measured and "saved_ms" not in data:
                    value = data.get("ms_saved")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            try:
                number = float(value)
            except OverflowError:
                continue
            if key == "tokens_saved" and not number.is_integer():
                continue
            if number > 0 and math.isfinite(number):
                savings.setdefault(key, number)
    return savings


_PLACEHOLDER_ACTORS = frozenset({"", "none", "n/a", "na", "null", "unknown", "self", "producer", "tbd"})
_DEFAULT_ON_MODES = frozenset({"default_on", "default-on", "always_on", "automatic"})
_NON_DEFAULT_ON_MODES = frozenset({"shadow", "shadow_only", "flag_gated", "manual", "disabled", "off", "opt_in"})
_EMPTY_DELTA_STRINGS = frozenset({"", "none", "n/a", "na", "null", "no_change", "unchanged", "false", "0"})


def normalize_provenance(value: Any, *, default: str = PROVENANCE_SYNTHETIC) -> str:
    """Normalize provenance into canonical string: live_execution | dry_run | synthetic_test."""
    if isinstance(value, str):
        cand = value.strip()
        return cand if cand in VALID_PROVENANCES else default
    if isinstance(value, Mapping):
        if value.get("synthetic_test") or value.get("fixture"):
            return PROVENANCE_SYNTHETIC
        if value.get("dry_run"):
            return PROVENANCE_DRY_RUN
        src = value.get("source")
        if isinstance(src, str) and src.strip() in VALID_PROVENANCES:
            return src.strip()
    return default


def _first_str(containers: list[Mapping[str, Any]], keys: tuple[str, ...]) -> str:
    for src in containers:
        for k in keys:
            v = src.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


_CLAIM_KEYS = ("claimed_state", "decision_state", "operational_state", "decision_effect_state")
_STATE_RANK = {name: idx for idx, name in enumerate(DECISION_EFFECT_STATES)}
_SELF_CERT_KEYS = ("self_certified", "certified_by_producer", "producer_self_certified", "producer_only")
_DELTA_KEYS = ("behavioral_delta", "behavioral_delta_receipt", "downstream_receipt")
_LIFECYCLE_STATUSES = frozenset({"open", "resolved"})


def _is_self_cert_mapping(src: Mapping[str, Any], producer_ids: set[str]) -> bool:
    if any(src.get(k) is True for k in _SELF_CERT_KEYS):
        return True
    cb = src.get("certified_by")
    return isinstance(cb, str) and cb.strip() != "" and cb.strip() in producer_ids


def _has_valid_behavioral_delta(containers: list[Mapping[str, Any]], producer_ids: set[str]) -> tuple[bool, bool]:
    """Return (valid_delta, receipt_self_certified)."""
    saw_self_cert = False
    for src in containers:
        for key in _DELTA_KEYS:
            val = src.get(key)
            if isinstance(val, Mapping):
                if _is_self_cert_mapping(val, producer_ids):
                    saw_self_cert = True
                    continue
                if is_estimated_benefit(val) or val.get("synthetic_test") or val.get("dry_run") or val.get("fixture"):
                    continue
                if val.get("changed") is False or val.get("decision_changed") is False:
                    continue
                if val.get("changed") is True or val.get("decision_changed") is True:
                    return True, saw_self_cert
                if "before" in val and "after" in val and val["before"] != val["after"]:
                    return True, saw_self_cert
                if any(isinstance(val.get(rk), str) and val[rk].strip() for rk in ("receipt_id", "receipt", "evidence_ref", "evidence_path")):
                    return True, saw_self_cert
            elif isinstance(val, str) and val.strip().lower() not in _EMPTY_DELTA_STRINGS:
                return True, saw_self_cert
    return False, saw_self_cert


def _has_crash_evidence(containers: list[Mapping[str, Any]]) -> bool:
    for src in containers:
        if src.get("crashed") is True:
            return True
        if any(isinstance(src.get(k), str) and src[k].strip() for k in ("error_type", "crash_reason")):
            return True
        for k in ("crash_count", "crashes"):
            val = src.get(k)
            if (
                not isinstance(val, bool)
                and isinstance(val, (int, float))
                and (not math.isfinite(val) or val > 0)
            ):
                return True
        ec = src.get("exit_code")
        if (
            ec is not None
            and not isinstance(ec, bool)
            and isinstance(ec, (int, float))
            and (not math.isfinite(ec) or ec != 0)
        ):
            return True
    return False


def evaluate_decision_effect_gates(
    record: Mapping[str, Any] | None,
    *,
    contract: Mapping[str, Any] | None = None,
    effect: Mapping[str, Any] | None = None,
    allow_legacy_dict_provenance: bool = False,
) -> dict[str, Any]:
    """Enforce 4-Gate DecisionContractV1/DecisionEffectV1 operational credit rules."""
    rec = record if isinstance(record, Mapping) else {}
    detail = rec.get("detail") if isinstance(rec.get("detail"), Mapping) else {}
    c_map = contract if isinstance(contract, Mapping) else (rec.get("decision_contract") if isinstance(rec.get("decision_contract"), Mapping) else detail.get("decision_contract") if isinstance(detail.get("decision_contract"), Mapping) else {})
    e_map = effect if isinstance(effect, Mapping) else (rec.get("decision_effect") if isinstance(rec.get("decision_effect"), Mapping) else detail.get("decision_effect") if isinstance(detail.get("decision_effect"), Mapping) else {})
    containers = [m for m in (rec, c_map, e_map, detail) if isinstance(m, Mapping)]
    failures: list[str] = []

    # Collect all claims conservatively: highest state wins, conflicting claims fail closed.
    claims: set[str] = set()
    for m in containers:
        for k in _CLAIM_KEYS:
            v = m.get(k)
            if isinstance(v, str) and v.strip():
                claims.add(v.strip().upper())
    ev_state = _first_str([rec], ("event_type", "state")).upper()
    if not claims and ev_state in DECISION_EFFECT_STATES:
        claims.add(ev_state)
    claimed_state = max(claims, key=lambda s: _STATE_RANK.get(s, -1)) if claims else None
    conflicting_claims = len(claims) > 1
    if conflicting_claims:
        failures.append("conflicting_claimed_states")

    # Bind producer identity strictly; reject conflicting producer declarations.
    rec_producer = _first_str([rec, detail], ("organ_id", "capability_id", "producer_id", "producer"))
    all_producers = {
        v.strip()
        for m in containers
        for k in ("producer_id", "producer", "organ_id", "capability_id")
        for v in (m.get(k),)
        if isinstance(v, str) and v.strip()
    }
    producer_id = rec_producer or _first_str([c_map, e_map], ("producer_id", "producer", "organ_id", "capability_id"))
    if len(all_producers) > 1:
        failures.append("conflicting_producer_id")

    consumer_ids = [
        v.strip()
        for m in containers
        for k in ("identified_consumer", "consumer_id", "consumer", "consumed_by")
        for v in (m.get(k),)
        if isinstance(v, str) and v.strip()
    ]
    consumer_id = consumer_ids[0] if consumer_ids else ""
    self_cert_rejected = any(_is_self_cert_mapping(m, all_producers) for m in containers) or len(all_producers) > 1

    # Gate 1: identified distinct consumer
    g1_ok = bool(consumer_id) and all(c.lower() not in _PLACEHOLDER_ACTORS for c in consumer_ids)
    if g1_ok and any(c in all_producers for c in consumer_ids):
        g1_ok, self_cert_rejected = False, True
        failures.append("consumer_matches_producer")
    elif not g1_ok:
        failures.append("missing_identified_consumer")

    # Gate 2: default-ON activation mechanism (any container veto wins)
    activation_mechanism = _first_str(containers, ("activation_mechanism", "activation_path", "trigger", "lifecycle_hook"))
    modes = {m["activation_mode"].strip().lower() for m in containers if isinstance(m.get("activation_mode"), str) and m["activation_mode"].strip()}
    has_false_default = any(m.get("default_on") is False for m in containers)
    has_true_default = any(m.get("default_on") is True for m in containers)
    flag_gated = any(m.get("flag_gated") is True for m in containers)
    if not activation_mechanism or has_false_default or flag_gated or (modes & _NON_DEFAULT_ON_MODES):
        g2_ok = False
        failures.append("missing_default_on_activation")
    elif has_true_default or (modes & _DEFAULT_ON_MODES):
        g2_ok = True
    else:
        g2_ok = False
        failures.append("activation_not_declared_default_on")

    # Gate 3: canonical live_execution provenance across ALL containers + 0 crashes
    raw_provs = [m["provenance"] for m in containers if m.get("provenance") is not None]
    for m in containers:
        for dk in _DELTA_KEYS:
            dv = m.get(dk)
            if isinstance(dv, Mapping) and dv.get("provenance") is not None:
                raw_provs.append(dv["provenance"])
    noncanonical_prov = any(not isinstance(p, str) or p.strip() not in VALID_PROVENANCES for p in raw_provs)
    norm_provs = [normalize_provenance(p, default=PROVENANCE_SYNTHETIC) for p in raw_provs]
    canonical_prov = norm_provs[0] if norm_provs else PROVENANCE_SYNTHETIC
    if len(set(norm_provs)) > 1:
        canonical_prov = next((p for p in norm_provs if p != PROVENANCE_LIVE), canonical_prov)
        failures.append("conflicting_provenance")
    if noncanonical_prov and not allow_legacy_dict_provenance:
        failures.append("noncanonical_provenance")
    non_live_flag = any(m.get(f) for m in containers for f in ("dry_run", "fixture", "synthetic_test")) or any(
        isinstance(p, Mapping) and any(p.get(f) for f in ("dry_run", "fixture", "synthetic_test")) for p in raw_provs
    )
    has_crash = _has_crash_evidence(containers)
    g3_ok = (
        bool(norm_provs)
        and all(p == PROVENANCE_LIVE for p in norm_provs)
        and not (noncanonical_prov and not allow_legacy_dict_provenance)
        and not non_live_flag
        and not has_crash
    )
    if canonical_prov != PROVENANCE_LIVE or non_live_flag or not norm_provs:
        failures.append(f"non_live_provenance:{canonical_prov}")
    if has_crash:
        failures.append("execution_crash_detected")

    # Enforce execution_mode fail-closed across all containers
    has_dry_run_flag = any(m.get("dry_run") for m in containers) or any(
        isinstance(p, Mapping) and p.get("dry_run") for p in raw_provs
    )
    derived_flag_detail: dict[str, Any] | None = (
        {"dry_run": True}
        if has_dry_run_flag
        else ({"fixture": True} if non_live_flag else None)
    )
    raw_modes = [m["execution_mode"] for m in containers if m.get("execution_mode") is not None]
    invalid_mode = any(
        not isinstance(mode, str) or mode.strip().lower() not in _EXECUTION_MODE_SET
        for mode in raw_modes
    )
    norm_modes = [
        mode.strip().lower()
        if isinstance(mode, str) and mode.strip().lower() in _EXECUTION_MODE_SET
        else "mock"
        for mode in raw_modes
    ]
    if norm_modes:
        mode_hint = (
            ("dry_run" if "dry_run" in norm_modes else "mock")
            if len(set(norm_modes)) > 1
            else norm_modes[0]
        )
        resolved_mode = normalize_execution_mode(
            mode_hint,
            provenance=canonical_prov if norm_provs else None,
            detail=derived_flag_detail,
            default="mock",
        )
        if invalid_mode or resolved_mode != "live":
            g3_ok = False
            mode_failure = f"non_live_execution_mode:{resolved_mode}"
            if mode_failure not in failures:
                failures.append(mode_failure)
    else:
        resolved_mode = normalize_execution_mode(
            None,
            provenance=canonical_prov if norm_provs else None,
            detail=derived_flag_detail,
            default="mock",
        )

    plumbing_probe = rec
    if e_map and e_map is not rec.get("decision_effect"):
        plumbing_probe = {**rec, "decision_effect": e_map}
    plumbing = is_plumbing_receipt(plumbing_probe)
    if plumbing:
        failures.append("plumbing_receipt_cannot_earn_credit")

    # Gate 4: attributable downstream behavioral delta receipt (reject self-certified receipts)
    g4_ok, receipt_self_cert = _has_valid_behavioral_delta(containers, all_producers)
    if receipt_self_cert:
        self_cert_rejected = True
    if self_cert_rejected and "producer_self_certification_forbidden" not in failures:
        failures.append("producer_self_certification_forbidden")
    if not g4_ok:
        failures.append("missing_behavioral_delta_receipt")

    # Explicit zero invocation or available/enabled lifecycle veto credit & promotion.
    explicit_zero_invoked = any(
        m.get("invoked") is False
        or (isinstance(m.get("invoked"), int) and not isinstance(m.get("invoked"), bool) and m["invoked"] == 0)
        for m in containers
    ) or ev_state in {"AVAILABLE", "ENABLED"}
    if explicit_zero_invoked:
        failures.append("zero_invocations_cannot_earn_credit")

    all_four = (
        g1_ok
        and g2_ok
        and g3_ok
        and g4_ok
        and not self_cert_rejected
        and not conflicting_claims
        and not explicit_zero_invoked
        and not plumbing
    )
    has_invoked = not explicit_zero_invoked and any(
        m.get("invoked") is True
        or (isinstance(m.get("invoked"), int) and not isinstance(m.get("invoked"), bool) and m["invoked"] > 0)
        or str(m.get("event_type") or m.get("state") or "").lower()
        in {"invoked", "executed", "delivered", "consumed", "effective", "outcome_verified"}
        for m in containers
    )
    has_enabled = any(m.get("enabled") is True or str(m.get("event_type") or m.get("state") or "").lower() == "enabled" for m in containers)
    if all_four:
        earned_state = "CONSUMED" if claimed_state == "CONSUMED" else "EFFECTIVE"
    elif has_invoked or (not explicit_zero_invoked and claimed_state in {"INVOKED", "CONSUMED", "EFFECTIVE"}):
        earned_state = "INVOKED"
    elif has_enabled or ev_state == "ENABLED" or claimed_state == "ENABLED":
        earned_state = "ENABLED"
    else:
        earned_state = "AVAILABLE"

    downgraded = claimed_state in {"CONSUMED", "EFFECTIVE"} and not all_four
    return {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "claimed_state": claimed_state,
        "effective_state": earned_state,
        "effectiveness_state": normalize_effectiveness_state(earned_state),
        "downgraded": downgraded,
        "self_certified_rejected": self_cert_rejected and claimed_state in {"CONSUMED", "EFFECTIVE"},
        "operational_credit": 1.0 if earned_state == "EFFECTIVE" else 0.0,
        "gates": {
            "identified_consumer": g1_ok,
            "default_on_activation": g2_ok,
            "live_execution_zero_crashes": g3_ok,
            "behavioral_delta_receipt": g4_ok,
        },
        "gate_failures": failures,
        "producer_id": producer_id or None,
        "consumer_id": consumer_id or None,
        "activation_mechanism": activation_mechanism or None,
        "provenance": canonical_prov,
        "execution_mode": resolved_mode,
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@contextmanager
def _backlog_lock(backlog_path: Path, timeout: float = 10.0) -> Iterator[None]:
    """Cross-process sidecar lock guarding the read-merge-replace backlog transaction."""
    lock_path = backlog_path.parent / f".{backlog_path.name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    fh = open(lock_path, "a+b")
    locked = False
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()
        while True:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out locking {backlog_path}")
                time.sleep(0.01)
        yield
    finally:
        if locked:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def _read_backlog_strict(path: Path) -> dict[str, Any]:
    """Initialize empty only on FileNotFoundError; raise on corrupt/transient read errors."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"schema_version": INTEGRATION_BACKLOG_SCHEMA_VERSION, "owner_scope": "org", "updated_at_utc": _utc_now_iso(), "entries": {}}
    data = json.loads(raw_text)
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise ValueError(f"Invalid integration backlog schema at {path}")
    return data


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_integration_backlog(ops_dir: Path | str) -> dict[str, Any]:
    """Load org-owned .ops/integration_backlog.json (fail-open empty envelope for readers)."""
    path = Path(ops_dir) / INTEGRATION_BACKLOG_FILENAME
    try:
        data = _read_backlog_strict(path)
    except (OSError, ValueError, json.JSONDecodeError):
        return {"schema_version": INTEGRATION_BACKLOG_SCHEMA_VERSION, "owner_scope": "org", "updated_at_utc": _utc_now_iso(), "entries": {}}
    data.setdefault("schema_version", INTEGRATION_BACKLOG_SCHEMA_VERSION)
    data.setdefault("owner_scope", "org")
    return data


def upsert_integration_backlog(
    ops_dir: Path | str,
    entries: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
    *,
    source: str,
    owner_scope: str = "org",
    owner: str = "org",
    resolve_active_ids: list[str] | tuple[str, ...] | set[str] = (),
    drop_item_ids: list[str] | tuple[str, ...] | set[str] = (),
) -> dict[str, Any]:
    """Durably upsert UNREALIZED_POTENTIAL / INTEGRATION_GAP / STAGED_DEPENDENCY entries under lock."""
    ops_path = Path(ops_dir)
    ops_path.mkdir(parents=True, exist_ok=True)
    backlog_path = ops_path / INTEGRATION_BACKLOG_FILENAME
    now = _utc_now_iso()
    with _backlog_lock(backlog_path):
        data = _read_backlog_strict(backlog_path)
        store: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (data.get("entries") or {}).items() if isinstance(k, str) and isinstance(v, dict)
        }
        for raw in entries:
            if not isinstance(raw, Mapping):
                continue
            item_id = str(raw.get("item_id") or raw.get("organ_id") or raw.get("id") or "").strip()
            if not item_id:
                continue
            prev = store.get(item_id, {})
            prev_owner = str(prev.get("owner") or "").strip()
            prev_owners = [str(x) for x in (prev.get("previous_owners") or []) if isinstance(x, str) and x.strip()]
            incoming_owner = str(raw.get("owner") or owner).strip() or "org"
            if prev_owner and prev_owner != incoming_owner and prev_owner not in prev_owners:
                prev_owners.append(prev_owner)
            sources = [str(x) for x in (prev.get("sources") or []) if isinstance(x, str) and x.strip()]
            if source and source not in sources:
                sources.append(source)
            raw_status = str(raw.get("status") or "").strip()
            lifecycle_status = raw_status if raw_status in _LIFECYCLE_STATUSES else "open"
            discovery_status = str(
                raw.get("discovery_status")
                or (raw_status if raw_status and raw_status not in _LIFECYCLE_STATUSES else "")
                or prev.get("discovery_status")
                or ""
            ).strip()
            # Pillar 4 Hard Law: invoked==0 / backlog items ALWAYS have operational_credit=0.0, compost_eligible=False.
            store[item_id] = {
                "item_id": item_id,
                "organ_id": str(raw.get("organ_id") or prev.get("organ_id") or item_id),
                "kind": str(raw.get("kind") or prev.get("kind") or "organ"),
                "rel_path": str(raw.get("rel_path") or prev.get("rel_path") or ""),
                "classification": str(raw.get("classification") or prev.get("classification") or STATUS_UNREALIZED_POTENTIAL).strip(),
                "gap_type": str(raw.get("gap_type") or prev.get("gap_type") or STATUS_INTEGRATION_GAP).strip(),
                "status": lifecycle_status,
                "discovery_status": discovery_status,
                "operational_credit": 0.0,
                "compost_eligible": False,
                "owner": incoming_owner,
                "owner_scope": owner_scope,
                "previous_owners": prev_owners,
                "recommended_action": str(raw.get("recommended_action") or prev.get("recommended_action") or "diagnose_and_integrate"),
                "diagnostic_checks": [str(c) for c in (raw.get("diagnostic_checks") or prev.get("diagnostic_checks") or ["check_trigger", "check_discovery", "check_consumer"]) if isinstance(c, str) and c.strip()],
                "first_seen_utc": str(prev.get("first_seen_utc") or now),
                "last_seen_utc": now,
                "seen_count": int(prev.get("seen_count", 0)) + 1,
                "sources": sources,
                "reason": str(raw.get("reason") or prev.get("reason") or ""),
                "depends_on": [str(d) for d in (raw.get("depends_on") or prev.get("depends_on") or []) if isinstance(d, str) and d.strip()],
            }
        for active_id in resolve_active_ids:
            aid = str(active_id).strip()
            if aid in store and store[aid].get("status") != "resolved":
                store[aid]["status"] = "resolved"
                store[aid]["resolved_at_utc"] = now
                store[aid]["last_seen_utc"] = now
        for drop_id in drop_item_ids:
            did = str(drop_id).strip()
            if did:
                store.pop(did, None)
        payload: dict[str, Any] = {
            "schema_version": INTEGRATION_BACKLOG_SCHEMA_VERSION,
            "owner_scope": owner_scope,
            "updated_at_utc": now,
            "entry_count": len(store),
            "open_count": sum(1 for item in store.values() if item.get("status") == "open"),
            "entries": store,
        }
        _atomic_write_json(backlog_path, payload)
    return {"path": str(backlog_path), **payload}


def _extract_row_wave_id(row: Mapping[str, Any], detail: Mapping[str, Any]) -> str:
    """Extract canonical wave identifier from a ledger row or its detail payload."""
    for src in (row, detail):
        for key in ("wave_id", "wave"):
            val = src.get(key)
            if val is not None:
                text = str(val).strip()
                if text:
                    return text
    return ""


def _is_canonical_live_row(row: Mapping[str, Any], detail: Mapping[str, Any]) -> bool:
    """Return True iff a ledger row represents eligible live execution."""
    raw_prov = row.get("provenance")
    prov_src: str | None = None
    if isinstance(raw_prov, str):
        prov_src = raw_prov.strip()
    elif isinstance(raw_prov, Mapping):
        if raw_prov.get("dry_run") or raw_prov.get("fixture") or raw_prov.get("synthetic_test"):
            return False
        raw_src = raw_prov.get("source")
        if isinstance(raw_src, str):
            prov_src = raw_src.strip()
    if prov_src != PROVENANCE_LIVE:
        return False

    for src in (row, detail):
        if src.get("dry_run") or src.get("fixture") or src.get("synthetic_test"):
            return False
        mode = src.get("execution_mode")
        if mode is not None and str(mode).strip().lower() in {"dry_run", "mock"}:
            return False
    return True


def _is_noop_row(row: Mapping[str, Any], detail: Mapping[str, Any]) -> bool:
    """Return True iff a row explicitly declares a noop-only outcome."""
    return (
        str(row.get("outcome") or "").strip().lower() == "noop"
        or str(detail.get("outcome") or "").strip().lower() == "noop"
    )


def compute_canonical_effectiveness_join(
    rows: Sequence[Mapping[str, Any]],
    *,
    wave_id: str | None = None,
    exclude_capabilities: Collection[str] = (),
) -> dict[str, Any]:
    """Compute the single canonical consumer-closed effectiveness join over ledger rows.

    Joins ``effective`` / ``outcome_verified`` events strictly to eligible live
    ``invoked`` / ``executed`` events by ``(execution_id, capability_id)``.
    Orphan effective rows (missing ``execution_id`` or without a matching eligible
    live invocation) are structurally rejected with 0 credit so ``effective_ratio``
    is always ``<= 1.0`` without clipping.
    """
    excluded = {str(cap).strip() for cap in exclude_capabilities if str(cap).strip()}
    target_wave = str(wave_id).strip() if wave_id is not None and str(wave_id).strip() else None

    eligible_rows: list[tuple[Mapping[str, Any], Mapping[str, Any], str, str, str]] = []
    noop_suppressed = 0
    malformed_rows_rejected = 0
    invoked_keys: set[tuple[str, str]] = set()
    unkeyed_invoked_by_cap: dict[str, int] = {}
    invoked_by_cap: dict[str, int] = {}
    effective_by_cap: dict[str, int] = {}
    known_caps: set[str] = set()
    invoked_count = 0

    for row in rows:
        if not isinstance(row, Mapping):
            malformed_rows_rejected += 1
            continue
        detail = row.get("detail") if isinstance(row.get("detail"), Mapping) else {}
        if not _is_canonical_live_row(row, detail):
            continue
        if target_wave is not None and _extract_row_wave_id(row, detail) != target_wave:
            continue

        cap_id = str(row.get("capability_id") or row.get("organ_id") or "").strip()
        if not cap_id or cap_id in excluded:
            continue

        if _is_noop_row(row, detail):
            noop_suppressed += 1
            continue

        state = str(row.get("state") or row.get("event_type") or "").strip().lower()
        exec_id = str(row.get("execution_id") or detail.get("execution_id") or "").strip()
        known_caps.add(cap_id)

        if state in {"invoked", "executed"}:
            invoked_count += 1
            invoked_by_cap[cap_id] = invoked_by_cap.get(cap_id, 0) + 1
            if exec_id:
                invoked_keys.add((exec_id, cap_id))
            else:
                unkeyed_invoked_by_cap[cap_id] = unkeyed_invoked_by_cap.get(cap_id, 0) + 1
            continue

        if state in {"effective", "outcome_verified"}:
            eligible_rows.append((row, detail, cap_id, exec_id, state))

    effective_count = 0
    orphan_effective_rejected = 0
    effective_keys: set[tuple[str, str]] = set()
    unkeyed_effective_by_cap: dict[str, int] = {}

    for row, detail, cap_id, exec_id, _state in eligible_rows:
        if row.get("unverified_effective") is True or detail.get("unverified_effective") is True:
            orphan_effective_rejected += 1
            continue
        dec_state = str(
            row.get("decision_effect_state") or detail.get("decision_effect_state") or ""
        ).strip().upper()
        if dec_state in {"INVOKED", "UNVERIFIED"}:
            orphan_effective_rejected += 1
            continue
        if exec_id:
            key = (exec_id, cap_id)
            if key not in invoked_keys:
                orphan_effective_rejected += 1
                continue
            if key in effective_keys:
                continue
            effective_keys.add(key)
        else:
            if unkeyed_effective_by_cap.get(cap_id, 0) >= unkeyed_invoked_by_cap.get(cap_id, 0):
                orphan_effective_rejected += 1
                continue
            unkeyed_effective_by_cap[cap_id] = unkeyed_effective_by_cap.get(cap_id, 0) + 1

        effective_count += 1
        effective_by_cap[cap_id] = effective_by_cap.get(cap_id, 0) + 1

    distinct_invoked = len(invoked_by_cap)
    distinct_effective = len(effective_by_cap)
    raw_ratio = distinct_effective / distinct_invoked if distinct_invoked > 0 else None
    effective_ratio = (
        round(raw_ratio, 4) if raw_ratio is not None and math.isfinite(raw_ratio) else None
    )

    return {
        "invoked_count": invoked_count,
        "effective_count": effective_count,
        "orphan_effective_rejected": orphan_effective_rejected,
        "malformed_rows_rejected": malformed_rows_rejected,
        "noop_suppressed": noop_suppressed,
        "distinct_invoked": distinct_invoked,
        "distinct_effective": distinct_effective,
        "effective_ratio": effective_ratio,
        "invoked_by_cap": invoked_by_cap,
        "effective_by_cap": effective_by_cap,
        "known_capabilities": sorted(known_caps),
    }
