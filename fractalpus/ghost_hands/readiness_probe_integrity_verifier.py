"""Deterministic hardware-capability and honesty verifier for Ghost Hands readiness probes.

Audits ``WindowsReadinessSnapshot``, ``CreativeSeatReadiness``, and recovery
plans produced by :mod:`fractalpus.ghost_hands.readiness_probe` for:

- missing-probe masking and silent fallback masking (for example, claiming
  ``live_verified`` when ``cpu_load_source == "fallback.unavailable"``),
- contradictory ``gh_cli_available`` / ``gh_cli_path`` and native guard fields,
- masked ``timed_out`` / ``error`` flags and stale or future timestamps,
- seat-to-snapshot Honesty-Ladder contradictions,
- malformed or incomplete recovery plans, and
- honest hardware/perception dependency reporting aligned with Canon Law 1.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.ghost_hands.readiness_probe import (
    HONESTY_LADDER_STATES,
    CreativeSeatReadiness,
    WindowsReadinessSnapshot,
    evaluate_creative_seat_readiness,
    validate_readiness_snapshot,
)

__all__ = [
    "HONEST_CPU_LOAD_SOURCES",
    "SCHEMA_VERSION",
    "ReadinessIntegrityFinding",
    "ReadinessIntegrityReceipt",
    "verify_readiness_probe_integrity",
    "verify_recovery_plan_integrity",
    "verify_seat_readiness_integrity",
    "verify_snapshot_honesty",
]

SCHEMA_VERSION: str = "hk2.readiness_integrity.v1"

HONEST_CPU_LOAD_SOURCES: tuple[str, ...] = (
    "os.getloadavg",
    "windows.GetSystemTimes",
)

FALLBACK_CPU_LOAD_SOURCE: str = "fallback.unavailable"

_REQUIRED_PLAN_KEYS: tuple[str, ...] = (
    "total_seats",
    "all_live_verified",
    "state_counts",
    "actions_by_seat",
    "recovery_queue",
)

_STATE_RANK: dict[str, int] = {
    "live_verified": 0,
    "degraded": 1,
    "unverified": 2,
    "unavailable": 3,
}


@dataclass(frozen=True)
class ReadinessIntegrityFinding:
    """Single deterministic finding emitted during readiness-probe verification."""

    code: str
    severity: str
    subject: str
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this finding."""
        return {
            "code": self.code,
            "severity": self.severity,
            "subject": self.subject,
            "message": self.message,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class ReadinessIntegrityReceipt:
    """Structured Honesty-Ladder receipt for readiness-probe integrity checks."""

    ok: bool
    status: str
    schema_version: str
    checked_at: str
    verification_mode: str
    honesty_state: str
    hardware_capabilities: dict[str, Any]
    findings: tuple[ReadinessIntegrityFinding, ...]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary receipt."""
        return {
            "ok": self.ok,
            "status": self.status,
            "schema_version": self.schema_version,
            "checked_at": self.checked_at,
            "verification_mode": self.verification_mode,
            "honesty_state": self.honesty_state,
            "hardware_capabilities": dict(self.hardware_capabilities),
            "findings": [f.to_dict() for f in self.findings],
            "summary": dict(self.summary),
        }


def _snapshot_to_mapping(
    snapshot: WindowsReadinessSnapshot | Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    if snapshot is None:
        return None
    if isinstance(snapshot, WindowsReadinessSnapshot):
        return snapshot.to_dict()
    if isinstance(snapshot, Mapping):
        return snapshot
    return None


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _extract_hardware_capabilities(
    snapshot: WindowsReadinessSnapshot | Mapping[str, Any] | None,
) -> dict[str, Any]:
    data = _snapshot_to_mapping(snapshot)
    if data is None or not data:
        return {
            "snapshot_present": False,
            "platform": None,
            "cpu_count": None,
            "cpu_load_source": None,
            "cpu_load_real": False,
            "cpu_load_fallback": False,
            "gh_cli_available": False,
            "gh_cli_path_present": False,
            "orchestrator_exportable": False,
            "yield_gate_ready": False,
            "focus_guard_ready": False,
            "timed_out": False,
            "error_present": False,
            "canon_law_1_hardware_input_only": True,
        }

    load_source = data.get("cpu_load_source")
    load_source_str = load_source.strip() if isinstance(load_source, str) else None
    gh_path = data.get("gh_cli_path")
    error_val = data.get("error")

    return {
        "snapshot_present": True,
        "platform": data.get("platform") if isinstance(data.get("platform"), str) else None,
        "cpu_count": data.get("cpu_count") if _is_strict_int(data.get("cpu_count")) else None,
        "cpu_load_source": load_source_str,
        "cpu_load_real": load_source_str in HONEST_CPU_LOAD_SOURCES,
        "cpu_load_fallback": load_source_str == FALLBACK_CPU_LOAD_SOURCE,
        "gh_cli_available": data.get("gh_cli_available") is True,
        "gh_cli_path_present": _is_non_empty_str(gh_path),
        "orchestrator_exportable": data.get("orchestrator_exportable") is True,
        "yield_gate_ready": data.get("yield_gate_ready") is True,
        "focus_guard_ready": data.get("focus_guard_ready") is True,
        "timed_out": data.get("timed_out") is True,
        "error_present": _is_non_empty_str(error_val),
        "canon_law_1_hardware_input_only": True,
    }


def _derive_snapshot_honesty_state(
    snapshot: WindowsReadinessSnapshot | Mapping[str, Any] | None,
    *,
    now_ns: int | None = None,
    max_age_ns: int | None = None,
) -> str:
    if snapshot is None:
        return "unverified"
    validation = validate_readiness_snapshot(snapshot, now_ns=now_ns, max_age_ns=max_age_ns)
    if not validation.ok:
        return "unavailable"
    data = _snapshot_to_mapping(snapshot)
    if data is None:
        return "unavailable"

    if data.get("orchestrator_exportable") is False:
        return "unavailable"
    if (
        data.get("gh_cli_available") is False
        or data.get("yield_gate_ready") is False
        or data.get("focus_guard_ready") is False
    ):
        return "degraded"
    if data.get("cpu_load_source") == FALLBACK_CPU_LOAD_SOURCE:
        return "unverified"
    return "live_verified"


def verify_snapshot_honesty(
    snapshot: WindowsReadinessSnapshot | Mapping[str, Any] | None,
    *,
    now_ns: int | None = None,
    max_age_ns: int | None = None,
    claimed_state: str | None = None,
    subject: str = "snapshot",
) -> tuple[ReadinessIntegrityFinding, ...]:
    """Audit a readiness snapshot for missing-probe and silent-fallback masking."""
    findings: list[ReadinessIntegrityFinding] = []

    if snapshot is None:
        findings.append(
            ReadinessIntegrityFinding(
                code="missing_snapshot",
                severity="error",
                subject=subject,
                message="Readiness snapshot is missing (None).",
            )
        )
        if claimed_state == "live_verified":
            findings.append(
                ReadinessIntegrityFinding(
                    code="fake_live_verified_missing_snapshot",
                    severity="error",
                    subject=subject,
                    message="Claimed live_verified with no underlying readiness snapshot.",
                    evidence={"claimed_state": claimed_state},
                )
            )
        return tuple(findings)

    if not isinstance(snapshot, (WindowsReadinessSnapshot, Mapping)):
        findings.append(
            ReadinessIntegrityFinding(
                code="invalid_snapshot_type",
                severity="error",
                subject=subject,
                message=f"Expected WindowsReadinessSnapshot or Mapping, got {type(snapshot).__name__}.",
            )
        )
        return tuple(findings)

    validation = validate_readiness_snapshot(snapshot, now_ns=now_ns, max_age_ns=max_age_ns)
    if not validation.ok:
        for reason in validation.reasons:
            findings.append(
                ReadinessIntegrityFinding(
                    code=f"snapshot_validation_{reason}",
                    severity="error",
                    subject=subject,
                    message=f"Snapshot failed fail-closed validation: {reason}.",
                    evidence={"reason": reason},
                )
            )

    data = _snapshot_to_mapping(snapshot)
    if data is None or not data:
        return tuple(findings)

    # Contradictory gh_cli_available / gh_cli_path states.
    gh_available = data.get("gh_cli_available")
    gh_path = data.get("gh_cli_path")
    if gh_available is False and _is_non_empty_str(gh_path):
        findings.append(
            ReadinessIntegrityFinding(
                code="contradictory_gh_cli_state",
                severity="error",
                subject=subject,
                message="gh_cli_available is False while a non-empty gh_cli_path is present.",
                evidence={"gh_cli_available": gh_available, "gh_cli_path_present": True},
            )
        )
    elif gh_available is False:
        findings.append(
            ReadinessIntegrityFinding(
                code="gh_cli_unavailable",
                severity="warning",
                subject=subject,
                message="gh CLI dependency is unavailable.",
                evidence={"gh_cli_available": False},
            )
        )

    # Detect fallback CPU load source masking.
    load_source = data.get("cpu_load_source")
    if isinstance(load_source, str):
        clean_source = load_source.strip()
        if clean_source == FALLBACK_CPU_LOAD_SOURCE:
            findings.append(
                ReadinessIntegrityFinding(
                    code="cpu_load_fallback_source",
                    severity="warning",
                    subject=subject,
                    message="CPU load probe used fallback.unavailable; host load is unverified.",
                    evidence={"cpu_load_source": clean_source},
                )
            )
        elif clean_source and clean_source not in HONEST_CPU_LOAD_SOURCES:
            findings.append(
                ReadinessIntegrityFinding(
                    code="cpu_load_unknown_source",
                    severity="warning",
                    subject=subject,
                    message=f"Unrecognized cpu_load_source '{clean_source}'.",
                    evidence={"cpu_load_source": clean_source},
                )
            )

    # Flag explicit CPU load non-finite/negative edge cases even when dict is malformed.
    cpu_load = data.get("cpu_load_1m")
    if (
        isinstance(cpu_load, (int, float))
        and not isinstance(cpu_load, bool)
        and math.isfinite(float(cpu_load))
        and load_source == FALLBACK_CPU_LOAD_SOURCE
        and float(cpu_load) != 0.0
    ):
        findings.append(
            ReadinessIntegrityFinding(
                code="cpu_load_fallback_nonzero_value",
                severity="error",
                subject=subject,
                message="Non-zero cpu_load_1m reported alongside fallback.unavailable source.",
                evidence={"cpu_load_1m": float(cpu_load), "cpu_load_source": load_source},
            )
        )

    # Require explicit honesty for missing optional guard keys (missing-probe masking).
    for guard_key in ("yield_gate_ready", "focus_guard_ready"):
        if guard_key not in data:
            findings.append(
                ReadinessIntegrityFinding(
                    code=f"missing_{guard_key}_probe",
                    severity="warning",
                    subject=subject,
                    message=f"Snapshot omits '{guard_key}'; guard readiness is unprobed.",
                    evidence={"field": guard_key},
                )
            )
        elif data.get(guard_key) is False:
            findings.append(
                ReadinessIntegrityFinding(
                    code=f"{guard_key}_false",
                    severity="warning",
                    subject=subject,
                    message=f"Required guard probe '{guard_key}' reported False.",
                    evidence={guard_key: False},
                )
            )

    if data.get("orchestrator_exportable") is False:
        findings.append(
            ReadinessIntegrityFinding(
                code="orchestrator_unavailable",
                severity="error",
                subject=subject,
                message="Ghost Hands orchestrator is not exportable.",
                evidence={"orchestrator_exportable": False},
            )
        )

    if "timed_out" not in data:
        findings.append(
            ReadinessIntegrityFinding(
                code="missing_timed_out_field",
                severity="warning",
                subject=subject,
                message="Snapshot omits explicit 'timed_out' status field.",
            )
        )

    if "error" not in data:
        findings.append(
            ReadinessIntegrityFinding(
                code="missing_error_field",
                severity="warning",
                subject=subject,
                message="Snapshot omits explicit 'error' status field.",
            )
        )

    # Cross-check caller-claimed state against derived honest state.
    if claimed_state is not None:
        if claimed_state not in HONESTY_LADDER_STATES:
            findings.append(
                ReadinessIntegrityFinding(
                    code="invalid_claimed_state",
                    severity="error",
                    subject=subject,
                    message=f"Claimed state '{claimed_state}' is not in HONESTY_LADDER_STATES.",
                    evidence={"claimed_state": claimed_state},
                )
            )
        else:
            derived = _derive_snapshot_honesty_state(
                snapshot, now_ns=now_ns, max_age_ns=max_age_ns
            )
            if claimed_state == "live_verified" and derived != "live_verified":
                findings.append(
                    ReadinessIntegrityFinding(
                        code="fake_live_verified_claim",
                        severity="error",
                        subject=subject,
                        message=(
                            f"Snapshot claims 'live_verified', but honest derived state is '{derived}'."
                        ),
                        evidence={"claimed_state": claimed_state, "derived_state": derived},
                    )
                )
            elif _STATE_RANK[claimed_state] < _STATE_RANK[derived]:
                findings.append(
                    ReadinessIntegrityFinding(
                        code="overstated_readiness_state",
                        severity="error",
                        subject=subject,
                        message=(
                            f"Claimed state '{claimed_state}' overstates derived state '{derived}'."
                        ),
                        evidence={"claimed_state": claimed_state, "derived_state": derived},
                    )
                )

    return tuple(findings)


def verify_seat_readiness_integrity(
    seat: CreativeSeatReadiness,
    snapshot: WindowsReadinessSnapshot | Mapping[str, Any] | None,
    *,
    window_alive: bool | None = None,
    lease_active: bool | None = None,
    now_ns: int | None = None,
    max_age_ns: int | None = None,
) -> tuple[ReadinessIntegrityFinding, ...]:
    """Verify a ``CreativeSeatReadiness`` agrees honestly with its underlying snapshot."""
    findings: list[ReadinessIntegrityFinding] = []
    if not isinstance(seat, CreativeSeatReadiness):
        return (
            ReadinessIntegrityFinding(
                code="invalid_seat_type",
                severity="error",
                subject="seat",
                message=f"Expected CreativeSeatReadiness, got {type(seat).__name__}.",
            ),
        )

    subject = f"seat:{seat.seat_id}"

    if not _is_non_empty_str(seat.seat_id):
        findings.append(
            ReadinessIntegrityFinding(
                code="invalid_seat_id",
                severity="error",
                subject=subject,
                message="seat_id must be a non-empty string.",
            )
        )

    if seat.state not in HONESTY_LADDER_STATES:
        findings.append(
            ReadinessIntegrityFinding(
                code="invalid_seat_state",
                severity="error",
                subject=subject,
                message=f"Seat state '{seat.state}' is not in HONESTY_LADDER_STATES.",
                evidence={"state": seat.state},
            )
        )

    expected_live_flag = seat.state == "live_verified"
    if seat.live_verified != expected_live_flag:
        findings.append(
            ReadinessIntegrityFinding(
                code="seat_live_verified_mismatch",
                severity="error",
                subject=subject,
                message=(
                    f"Seat live_verified={seat.live_verified} contradicts state='{seat.state}'."
                ),
                evidence={"state": seat.state, "live_verified": seat.live_verified},
            )
        )

    if seat.state != "live_verified":
        if not seat.reasons or any(not _is_non_empty_str(r) for r in seat.reasons):
            findings.append(
                ReadinessIntegrityFinding(
                    code="missing_non_live_reasons",
                    severity="error",
                    subject=subject,
                    message="Non-live_verified seat must report non-empty reasons.",
                    evidence={"state": seat.state, "reasons": list(seat.reasons)},
                )
            )
        if not seat.recovery_actions or any(
            not _is_non_empty_str(a) for a in seat.recovery_actions
        ):
            findings.append(
                ReadinessIntegrityFinding(
                    code="missing_recovery_actions",
                    severity="error",
                    subject=subject,
                    message="Non-live_verified seat must include non-empty recovery_actions.",
                    evidence={
                        "state": seat.state,
                        "recovery_actions": list(seat.recovery_actions),
                    },
                )
            )
    elif seat.reasons:
        findings.append(
            ReadinessIntegrityFinding(
                code="live_verified_with_failure_reasons",
                severity="error",
                subject=subject,
                message="Seat marked live_verified must not carry unresolved reasons.",
                evidence={"reasons": list(seat.reasons)},
            )
        )

    # Check timestamp validity / freshness separately if provided.
    ts_validation = None
    if snapshot is not None and isinstance(snapshot, (WindowsReadinessSnapshot, Mapping)):
        ts_validation = validate_readiness_snapshot(
            snapshot, now_ns=now_ns, max_age_ns=max_age_ns
        )
        if not ts_validation.ok and seat.live_verified:
            findings.append(
                ReadinessIntegrityFinding(
                    code="seat_live_verified_on_invalid_snapshot",
                    severity="error",
                    subject=subject,
                    message="Seat claims live_verified on a snapshot that failed validation.",
                    evidence={"validation_reasons": list(ts_validation.reasons)},
                )
            )

    expected = evaluate_creative_seat_readiness(
        seat.seat_id if _is_non_empty_str(seat.seat_id) else "unknown",
        snapshot,
        window_alive=window_alive,
        lease_active=lease_active,
    )

    # If timestamp freshness failed, expected state must be unavailable.
    expected_state = expected.state
    expected_reasons = set(expected.reasons)
    if ts_validation is not None and not ts_validation.ok:
        expected_state = "unavailable"
        expected_reasons.update(ts_validation.reasons)

    if seat.state != expected_state:
        is_overstated = (
            seat.state in HONESTY_LADDER_STATES
            and _STATE_RANK[seat.state] < _STATE_RANK[expected_state]
        )
        code = (
            "seat_overstates_snapshot_state"
            if is_overstated
            else "seat_state_contradicts_snapshot"
        )
        findings.append(
            ReadinessIntegrityFinding(
                code=code,
                severity="error",
                subject=subject,
                message=(
                    f"Seat state '{seat.state}' contradicts expected honest state "
                    f"'{expected_state}'."
                ),
                evidence={
                    "seat_state": seat.state,
                    "expected_state": expected_state,
                    "expected_reasons": sorted(expected_reasons),
                },
            )
        )

    if expected_reasons and not expected_reasons.issubset(set(seat.reasons)):
        missing = sorted(expected_reasons.difference(set(seat.reasons)))
        findings.append(
            ReadinessIntegrityFinding(
                code="seat_missing_expected_reasons",
                severity="error",
                subject=subject,
                message="Seat omits expected reasons derived from the snapshot/lifecycle.",
                evidence={"missing_reasons": missing},
            )
        )

    return tuple(findings)


def verify_recovery_plan_integrity(
    plan: Mapping[str, Any],
    seats: Sequence[CreativeSeatReadiness],
) -> tuple[ReadinessIntegrityFinding, ...]:
    """Verify a recovery plan matches the exact seat readiness records."""
    findings: list[ReadinessIntegrityFinding] = []
    if not isinstance(plan, Mapping):
        return (
            ReadinessIntegrityFinding(
                code="invalid_recovery_plan_type",
                severity="error",
                subject="recovery_plan",
                message=f"Expected Mapping recovery plan, got {type(plan).__name__}.",
            ),
        )

    for key in _REQUIRED_PLAN_KEYS:
        if key not in plan:
            findings.append(
                ReadinessIntegrityFinding(
                    code="missing_recovery_plan_key",
                    severity="error",
                    subject="recovery_plan",
                    message=f"Recovery plan is missing required key '{key}'.",
                    evidence={"key": key},
                )
            )

    if any(k not in plan for k in _REQUIRED_PLAN_KEYS):
        return tuple(findings)

    expected_total = len(seats)
    if not _is_strict_int(plan["total_seats"]) or plan["total_seats"] != expected_total:
        findings.append(
            ReadinessIntegrityFinding(
                code="recovery_plan_total_mismatch",
                severity="error",
                subject="recovery_plan",
                message=(
                    f"total_seats={plan['total_seats']!r} does not match {expected_total} seat(s)."
                ),
                evidence={"reported": plan["total_seats"], "expected": expected_total},
            )
        )

    expected_all_live = expected_total > 0 and all(s.live_verified for s in seats)
    if plan["all_live_verified"] is not expected_all_live:
        findings.append(
            ReadinessIntegrityFinding(
                code="recovery_plan_all_live_mismatch",
                severity="error",
                subject="recovery_plan",
                message=(
                    f"all_live_verified={plan['all_live_verified']!r} contradicts "
                    f"expected {expected_all_live!r}."
                ),
                evidence={
                    "reported": plan["all_live_verified"],
                    "expected": expected_all_live,
                },
            )
        )

    expected_counts: dict[str, int] = dict.fromkeys(HONESTY_LADDER_STATES, 0)
    for seat in seats:
        expected_counts[seat.state] = expected_counts.get(seat.state, 0) + 1

    state_counts = plan["state_counts"]
    if not isinstance(state_counts, Mapping) or dict(state_counts) != expected_counts:
        findings.append(
            ReadinessIntegrityFinding(
                code="recovery_plan_state_counts_mismatch",
                severity="error",
                subject="recovery_plan",
                message="state_counts does not match actual seat Honesty-Ladder counts.",
                evidence={
                    "reported": dict(state_counts) if isinstance(state_counts, Mapping) else state_counts,
                    "expected": expected_counts,
                },
            )
        )

    expected_actions = {s.seat_id: list(s.recovery_actions) for s in seats}
    actions_by_seat = plan["actions_by_seat"]
    if not isinstance(actions_by_seat, Mapping) or dict(actions_by_seat) != expected_actions:
        findings.append(
            ReadinessIntegrityFinding(
                code="recovery_plan_actions_mismatch",
                severity="error",
                subject="recovery_plan",
                message="actions_by_seat does not match seat recovery_actions.",
            )
        )

    recovery_queue = plan["recovery_queue"]
    if not isinstance(recovery_queue, list):
        findings.append(
            ReadinessIntegrityFinding(
                code="invalid_recovery_queue_type",
                severity="error",
                subject="recovery_plan",
                message="recovery_queue must be a list.",
            )
        )
        return tuple(findings)

    expected_queue_ids = [s.seat_id for s in seats if not s.live_verified]
    reported_queue_ids = [
        item.get("seat_id") for item in recovery_queue if isinstance(item, Mapping)
    ]
    if reported_queue_ids != expected_queue_ids:
        findings.append(
            ReadinessIntegrityFinding(
                code="recovery_queue_seat_mismatch",
                severity="error",
                subject="recovery_plan",
                message="recovery_queue does not match the non-live_verified seat list.",
                evidence={"reported": reported_queue_ids, "expected": expected_queue_ids},
            )
        )

    seat_by_id = {s.seat_id: s for s in seats}
    for item in recovery_queue:
        if not isinstance(item, Mapping):
            findings.append(
                ReadinessIntegrityFinding(
                    code="invalid_recovery_queue_entry",
                    severity="error",
                    subject="recovery_plan",
                    message="Every recovery_queue entry must be a mapping.",
                )
            )
            continue
        item_seat_id = item.get("seat_id")
        if item_seat_id in seat_by_id:
            seat = seat_by_id[item_seat_id]
            if item.get("state") != seat.state:
                findings.append(
                    ReadinessIntegrityFinding(
                        code="recovery_queue_state_mismatch",
                        severity="error",
                        subject=f"seat:{item_seat_id}",
                        message=(
                            f"recovery_queue state '{item.get('state')}' != seat state '{seat.state}'."
                        ),
                    )
                )
            if not item.get("reasons"):
                findings.append(
                    ReadinessIntegrityFinding(
                        code="recovery_queue_missing_reasons",
                        severity="error",
                        subject=f"seat:{item_seat_id}",
                        message="recovery_queue entry is missing reasons.",
                    )
                )
            if not item.get("actions"):
                findings.append(
                    ReadinessIntegrityFinding(
                        code="recovery_queue_missing_actions",
                        severity="error",
                        subject=f"seat:{item_seat_id}",
                        message="recovery_queue entry is missing recovery actions.",
                    )
                )

    return tuple(findings)


def verify_readiness_probe_integrity(
    snapshot: WindowsReadinessSnapshot | Mapping[str, Any] | None,
    *,
    seats: Sequence[CreativeSeatReadiness] = (),
    recovery_plan: Mapping[str, Any] | None = None,
    window_alive: bool | None = None,
    lease_active: bool | None = None,
    now_ns: int | None = None,
    max_age_ns: int | None = None,
    claimed_state: str | None = None,
    verification_mode: str = "deterministic",
) -> ReadinessIntegrityReceipt:
    """Run full readiness-probe integrity verification and return a structured receipt."""
    all_findings: list[ReadinessIntegrityFinding] = []
    all_findings.extend(
        verify_snapshot_honesty(
            snapshot,
            now_ns=now_ns,
            max_age_ns=max_age_ns,
            claimed_state=claimed_state,
        )
    )

    for seat in seats:
        all_findings.extend(
            verify_seat_readiness_integrity(
                seat,
                snapshot,
                window_alive=window_alive,
                lease_active=lease_active,
                now_ns=now_ns,
                max_age_ns=max_age_ns,
            )
        )

    if recovery_plan is not None:
        all_findings.extend(verify_recovery_plan_integrity(recovery_plan, seats))

    error_count = sum(1 for f in all_findings if f.severity == "error")
    warning_count = sum(1 for f in all_findings if f.severity == "warning")
    honesty_state = _derive_snapshot_honesty_state(
        snapshot, now_ns=now_ns, max_age_ns=max_age_ns
    )
    ok = error_count == 0
    status = "pass" if ok else "fail"

    return ReadinessIntegrityReceipt(
        ok=ok,
        status=status,
        schema_version=SCHEMA_VERSION,
        checked_at=datetime.now(timezone.utc).isoformat(),
        verification_mode=verification_mode,
        honesty_state=honesty_state,
        hardware_capabilities=_extract_hardware_capabilities(snapshot),
        findings=tuple(all_findings),
        summary={
            "total_findings": len(all_findings),
            "error_count": error_count,
            "warning_count": warning_count,
            "seats_checked": len(seats),
            "recovery_plan_checked": recovery_plan is not None,
        },
    )
