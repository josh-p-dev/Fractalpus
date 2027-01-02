"""SmartScripts capability ledger bridge and reconciliation helpers.

Pure Python 3.10+ stdlib module bridging SmartScript lifecycle seeding,
execution receipts, and capability ledger analytics with strict deduplication,
fail-closed ``dry_run`` handling, and ``<50ms`` warm-path summarization.
"""

from __future__ import annotations

import copy
import json
import math
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.recorder import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    VALID_PROVENANCES,
    emit_capability_ledger_event,
)
from fractalpus.smartscripts.v2_telemetry_verifier import (
    verify_ledger_telemetry,
    verify_telemetry_record,
)

__all__ = [
    "DEFAULT_BASELINE_LATENCY_MS",
    "DEFAULT_USD_PER_1K_TOKENS",
    "EPISTEMIC_STATES",
    "PROVENANCE_UNKNOWN",
    "SAVINGS_PRICING_BASIS",
    "record_execution_outcome",
    "record_seed_lifecycle_events",
    "summarize_capability_ledger",
    "sync_receipts_to_ledger",
]

DEFAULT_USD_PER_1K_TOKENS: float = 0.003
SAVINGS_PRICING_BASIS: str = (
    "system2_llm_ref_usd_per_1k_tokens=0.003;smartscript_local_tier_usd=0.0"
)
DEFAULT_BASELINE_LATENCY_MS: float = 0.0
PROVENANCE_UNKNOWN: str = "unknown"

EPISTEMIC_STATES: tuple[str, ...] = (
    "available",
    "invoked",
    "executed",
    "operational_ok",
    "observed",
    "verified_outcome",
    "experiential_eval",
    "measured_benefit",
)

_FAILED_VERIFICATION_STATUSES: frozenset[str] = frozenset(
    {"failed", "error", "rejected"}
)
_PASSED_VERIFICATION_STATUSES: frozenset[str] = frozenset(
    {"passed", "verified", "ok", "aligned"}
)
_VERIFICATION_BOOL_KEYS: tuple[str, ...] = (
    "verified",
    "post_condition_passed",
    "post_conditions_passed",
    "verification_passed",
    "shadow_verified",
    "outcome_verified",
)
_DIAGNOSTIC_OUTCOMES: frozenset[str] = frozenset(
    {"failure_discovered", "diagnostic_finding"}
)

_CANONICAL_STATES: tuple[str, ...] = (
    "available",
    "enabled",
    "discovered",
    "selected",
    "invoked",
    "executed",
    "effective",
    "verified",
)
_INACTIVE_HEALTH_STATES: frozenset[str] = frozenset(
    {"degraded", "quarantined", "retired"}
)
_DISABLED_HEALTH_STATES: frozenset[str] = frozenset(
    {"degraded", "quarantined", "retired", "disabled"}
)
_CACHE_MAX_ENTRIES: int = 64

_SUMMARY_CACHE_LOCK = threading.Lock()
_SUMMARY_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


def _resolve_ledger_path(
    repo_root: Path | str, ledger_path: Path | str | None
) -> Path:
    if ledger_path is not None:
        return Path(ledger_path)
    return Path(repo_root) / ".ops" / "capability_ledger.jsonl"


def _resolve_receipts_path(
    repo_root: Path | str, receipts_path: Path | str | None
) -> Path:
    if receipts_path is not None:
        return Path(receipts_path)
    return Path(repo_root) / ".ops" / "smartscripts" / "exec_receipts.jsonl"


def _normalize_path_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _invalidate_cache_for_path(ledger_path: Path) -> None:
    target_key = _normalize_path_key(ledger_path)
    with _SUMMARY_CACHE_LOCK:
        stale_keys = [
            key for key in _SUMMARY_CACHE if key and key[0] == target_key
        ]
        for key in stale_keys:
            _SUMMARY_CACHE.pop(key, None)


def _stat_signature(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _normalize_version(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "1"
    if isinstance(value, int):
        return str(value)
    text = str(value).strip()
    if not text:
        return "1"
    try:
        return str(int(text))
    except ValueError:
        return text


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(parsed):
        return default
    return parsed


def _normalize_provenance(value: Any) -> str:
    """Fail-close provenance normalization: missing/unknown never becomes live."""
    text = str(value or "").strip()
    if not text:
        return PROVENANCE_UNKNOWN
    if text in VALID_PROVENANCES:
        return text
    low = text.lower()
    if low == "synthetic" or low.startswith("synthetic"):
        return PROVENANCE_SYNTHETIC
    return PROVENANCE_UNKNOWN


def _has_failed_postcondition(
    rec: Mapping[str, Any],
    detail: Mapping[str, Any] | None = None,
) -> bool:
    """Return True if any verification/postcondition signal reports failure."""
    containers = (rec, detail) if isinstance(detail, Mapping) else (rec,)
    for container in containers:
        if any(container.get(key) is False for key in _VERIFICATION_BOOL_KEYS):
            return True
        status = str(container.get("verification_status") or "").strip().lower()
        if status in _FAILED_VERIFICATION_STATUSES:
            return True
    return False


def _has_explicit_verification_evidence(
    rec: Mapping[str, Any],
    detail: Mapping[str, Any] | None = None,
) -> bool:
    """Return True only on explicit, uncontradicted independent verification evidence."""
    if _has_failed_postcondition(rec, detail):
        return False
    containers = (rec, detail) if isinstance(detail, Mapping) else (rec,)
    for container in containers:
        status = str(container.get("verification_status") or "").strip().lower()
        if status == "unverified":
            return False
    for container in containers:
        if any(container.get(key) is True for key in _VERIFICATION_BOOL_KEYS):
            return True
        status = str(container.get("verification_status") or "").strip().lower()
        if status in _PASSED_VERIFICATION_STATUSES:
            return True
    return False


def _is_diagnostic_discovery(
    rec: Mapping[str, Any],
    detail: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a receipt represents a diagnostic discovering a real issue."""
    containers = (rec, detail) if isinstance(detail, Mapping) else (rec,)
    for container in containers:
        if container.get("diagnostic") is True:
            return True
        if container.get("discovered_failure") is True:
            return True
        if container.get("failure_discovered") is True:
            return True
        if str(container.get("kind") or "").strip().lower() == "diagnostic":
            return True
        if str(container.get("outcome") or "").strip().lower() in _DIAGNOSTIC_OUTCOMES:
            return True
    return False


def _read_jsonl_records(
    path: Path, *, max_bytes: int | None = None
) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        file_size = path.stat().st_size
    except OSError:
        return []
    if file_size <= 0:
        return []

    records: list[dict[str, Any]] = []
    try:
        with open(path, "rb") as fh:
            if max_bytes is not None and file_size > max_bytes:
                fh.seek(file_size - max_bytes)
                fh.readline()  # discard partial first line
            raw_bytes = fh.read()
    except OSError:
        return []

    for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _infer_smartscript_gear(rec: Mapping[str, Any]) -> str:
    """Infer 3-Gear tier (``S0``/``S1``/``S2``) honestly from receipt metadata."""
    for key in ("gear", "tier", "smartscript_tier"):
        raw = rec.get(key)
        if isinstance(raw, str):
            norm = raw.strip().upper()
            if norm in {"S0", "S1", "S2"}:
                return norm
    detail = rec.get("detail")
    if isinstance(detail, Mapping):
        for key in ("gear", "tier", "smartscript_tier"):
            raw = detail.get(key)
            if isinstance(raw, str):
                norm = raw.strip().upper()
                if norm in {"S0", "S1", "S2"}:
                    return norm
    s2_ms_val = _safe_float(rec.get("s2_ms"), 0.0)
    if s2_ms_val <= 0.0 and isinstance(detail, Mapping):
        s2_ms_val = _safe_float(detail.get("s2_ms"), 0.0)
    s2_exec_raw = rec.get("s2_executed")
    if s2_exec_raw is None and isinstance(detail, Mapping):
        s2_exec_raw = detail.get("s2_executed")
    if s2_exec_raw is True or s2_ms_val > 0.0:
        return "S2"
    if s2_exec_raw is False:
        return "S0"
    hint = " ".join(
        str(rec.get(k) or "")
        for k in ("execution_mode", "model", "s2_model", "s1_model")
    ).lower()
    if "system2" in hint or "deepseek" in hint or "s2" in hint.split("_"):
        return "S2"
    if "jev" in hint or "s1" in hint.split("_"):
        return "S1"
    return "S0"


def _compute_savings(
    rec: Mapping[str, Any],
    *,
    success: bool,
    execution_mode: str,
    provenance: str,
) -> dict[str, Any]:
    is_real_effective = (
        bool(success) is True
        and execution_mode != "dry_run"
        and provenance == PROVENANCE_LIVE
        and not _has_failed_postcondition(rec)
    )
    if not is_real_effective:
        return {
            "tokens_saved": 0,
            "baseline_ms": 0.0,
            "ms_saved": 0.0,
            "usd_saved": 0.0,
            "savings_basis": "unmeasured",
            "pricing_basis": SAVINGS_PRICING_BASIS,
        }

    measured_baseline_tokens = rec.get("measured_baseline_tokens")
    explicit_tokens_saved = rec.get("tokens_saved")
    if explicit_tokens_saved is None:
        explicit_tokens_saved = rec.get("baseline_tokens_saved")
    has_measured_token_basis = False
    if measured_baseline_tokens is not None:
        tokens_used = max(0, _safe_int(rec.get("tokens_used"), 0))
        tokens_saved = max(0, _safe_int(measured_baseline_tokens, 0) - tokens_used)
        has_measured_token_basis = tokens_saved > 0
    elif explicit_tokens_saved is not None:
        tokens_saved = max(0, _safe_int(explicit_tokens_saved))
    else:
        estimate = _safe_int(rec.get("tokens_saved_est"))
        tokens_saved = estimate if estimate >= 1 else 0

    raw_baseline_ms = _safe_float(rec.get("baseline_latency_ms"), 0.0)
    if raw_baseline_ms > 0.0:
        baseline_ms = raw_baseline_ms
        actual_latency_ms = max(0.0, _safe_float(rec.get("latency_ms"), 0.0))
        ms_saved = round(max(0.0, baseline_ms - actual_latency_ms), 2)
        has_measured_latency_basis = True
    else:
        baseline_ms = 0.0
        ms_saved = 0.0
        has_measured_latency_basis = False

    if has_measured_latency_basis or has_measured_token_basis:
        savings_basis = "measured_baseline"
    elif tokens_saved > 0:
        savings_basis = "estimated"
    else:
        savings_basis = "unmeasured"

    usd_saved = round((tokens_saved / 1000.0) * DEFAULT_USD_PER_1K_TOKENS, 6)
    return {
        "tokens_saved": tokens_saved,
        "baseline_ms": round(baseline_ms, 2),
        "ms_saved": ms_saved,
        "usd_saved": usd_saved,
        "savings_basis": savings_basis,
        "pricing_basis": SAVINGS_PRICING_BASIS,
    }


def _coerce_receipt_mapping(receipt: Any) -> dict[str, Any]:
    if hasattr(receipt, "to_dict") and callable(receipt.to_dict):
        data = receipt.to_dict()
        if isinstance(data, Mapping):
            return dict(data)
    if isinstance(receipt, Mapping):
        return dict(receipt)
    raise TypeError(
        f"receipt must be a Mapping or expose to_dict(), got {type(receipt).__name__}"
    )


def record_seed_lifecycle_events(
    repo_root: Path | str,
    seeded_skills: Sequence[str | Mapping[str, Any]],
    *,
    store_dir: Path | str | None = None,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Emit idempotent ``available`` and ``enabled`` lifecycle events for seeded skills."""
    target_ledger = _resolve_ledger_path(repo_root, ledger_path)
    existing: set[tuple[str, str, str]] = set()

    for rec in _read_jsonl_records(target_ledger):
        cap_id = str(rec.get("capability_id") or "").strip()
        state = str(rec.get("state") or "").strip()
        if not cap_id or state not in {"available", "enabled"}:
            continue
        detail = rec.get("detail")
        raw_ver = (
            detail.get("version")
            if isinstance(detail, Mapping) and "version" in detail
            else rec.get("version")
        )
        existing.add((cap_id, state, _normalize_version(raw_ver)))

    emitted = 0
    skipped_existing = 0
    skills_processed = 0

    disk_by_id: dict[str, dict[str, Any]] = {}
    if any(isinstance(item, str) for item in seeded_skills):
        skills, _ = _scan_smartscripts_on_disk(repo_root, store_dir=store_dir)
        disk_by_id = {
            skill["skill_id"]: skill for skill in skills if skill["version"] is not None
        }

    for item in seeded_skills:
        if isinstance(item, str):
            if item.strip() not in disk_by_id:
                continue
            item = disk_by_id[item.strip()]
        if isinstance(item, Mapping):
            skill_id = str(
                item.get("skill_id")
                or item.get("capability_id")
                or item.get("id")
                or ""
            ).strip()
            raw_ver = item.get("version", 1)
            norm_version = _normalize_version(raw_ver)
            version_val = int(norm_version) if norm_version.isdigit() else norm_version
            source = str(item.get("source") or "seed")
            enabled = item.get("enabled", True) is True and not item.get("rollback_disabled")
            degraded = bool(item.get("degraded", False))
            health_state = str(item.get("health_state") or "").strip().lower()
            extra_detail = {
                k: v
                for k, v in item.items()
                if k
                not in {
                    "skill_id",
                    "capability_id",
                    "id",
                    "version",
                    "source",
                    "enabled",
                    "degraded",
                    "health_state",
                }
            }
        else:
            continue

        if not skill_id:
            continue

        skills_processed += 1
        target_states = ["available"]
        if (
            enabled
            and not degraded
            and health_state not in _DISABLED_HEALTH_STATES
        ):
            target_states.append("enabled")

        detail_payload: dict[str, Any] = {
            "version": version_val,
            "source": source,
            "health_state": health_state or "healthy",
        }
        if extra_detail:
            detail_payload.update(extra_detail)

        for state in target_states:
            key = (skill_id, state, norm_version)
            if key in existing:
                skipped_existing += 1
                continue
            emit_capability_ledger_event(
                target_ledger,
                capability_id=skill_id,
                state=state,
                kind="smartscript",
                detail=detail_payload,
                provenance=PROVENANCE_LIVE,
            )
            existing.add(key)
            emitted += 1

    if emitted > 0:
        _invalidate_cache_for_path(target_ledger)

    return {
        "emitted": emitted,
        "skipped_existing": skipped_existing,
        "ledger_path": str(target_ledger),
        "skills_processed": skills_processed,
    }


def _is_receipt_verified(
    rec: Mapping[str, Any],
    *,
    execution_mode: str,
    provenance: str,
    is_effective: bool,
) -> bool:
    """Return True only when a real live receipt has explicit independent verification."""
    if (
        not is_effective
        or execution_mode == "dry_run"
        or provenance != PROVENANCE_LIVE
    ):
        return False
    return _has_explicit_verification_evidence(rec)


def _receipt_states(rec: Mapping[str, Any]) -> list[str]:
    """Map a receipt to canonical ledger states without conflating exit 0 with verified."""
    states = ["invoked"]
    provenance = _normalize_provenance(rec.get("provenance"))
    if provenance != PROVENANCE_LIVE:
        return states
    execution_mode = str(rec.get("execution_mode") or "live").strip().lower()
    if execution_mode == "dry_run":
        return states
    # A compact success receipt may omit step details. If the runtime
    # supplied a trace, at least one step must actually have run.
    steps = rec.get("step_outputs")
    ran_step = isinstance(steps, list) and any(
        isinstance(step, Mapping) and not step.get("skipped") and "exit_code" in step
        for step in steps
    )
    success = rec.get("success") is True
    if ran_step or (success and "step_outputs" not in rec):
        states.append("executed")
        if (
            success
            and not _has_failed_postcondition(rec)
            and _is_receipt_verified(
                rec,
                execution_mode=execution_mode,
                provenance=provenance,
                is_effective=True,
            )
        ):
            states.append("effective")
            states.append("verified")
    return states


def _compute_epistemic_flags(
    rec: Mapping[str, Any],
    *,
    provenance: str,
    execution_mode: str,
    states: Sequence[str],
    savings: Mapping[str, Any] | None = None,
) -> dict[str, bool]:
    """Compute distinct epistemic outcome flags for a receipt."""
    is_live = provenance == PROVENANCE_LIVE and execution_mode != "dry_run"
    executed = is_live and "executed" in states
    success = rec.get("success") is True
    diag = _is_diagnostic_discovery(rec)
    verified_outcome = is_live and "verified" in states
    operational_ok = executed and (success or diag)
    observed = executed and (diag or rec.get("observed") is True)
    experiential_eval = bool(rec.get("experiential_eval") is True)
    measured_benefit = bool(
        verified_outcome
        and isinstance(savings, Mapping)
        and savings.get("savings_basis") == "measured_baseline"
        and (
            _safe_int(savings.get("tokens_saved")) > 0
            or _safe_float(savings.get("ms_saved")) > 0.0
        )
    )
    return {
        "operational_ok": operational_ok,
        "observed": observed,
        "verified_outcome": verified_outcome,
        "experiential_eval": experiential_eval,
        "measured_benefit": measured_benefit,
        "diagnostic_discovery": diag,
    }


def record_execution_outcome(
    repo_root: Path | str,
    receipt: Any,
    *,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Bridge a SmartScript execution receipt to deduplicated capability ledger events."""
    target_ledger = _resolve_ledger_path(repo_root, ledger_path)
    rec = _coerce_receipt_mapping(receipt)

    skill_id = str(
        rec.get("skill_id") or rec.get("capability_id") or ""
    ).strip()
    version = rec.get("version", 1)
    receipt_id = str(rec.get("receipt_id") or "").strip()
    execution_id = str(rec.get("execution_id") or "").strip()
    execution_mode = str(rec.get("execution_mode") or "live").strip().lower()
    states = _receipt_states(rec)
    success = "effective" in states
    s2_ms_raw = rec.get("s2_ms")
    s2_ms_val = max(0.0, _safe_float(s2_ms_raw, 0.0)) if s2_ms_raw is not None else None
    raw_latency = rec.get("latency_ms")
    if raw_latency is None and s2_ms_val is not None:
        latency_ms = s2_ms_val
    else:
        latency_ms = max(0.0, _safe_float(raw_latency, 0.0))
    provenance = _normalize_provenance(rec.get("provenance"))
    parent_event_id_raw = rec.get("parent_event_id")
    current_parent: str | None = (
        str(parent_event_id_raw).strip()
        if parent_event_id_raw is not None and str(parent_event_id_raw).strip()
        else None
    )

    if execution_mode == "dry_run":
        dry_run_savings = {
            "tokens_saved": 0,
            "ms_saved": 0.0,
            "usd_saved": 0.0,
            "pricing_basis": SAVINGS_PRICING_BASIS,
        }
        return {
            "emitted_states": [],
            "skipped_states": ["dry_run"],
            "savings": dry_run_savings,
            "ledger_path": str(target_ledger),
            "execution_id": execution_id,
            "receipt_id": receipt_id,
            "telemetry_verification": verify_telemetry_record(
                {**rec, **dry_run_savings, "execution_mode": execution_mode},
            ),
        }

    if provenance == PROVENANCE_UNKNOWN:
        unknown_savings = {
            "tokens_saved": 0,
            "baseline_ms": 0.0,
            "ms_saved": 0.0,
            "usd_saved": 0.0,
            "savings_basis": "unmeasured",
            "pricing_basis": SAVINGS_PRICING_BASIS,
        }
        return {
            "emitted_states": [],
            "skipped_states": ["unknown_provenance"],
            "savings": unknown_savings,
            "provenance": provenance,
            "epistemic_flags": _compute_epistemic_flags(
                rec,
                provenance=provenance,
                execution_mode=execution_mode,
                states=[],
                savings=unknown_savings,
            ),
            "ledger_path": str(target_ledger),
            "execution_id": execution_id,
            "receipt_id": receipt_id,
            "telemetry_verification": verify_telemetry_record(
                {**rec, **unknown_savings, "execution_mode": execution_mode, "provenance": provenance},
            ),
        }

    savings = _compute_savings(
        rec,
        success=success,
        execution_mode=execution_mode,
        provenance=provenance,
    )
    epistemic_flags = _compute_epistemic_flags(
        rec,
        provenance=provenance,
        execution_mode=execution_mode,
        states=states,
        savings=savings,
    )
    existing_by_exec: dict[tuple[str, str], str] = {}
    existing_by_receipt: dict[tuple[str, str], str] = {}
    for entry in _read_jsonl_records(target_ledger):
        state = str(entry.get("state") or "").strip()
        if state not in {"invoked", "executed", "effective", "verified"}:
            continue
        ev_id = str(entry.get("event_id") or "").strip()
        ex_id = str(entry.get("execution_id") or "").strip()
        if ex_id:
            existing_by_exec[(ex_id, state)] = ev_id
        det = entry.get("detail")
        if isinstance(det, Mapping):
            rc_id = str(det.get("receipt_id") or "").strip()
            if rc_id:
                existing_by_receipt[(rc_id, state)] = ev_id

    gear = _infer_smartscript_gear(rec)
    baseline_ms = float(savings.get("baseline_ms") or 0.0)
    pareto_tok = float(savings["tokens_saved"]) if savings["tokens_saved"] > 0 else None
    pareto_usd = float(savings["usd_saved"]) if savings["usd_saved"] > 0 else None
    detail: dict[str, Any] = {
        "receipt_id": receipt_id,
        "execution_mode": execution_mode,
        "version": version,
        "gear": gear,
        "latency_ms": latency_ms,
        "baseline_ms": baseline_ms,
        "tokens_saved": savings["tokens_saved"],
        "ms_saved": savings["ms_saved"],
        "usd_saved": savings["usd_saved"],
        "savings_basis": savings["savings_basis"],
        "pricing_basis": SAVINGS_PRICING_BASIS,
        "operational_ok": epistemic_flags["operational_ok"],
        "observed": epistemic_flags["observed"],
        "verified_outcome": epistemic_flags["verified_outcome"],
        "experiential_eval": epistemic_flags["experiential_eval"],
        "measured_benefit": epistemic_flags["measured_benefit"],
        "diagnostic_discovery": epistemic_flags["diagnostic_discovery"],
    }
    for _vk in _VERIFICATION_BOOL_KEYS:
        if _vk in rec and isinstance(rec[_vk], bool):
            detail[_vk] = rec[_vk]
    if rec.get("verification_status") is not None:
        detail["verification_status"] = str(rec.get("verification_status")).strip().lower()
    if pareto_tok is not None:
        detail["pareto_token_uplift"] = pareto_tok
    if pareto_usd is not None:
        detail["pareto_usd_uplift"] = pareto_usd
    if s2_ms_val is not None:
        detail["s2_ms"] = round(s2_ms_val, 3)
    s2_exec_raw = rec.get("s2_executed")
    if isinstance(s2_exec_raw, bool):
        detail["s2_executed"] = s2_exec_raw and provenance != PROVENANCE_SYNTHETIC
    elif gear == "S2" and s2_ms_val is not None and s2_ms_val > 0.0 and provenance != PROVENANCE_SYNTHETIC:
        detail["s2_executed"] = True
    s2_model_raw = rec.get("s2_model")
    if isinstance(s2_model_raw, str) and s2_model_raw.strip():
        detail["s2_model"] = s2_model_raw.strip()

    emitted_states: list[str] = []
    skipped_states: list[str] = []

    for state in states:
        existing_ev_id: str | None = None
        if execution_id and (execution_id, state) in existing_by_exec:
            existing_ev_id = existing_by_exec[(execution_id, state)]
        elif receipt_id and (receipt_id, state) in existing_by_receipt:
            existing_ev_id = existing_by_receipt[(receipt_id, state)]

        if existing_ev_id is not None:
            skipped_states.append(state)
            if existing_ev_id:
                current_parent = existing_ev_id
            continue

        emitted_record = emit_capability_ledger_event(
            target_ledger,
            capability_id=skill_id,
            state=state,
            kind="smartscript",
            detail=detail,
            execution_id=execution_id,
            parent_event_id=current_parent,
            provenance=provenance,
            gear=gear,
            baseline_ms=baseline_ms if baseline_ms > 0.0 else None,
            pareto_token_uplift=pareto_tok,
            pareto_usd_uplift=pareto_usd,
        )
        new_event_id = str(emitted_record.get("event_id") or "").strip()
        if new_event_id:
            current_parent = new_event_id
        if execution_id:
            existing_by_exec[(execution_id, state)] = new_event_id
        if receipt_id:
            existing_by_receipt[(receipt_id, state)] = new_event_id
        emitted_states.append(state)

    if emitted_states:
        _invalidate_cache_for_path(target_ledger)

    return {
        "emitted_states": emitted_states,
        "skipped_states": skipped_states,
        "savings": savings,
        "provenance": provenance,
        "epistemic_flags": epistemic_flags,
        "ledger_path": str(target_ledger),
        "execution_id": execution_id,
        "receipt_id": receipt_id,
        "telemetry_verification": verify_telemetry_record(
            {
                **rec,
                "capability_id": skill_id,
                "execution_mode": execution_mode,
                "provenance": provenance,
                "success": success,
                "latency_ms": latency_ms,
                "tokens_saved": savings["tokens_saved"],
                "ms_saved": savings["ms_saved"],
                "usd_saved": savings["usd_saved"],
            },
            receipt=rec,
        ),
    }


def sync_receipts_to_ledger(
    repo_root: Path | str,
    *,
    ledger_path: Path | str | None = None,
    receipts_path: Path | str | None = None,
) -> dict[str, Any]:
    """Idempotently bridge eligible execution receipts into the capability ledger."""
    target_ledger = _resolve_ledger_path(repo_root, ledger_path)
    target_receipts = _resolve_receipts_path(repo_root, receipts_path)

    effective_exec_ids: set[str] = set()
    effective_receipt_ids: set[str] = set()
    verified_exec_ids: set[str] = set()
    verified_receipt_ids: set[str] = set()
    for entry in _read_jsonl_records(target_ledger):
        st = str(entry.get("state") or "").strip()
        if st not in {"effective", "verified"}:
            continue
        ex_id = str(entry.get("execution_id") or "").strip()
        det = entry.get("detail")
        rc_id = (
            str(det.get("receipt_id") or "").strip()
            if isinstance(det, Mapping)
            else ""
        )
        if st == "effective":
            if ex_id:
                effective_exec_ids.add(ex_id)
            if rc_id:
                effective_receipt_ids.add(rc_id)
        elif st == "verified":
            if ex_id:
                verified_exec_ids.add(ex_id)
            if rc_id:
                verified_receipt_ids.add(rc_id)

    bridged = 0
    skipped_existing = 0
    skipped_ineligible = 0

    for rec in _read_jsonl_records(target_receipts):
        execution_mode = str(rec.get("execution_mode") or "live").strip().lower()
        target_states = _receipt_states(rec)
        if execution_mode == "dry_run" or "effective" not in target_states:
            skipped_ineligible += 1
            continue

        needs_verified = "verified" in target_states
        rcpt_id = str(rec.get("receipt_id") or "").strip()
        exec_id = str(rec.get("execution_id") or "").strip()
        has_effective = (rcpt_id and rcpt_id in effective_receipt_ids) or (
            exec_id and exec_id in effective_exec_ids
        )
        has_verified = (rcpt_id and rcpt_id in verified_receipt_ids) or (
            exec_id and exec_id in verified_exec_ids
        )
        if has_effective and (not needs_verified or has_verified):
            skipped_existing += 1
            continue

        record_execution_outcome(repo_root, rec, ledger_path=target_ledger)
        bridged += 1
        if rcpt_id:
            effective_receipt_ids.add(rcpt_id)
            if needs_verified:
                verified_receipt_ids.add(rcpt_id)
        if exec_id:
            effective_exec_ids.add(exec_id)
            if needs_verified:
                verified_exec_ids.add(exec_id)

    return {
        "bridged": bridged,
        "skipped_existing": skipped_existing,
        "skipped_ineligible": skipped_ineligible,
        "ledger_path": str(target_ledger),
        "receipts_path": str(target_receipts),
    }


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _scan_smartscripts_on_disk(
    repo_root: Path | str,
    *,
    store_dir: Path | str | None = None,
) -> tuple[list[dict[str, Any]], tuple[Any, ...]]:
    base_dir = (
        Path(store_dir) if store_dir is not None else Path(repo_root) / ".ops" / "smartscripts"
    )
    if not base_dir.is_dir():
        return ([], ())

    skills: list[dict[str, Any]] = []
    sig_parts: list[tuple[Any, ...]] = []

    try:
        entries = sorted(base_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return ([], ())

    for child in entries:
        if not child.is_dir():
            continue
        active_path = child / "active.json"
        health_path = child / "health.json"
        active = _read_json_dict(active_path)
        health = _read_json_dict(health_path)
        if active_path.is_file():
            active_ver = _safe_int(active.get("active_version"))
        else:
            active_ver = max(
                (_safe_int(path.name[1:].removesuffix(".manifest.json"))
                 for path in child.glob("v*.manifest.json")),
                default=0,
            )
            if active_ver <= 0:
                continue
        manifest = _read_json_dict(child / f"v{active_ver}.manifest.json")
        resolved = (
            active_ver > 0
            and _safe_int(manifest.get("version")) == active_ver
            and manifest.get("skill_id") == child.name
            and active.get("skill_id", child.name) == child.name
        )

        skill_id = str(
            active.get("skill_id")
            or manifest.get("skill_id")
            or child.name
        ).strip()
        if not skill_id:
            continue

        health_state = str(
            health.get("health_state")
            or health.get("status")
            or health.get("state")
            or active.get("health_state")
            or active.get("status")
            or ""
        ).strip().lower()
        degraded = bool(
            any(
                source.get("degraded") or source.get("quarantined") or source.get("retired")
                for source in (manifest, active, health)
            )
            or health_state in _INACTIVE_HEALTH_STATES
        )

        enabled = (
            resolved
            and all(
                source.get("enabled", True) is True and not source.get("rollback_disabled")
                for source in (manifest, active, health)
            )
            and not degraded
            and health_state not in _DISABLED_HEALTH_STATES
        )

        skills.append(
            {
                "skill_id": skill_id,
                "version": active_ver if resolved else None,
                "enabled": enabled,
                "degraded": degraded,
                "health_state": health_state or "healthy",
            }
        )
        sig_parts.append(
            (
                skill_id,
                enabled,
                degraded,
                health_state or "healthy",
                _stat_signature(active_path),
                _stat_signature(health_path),
            )
        )

    return (skills, tuple(sig_parts))


def _normalize_smartscripts_input(
    smartscripts: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], tuple[Any, ...]]:
    normalized: list[dict[str, Any]] = []
    sig_parts: list[tuple[Any, ...]] = []
    for item in smartscripts:
        if not isinstance(item, Mapping):
            continue
        skill_id = str(
            item.get("skill_id")
            or item.get("capability_id")
            or item.get("id")
            or ""
        ).strip()
        if not skill_id:
            continue
        health_state = str(
            item.get("health_state") or item.get("status") or ""
        ).strip().lower()
        degraded = bool(
            item.get("degraded", False)
            or health_state in _INACTIVE_HEALTH_STATES
        )
        enabled_flag = bool(item.get("enabled", True))
        enabled = (
            enabled_flag
            and not degraded
            and health_state not in _DISABLED_HEALTH_STATES
        )
        normalized.append(
            {
                "skill_id": skill_id,
                "enabled": enabled,
                "degraded": degraded,
                "health_state": health_state or "healthy",
            }
        )
        sig_parts.append((skill_id, enabled, degraded, health_state or "healthy"))
    sig_parts.sort()
    return (normalized, tuple(sig_parts))


def _new_per_skill_bucket() -> dict[str, Any]:
    bucket: dict[str, Any] = {state: 0 for state in _CANONICAL_STATES}
    for ep_state in EPISTEMIC_STATES:
        bucket.setdefault(ep_state, 0)
    bucket["tokens_saved"] = 0
    bucket["ms_saved"] = 0.0
    bucket["usd_saved"] = 0.0
    bucket["measured_runs"] = 0
    bucket["unmeasured_runs"] = 0
    bucket["quarantined"] = 0
    bucket["savings_basis"] = "unmeasured"
    return bucket


def _extract_effective_savings_from_ledger(
    detail: Mapping[str, Any],
    matched_receipt: Mapping[str, Any] | None,
    *,
    entry_provenance: str = PROVENANCE_UNKNOWN,
) -> dict[str, Any]:
    record = dict(matched_receipt or {})
    record.update({key: value for key, value in detail.items() if value is not None})
    if record.get("baseline_latency_ms") is None and detail.get("baseline_ms") is not None:
        record["baseline_latency_ms"] = detail["baseline_ms"]
    # Preserve the authoritative provenance fail-closed check.
    eff_prov = entry_provenance if entry_provenance != PROVENANCE_LIVE else _normalize_provenance(
        record.get("provenance") if record.get("provenance") is not None else entry_provenance
    )
    savings = _compute_savings(
        record,
        success=True,
        execution_mode=str(record.get("execution_mode") or "live").strip().lower(),
        provenance=eff_prov,
    )
    # Only carry through stored ms_saved when there was an explicit baseline.
    has_baseline = _safe_float(record.get("baseline_latency_ms"), 0.0) > 0.0 or (
        _safe_float(detail.get("baseline_ms"), 0.0) > 0.0
    )
    if has_baseline and detail.get("ms_saved") is not None:
        savings["ms_saved"] = round(max(0.0, _safe_float(detail["ms_saved"])), 2)
    elif not has_baseline:
        savings["ms_saved"] = 0.0
        savings["baseline_ms"] = 0.0
    if detail.get("usd_saved") is not None and savings["tokens_saved"] > 0:
        savings["usd_saved"] = round(max(0.0, _safe_float(detail["usd_saved"])), 6)
    return savings


def summarize_capability_ledger(
    repo_root: Path | str,
    *,
    smartscripts: Sequence[Mapping[str, Any]] | None = None,
    ledger_path: Path | str | None = None,
    receipts_path: Path | str | None = None,
) -> dict[str, Any]:
    """Reconcile capability ledger, execution receipts, and disk smartscripts."""
    target_ledger = _resolve_ledger_path(repo_root, ledger_path)
    prev_ledger = target_ledger.with_suffix(".prev.jsonl")
    target_receipts = _resolve_receipts_path(repo_root, receipts_path)

    if smartscripts is None:
        disk_skills, skills_sig = _scan_smartscripts_on_disk(repo_root)
    else:
        disk_skills, skills_sig = _normalize_smartscripts_input(smartscripts)

    cache_key = (
        _normalize_path_key(target_ledger),
        _stat_signature(target_ledger),
        _normalize_path_key(prev_ledger),
        _stat_signature(prev_ledger),
        _normalize_path_key(target_receipts),
        _stat_signature(target_receipts),
        skills_sig,
    )
    with _SUMMARY_CACHE_LOCK:
        cached = _SUMMARY_CACHE.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)

    counts: dict[str, int] = {state: 0 for state in _CANONICAL_STATES}
    epistemic_counts: dict[str, int] = {state: 0 for state in EPISTEMIC_STATES}
    per_skill: dict[str, dict[str, Any]] = {}

    def _ensure_skill(skill_id: str) -> dict[str, Any]:
        bucket = per_skill.get(skill_id)
        if bucket is None:
            bucket = _new_per_skill_bucket()
            per_skill[skill_id] = bucket
        return bucket

    disk_available_ids: set[str] = set()
    disk_enabled_ids: set[str] = set()
    for sk in disk_skills:
        sid = sk["skill_id"]
        disk_available_ids.add(sid)
        if sk["enabled"]:
            disk_enabled_ids.add(sid)
    disk_disabled_or_degraded_ids = disk_available_ids - disk_enabled_ids

    receipts = _read_jsonl_records(target_receipts)
    receipt_by_rcpt: dict[str, dict[str, Any]] = {}
    receipt_by_exec: dict[str, dict[str, Any]] = {}
    for rec in receipts:
        mode = str(rec.get("execution_mode") or "live").strip().lower()
        if mode == "dry_run":
            continue
        rc_id = str(rec.get("receipt_id") or "").strip()
        ex_id = str(rec.get("execution_id") or "").strip()
        if rc_id:
            receipt_by_rcpt[rc_id] = rec
        if ex_id:
            receipt_by_exec[ex_id] = rec

    ledger_entries: list[dict[str, Any]] = []
    if prev_ledger.is_file():
        ledger_entries.extend(_read_jsonl_records(prev_ledger))
    ledger_entries.extend(_read_jsonl_records(target_ledger))

    ledger_available_ids: set[str] = set()
    ledger_enabled_ids: set[str] = set()
    anon_available = 0
    anon_enabled = 0

    seen_exec_ids: dict[str, set[tuple[str, str]]] = {
        "invoked": set(),
        "executed": set(),
        "effective": set(),
        "verified": set(),
    }
    seen_receipt_ids: dict[str, set[tuple[str, str]]] = {
        "invoked": set(),
        "executed": set(),
        "effective": set(),
        "verified": set(),
    }

    total_tokens_saved = 0
    total_ms_saved = 0.0
    total_usd_saved = 0.0
    total_latency_ms = 0.0
    latency_samples = 0
    total_token_cost_usd = 0.0
    cost_samples = 0
    effective_runs = 0
    measured_runs = 0
    unmeasured_runs = 0
    quarantined_entries = 0
    quarantined_reasons: dict[str, int] = {}
    s2_executed_count = 0
    total_s2_ms = 0.0
    seen_s2_exec_keys: set[tuple[str, str]] = set()
    legacy_stub_rows_skipped = 0
    noop_rows_suppressed = 0
    plumbing_rows_coalesced = 0
    _seen_envelope_redact_states: set[str] = set()

    def _quarantine(reason: str, skill_id: str = "") -> None:
        nonlocal quarantined_entries
        quarantined_entries += 1
        quarantined_reasons[reason] = quarantined_reasons.get(reason, 0) + 1
        if skill_id:
            _ensure_skill(skill_id)["quarantined"] += 1

    for entry in ledger_entries:
        state = str(entry.get("state") or "").strip()
        if state not in counts:
            continue
        detail = entry.get("detail") if isinstance(entry.get("detail"), Mapping) else {}
        exec_mode = str(detail.get("execution_mode") or "").strip().lower()
        if exec_mode == "dry_run":
            continue

        cap_id = str(entry.get("capability_id") or "").strip()
        provenance = _normalize_provenance(entry.get("provenance"))

        if (
            str(entry.get("outcome") or "").strip().lower() == "noop"
            or str(detail.get("outcome") or "").strip().lower() == "noop"
        ):
            noop_rows_suppressed += 1
            continue

        if (
            cap_id == "fractalpus.comms.envelope"
            and "redact" in str(entry.get("phase") or "").strip().lower()
            and state in {"invoked", "executed", "effective"}
        ):
            if state in _seen_envelope_redact_states:
                plumbing_rows_coalesced += 1
                continue
            _seen_envelope_redact_states.add(state)

        if state == "available":
            if cap_id:
                ledger_available_ids.add(cap_id)
            else:
                anon_available += 1
            continue

        if state == "enabled":
            if cap_id:
                ledger_enabled_ids.add(cap_id)
            else:
                anon_enabled += 1
            continue

        if state in {"discovered", "selected"}:
            counts[state] += 1
            if cap_id:
                _ensure_skill(cap_id)[state] += 1
            continue

        # state in {"invoked", "executed", "effective", "verified"}
        if state in {"executed", "effective", "verified"} and provenance != PROVENANCE_LIVE:
            _quarantine("unknown_or_synthetic_provenance", cap_id)
            continue
        if (
            state in {"effective", "verified"}
            and "success" in detail
            and detail.get("success") is False
        ):
            _quarantine("failed_execution", cap_id)
            continue
        if state in {"effective", "verified"} and _has_failed_postcondition(entry, detail):
            _quarantine("failed_postcondition", cap_id)
            if cap_id and _is_diagnostic_discovery(entry, detail):
                bucket_diag = _ensure_skill(cap_id)
                epistemic_counts["operational_ok"] += 1
                epistemic_counts["observed"] += 1
                bucket_diag["operational_ok"] += 1
                bucket_diag["observed"] += 1
            continue
        if state == "verified" and detail.get("verified") is False:
            _quarantine("unverified_claim", cap_id)
            continue

        if not cap_id:
            legacy_stub_rows_skipped += 1
            continue

        ex_id = str(entry.get("execution_id") or "").strip()
        rc_id = str(detail.get("receipt_id") or "").strip()
        matched_receipt: dict[str, Any] | None = None
        if rc_id and rc_id in receipt_by_rcpt:
            matched_receipt = receipt_by_rcpt[rc_id]
        elif ex_id and ex_id in receipt_by_exec:
            matched_receipt = receipt_by_exec[ex_id]

        if matched_receipt is not None:
            if state not in _receipt_states(matched_receipt):
                if state in {"effective", "verified"}:
                    _quarantine("receipt_does_not_support_state", cap_id)
                continue
            if not rc_id:
                rc_id = str(matched_receipt.get("receipt_id") or "").strip()
            if not ex_id:
                ex_id = str(matched_receipt.get("execution_id") or "").strip()
        elif state in {"effective", "verified"}:
            has_ev = _has_explicit_verification_evidence(entry, detail)
            if not has_ev:
                _quarantine("unverified_effective" if state == "effective" else "unverified_claim", cap_id)
                if state == "effective":
                    epistemic_counts["operational_ok"] += 1
                    _ensure_skill(cap_id)["operational_ok"] += 1
                    if _is_diagnostic_discovery(entry, detail):
                        epistemic_counts["observed"] += 1
                        _ensure_skill(cap_id)["observed"] += 1
                continue

        ex_key = (cap_id, ex_id) if ex_id else None
        rc_key = (cap_id, rc_id) if rc_id else None
        if (ex_key is not None and ex_key in seen_exec_ids[state]) or (
            rc_key is not None and rc_key in seen_receipt_ids[state]
        ):
            continue

        if ex_key is not None:
            seen_exec_ids[state].add(ex_key)
        if rc_key is not None:
            seen_receipt_ids[state].add(rc_key)

        bucket = _ensure_skill(cap_id)
        counts[state] += 1
        bucket[state] += 1
        if state in {"invoked", "executed"}:
            epistemic_counts[state] += 1
            bucket[state] = bucket.get(state, 0)
        if state == "executed":
            if detail.get("operational_ok") is True or (
                matched_receipt is not None
                and (matched_receipt.get("success") is True or _is_diagnostic_discovery(matched_receipt))
            ):
                epistemic_counts["operational_ok"] += 1
                bucket["operational_ok"] += 1
            if detail.get("observed") is True or _is_diagnostic_discovery(entry, detail) or (
                matched_receipt is not None and _is_diagnostic_discovery(matched_receipt)
            ):
                epistemic_counts["observed"] += 1
                bucket["observed"] += 1
        if state == "verified":
            epistemic_counts["verified_outcome"] += 1
            bucket["verified_outcome"] += 1
        if detail.get("experiential_eval") is True:
            epistemic_counts["experiential_eval"] += 1
            bucket["experiential_eval"] += 1

        if state in {"executed", "effective"} and provenance == PROVENANCE_LIVE:
            entry_gear = _infer_smartscript_gear(
                {**entry, "detail": detail}
            )
            entry_s2_ms = max(
                0.0,
                _safe_float(
                    detail.get("s2_ms")
                    if detail.get("s2_ms") is not None
                    else (matched_receipt.get("s2_ms") if matched_receipt else None),
                    0.0,
                ),
            )
            entry_s2_flag = (
                detail.get("s2_executed") is True
                or entry.get("s2_executed") is True
                or (matched_receipt is not None and matched_receipt.get("s2_executed") is True)
                or entry_s2_ms > 0.0
                or entry_gear == "S2"
            )
            is_s2_explicitly_false = (
                detail.get("s2_executed") is False
                or entry.get("s2_executed") is False
                or (matched_receipt is not None and matched_receipt.get("s2_executed") is False)
            )
            if entry_s2_flag and not is_s2_explicitly_false and cap_id != "fractalpus.comms.envelope":
                s2_dedup_id = ex_id or rc_id or str(entry.get("event_id") or "")
                s2_key = (cap_id, s2_dedup_id)
                if not s2_dedup_id or s2_key not in seen_s2_exec_keys:
                    if s2_dedup_id:
                        seen_s2_exec_keys.add(s2_key)
                    s2_executed_count += 1
                    total_s2_ms += entry_s2_ms

        if state == "effective":
            eff_savings = _extract_effective_savings_from_ledger(
                detail, matched_receipt, entry_provenance=provenance
            )
            effective_runs += 1
            if eff_savings.get("savings_basis") == "measured_baseline":
                measured_runs += 1
                bucket["measured_runs"] += 1
                if eff_savings["tokens_saved"] > 0 or eff_savings["ms_saved"] > 0.0:
                    epistemic_counts["measured_benefit"] += 1
                    bucket["measured_benefit"] += 1
            else:
                unmeasured_runs += 1
                bucket["unmeasured_runs"] += 1
            total_tokens_saved += eff_savings["tokens_saved"]
            total_ms_saved += eff_savings["ms_saved"]
            total_usd_saved += eff_savings["usd_saved"]
            bucket["tokens_saved"] += eff_savings["tokens_saved"]
            bucket["ms_saved"] += eff_savings["ms_saved"]
            bucket["usd_saved"] += eff_savings["usd_saved"]
            raw_lat = (
                detail.get("latency_ms")
                if detail.get("latency_ms") is not None
                else (matched_receipt.get("latency_ms") if matched_receipt else None)
            )
            if raw_lat is not None:
                lat_val = max(0.0, _safe_float(raw_lat, 0.0))
                total_latency_ms += lat_val
                latency_samples += 1
            raw_cost = None
            for cost_key in ("token_cost", "cost_usd", "usd_cost"):
                if detail.get(cost_key) is not None:
                    raw_cost = detail.get(cost_key)
                    break
                if matched_receipt and matched_receipt.get(cost_key) is not None:
                    raw_cost = matched_receipt.get(cost_key)
                    break
            if raw_cost is not None:
                total_token_cost_usd += max(0.0, _safe_float(raw_cost, 0.0))
                cost_samples += 1
            else:
                raw_tok = (
                    detail.get("tokens_used")
                    if detail.get("tokens_used") is not None
                    else (matched_receipt.get("tokens_used") if matched_receipt else None)
                )
                if raw_tok is not None:
                    tok_used = max(0, _safe_int(raw_tok, 0))
                    total_token_cost_usd += (tok_used / 1000.0) * DEFAULT_USD_PER_1K_TOKENS
                    cost_samples += 1

    # Reconcile receipts that were not already represented in capability_ledger.jsonl
    for rec in receipts:
        mode = str(rec.get("execution_mode") or "live").strip().lower()
        if mode == "dry_run":
            continue
        if (
            "smartscript" in rec
            and not rec.get("skill_id")
            and not rec.get("execution_id")
            and "success" not in rec
        ):
            legacy_stub_rows_skipped += 1
            continue
        if str(rec.get("outcome") or "").strip().lower() == "noop":
            noop_rows_suppressed += 1
            continue
        if (
            str(rec.get("source") or "").strip() == "bus_retire"
            and str(rec.get("skill_id") or "").strip() == "retire-and-prune"
            and rec.get("success") is False
            and rec.get("retired_cids") == []
            and str(rec.get("outcome") or "").strip().lower() != "failed"
            and not rec.get("error")
        ):
            noop_rows_suppressed += 1
            continue
        skill_id = str(rec.get("skill_id") or rec.get("capability_id") or "").strip()
        if not skill_id:
            legacy_stub_rows_skipped += 1
            continue
        ex_id = str(rec.get("execution_id") or "").strip()
        rc_id = str(rec.get("receipt_id") or "").strip()
        success = rec.get("success") is True
        provenance = _normalize_provenance(rec.get("provenance"))

        for state in _receipt_states(rec):
            ex_key = (skill_id, ex_id) if ex_id else None
            rc_key = (skill_id, rc_id) if rc_id else None
            if (ex_key is not None and ex_key in seen_exec_ids[state]) or (
                rc_key is not None and rc_key in seen_receipt_ids[state]
            ):
                continue
            if ex_key is not None:
                seen_exec_ids[state].add(ex_key)
            if rc_key is not None:
                seen_receipt_ids[state].add(rc_key)

            bucket = _ensure_skill(skill_id)
            counts[state] += 1
            bucket[state] += 1
            if state in {"invoked", "executed"}:
                epistemic_counts[state] += 1
            if state == "executed":
                if success or _is_diagnostic_discovery(rec):
                    epistemic_counts["operational_ok"] += 1
                    bucket["operational_ok"] += 1
                if _is_diagnostic_discovery(rec) or rec.get("observed") is True:
                    epistemic_counts["observed"] += 1
                    bucket["observed"] += 1
            if state == "verified":
                epistemic_counts["verified_outcome"] += 1
                bucket["verified_outcome"] += 1
            if rec.get("experiential_eval") is True:
                epistemic_counts["experiential_eval"] += 1
                bucket["experiential_eval"] += 1

            if state in {"executed", "effective"} and provenance == PROVENANCE_LIVE:
                rec_gear = _infer_smartscript_gear(rec)
                rec_s2_ms = max(0.0, _safe_float(rec.get("s2_ms"), 0.0))
                rec_s2_flag = (
                    rec.get("s2_executed") is True
                    or rec_s2_ms > 0.0
                    or rec_gear == "S2"
                )
                if rec_s2_flag and rec.get("s2_executed") is not False and skill_id != "fractalpus.comms.envelope":
                    s2_dedup_id = ex_id or rc_id
                    s2_key = (skill_id, s2_dedup_id)
                    if not s2_dedup_id or s2_key not in seen_s2_exec_keys:
                        if s2_dedup_id:
                            seen_s2_exec_keys.add(s2_key)
                        s2_executed_count += 1
                        total_s2_ms += rec_s2_ms

            if state == "effective":
                eff_savings = _compute_savings(
                    rec,
                    success=success,
                    execution_mode=mode,
                    provenance=provenance,
                )
                effective_runs += 1
                if eff_savings.get("savings_basis") == "measured_baseline":
                    measured_runs += 1
                    bucket["measured_runs"] += 1
                    if eff_savings["tokens_saved"] > 0 or eff_savings["ms_saved"] > 0.0:
                        epistemic_counts["measured_benefit"] += 1
                        bucket["measured_benefit"] += 1
                else:
                    unmeasured_runs += 1
                    bucket["unmeasured_runs"] += 1
                total_tokens_saved += eff_savings["tokens_saved"]
                total_ms_saved += eff_savings["ms_saved"]
                total_usd_saved += eff_savings["usd_saved"]
                bucket["tokens_saved"] += eff_savings["tokens_saved"]
                bucket["ms_saved"] += eff_savings["ms_saved"]
                bucket["usd_saved"] += eff_savings["usd_saved"]
                if rec.get("latency_ms") is not None:
                    total_latency_ms += max(0.0, _safe_float(rec.get("latency_ms"), 0.0))
                    latency_samples += 1
                raw_cost = None
                for cost_key in ("token_cost", "cost_usd", "usd_cost"):
                    if rec.get(cost_key) is not None:
                        raw_cost = rec.get(cost_key)
                        break
                if raw_cost is not None:
                    total_token_cost_usd += max(0.0, _safe_float(raw_cost, 0.0))
                    cost_samples += 1
                elif rec.get("tokens_used") is not None:
                    tok_used = max(0, _safe_int(rec.get("tokens_used"), 0))
                    total_token_cost_usd += (tok_used / 1000.0) * DEFAULT_USD_PER_1K_TOKENS
                    cost_samples += 1

    available_ids = disk_available_ids | ledger_available_ids
    enabled_ids = (
        disk_enabled_ids | ledger_enabled_ids
    ) - disk_disabled_or_degraded_ids

    counts["available"] = len(available_ids) + anon_available
    counts["enabled"] = len(enabled_ids) + anon_enabled
    epistemic_counts["available"] = counts["available"]

    for sid in available_ids:
        _ensure_skill(sid)["available"] = 1
    for sid in enabled_ids:
        _ensure_skill(sid)["enabled"] = 1

    for bucket in per_skill.values():
        bucket["ms_saved"] = round(float(bucket["ms_saved"]), 2)
        bucket["usd_saved"] = round(float(bucket["usd_saved"]), 6)
        if bucket["measured_runs"] > 0 and bucket["unmeasured_runs"] == 0:
            bucket["savings_basis"] = "measured_baseline"
        elif bucket["measured_runs"] > 0:
            bucket["savings_basis"] = "mixed"
        elif bucket["tokens_saved"] > 0:
            bucket["savings_basis"] = "estimated"
        else:
            bucket["savings_basis"] = "unmeasured"

    if measured_runs > 0 and unmeasured_runs == 0:
        aggregate_savings_basis = "measured_baseline"
    elif measured_runs > 0:
        aggregate_savings_basis = "mixed"
    elif total_tokens_saved > 0:
        aggregate_savings_basis = "estimated"
    else:
        aggregate_savings_basis = "unmeasured"

    invoked_count = counts.get("invoked", 0)
    effective_count = counts.get("effective", 0)
    effectiveness_rate = (
        round(effective_count / invoked_count, 6) if invoked_count > 0 else 0.0
    )
    mean_latency_ms = (
        round(total_latency_ms / latency_samples, 2) if latency_samples > 0 else 0.0
    )
    mean_token_cost_usd = (
        round(total_token_cost_usd / cost_samples, 6) if cost_samples > 0 else 0.0
    )

    result: dict[str, Any] = {
        "counts": counts,
        "epistemic_counts": epistemic_counts,
        "savings": {
            "tokens_saved": total_tokens_saved,
            "ms_saved": round(total_ms_saved, 2),
            "usd_saved": round(total_usd_saved, 6),
            "effective_runs": effective_runs,
            "measured_runs": measured_runs,
            "unmeasured_runs": unmeasured_runs,
            "savings_basis": aggregate_savings_basis,
            "pricing_basis": SAVINGS_PRICING_BASIS,
        },
        "telemetry": {
            "total_latency_ms": round(total_latency_ms, 2),
            "mean_latency_ms": mean_latency_ms,
            "latency_samples": latency_samples,
            "total_token_cost_usd": round(total_token_cost_usd, 6),
            "mean_token_cost_usd": mean_token_cost_usd,
            "cost_samples": cost_samples,
            "effectiveness_rate": effectiveness_rate,
            "s2_executed": s2_executed_count,
            "s2_ms": round(total_s2_ms, 3),
        },
        "per_skill": per_skill,
        "quarantined_entries": quarantined_entries,
        "quarantined_reasons": quarantined_reasons,
        "legacy_stub_rows_skipped": legacy_stub_rows_skipped,
        "noop_rows_suppressed": noop_rows_suppressed,
        "plumbing_rows_coalesced": plumbing_rows_coalesced,
        "telemetry_verification": verify_ledger_telemetry(ledger_entries, receipts),
    }

    with _SUMMARY_CACHE_LOCK:
        if len(_SUMMARY_CACHE) >= _CACHE_MAX_ENTRIES:
            _SUMMARY_CACHE.clear()
        _SUMMARY_CACHE[cache_key] = copy.deepcopy(result)

    return result
