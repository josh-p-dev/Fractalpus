"""Fail-closed verifier for bus directory lease fencing invariants."""
from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from fractalpus.bus_cells.lease_failover_verifier import (
    QUORUM_UNAVAILABLE,
    SPLIT_BRAIN_DETECTED,
    STALE_LEADER_FENCED,
    FailoverVerificationResult,
    StaleWriteCheckResult,
    compute_failover_digest,
    verify_quorum_lease_failover,
    verify_stale_leader_write,
)

LEASE_FENCE_CONFLICT = "LEASE_FENCE_CONFLICT"

INACTIVE_STATUSES: frozenset[str] = frozenset({
    "retired",
    "closed",
    "completed",
    "cancelled",
    "failed",
    "done",
    "inactive",
    "expired",
})

__all__ = [
    "INACTIVE_STATUSES",
    "LEASE_FENCE_CONFLICT",
    "QUORUM_UNAVAILABLE",
    "SPLIT_BRAIN_DETECTED",
    "STALE_LEADER_FENCED",
    "FailoverVerificationResult",
    "LeaseVerificationResult",
    "StaleWriteCheckResult",
    "verify_bus_directory_entries",
    "verify_bus_directory_file",
    "verify_directory_lease_failover",
    "verify_directory_session_pool_failover",
    "verify_quorum_lease_failover",
    "verify_stale_leader_write",
]


@dataclass(frozen=True)
class LeaseVerificationResult:
    """Result of verifying bus directory lease fencing invariants."""

    ok: bool
    error_code: str
    violations: list[dict[str, Any]]
    verified_entries: list[dict[str, Any]]
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the verification result to a plain dictionary."""
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "violations": [dict(v) for v in self.violations],
            "verified_entries": [dict(e) for e in self.verified_entries],
            "verified_at_utc": self.verified_at_utc,
        }


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _make_violation(
    reason: str,
    *,
    role_key: str = "",
    index: int | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "code": LEASE_FENCE_CONFLICT,
        "reason": reason,
        "role_key": role_key,
        "index": index,
    }
    if detail:
        record.update(detail)
    return record


def _fail_result(violations: list[dict[str, Any]]) -> LeaseVerificationResult:
    return LeaseVerificationResult(
        ok=False,
        error_code=LEASE_FENCE_CONFLICT,
        violations=violations,
        verified_entries=[],
        verified_at_utc=_now_utc_iso(),
    )


def _is_valid_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _parse_utc_timestamp(value: Any) -> tuple[bool, str]:
    """Return (is_valid_utc, normalized_or_error_reason)."""
    if not isinstance(value, str):
        return False, "fenced_at_utc_not_string"
    raw = value.strip()
    if not raw:
        return False, "fenced_at_utc_empty"
    normalized = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return False, "fenced_at_utc_unparseable"
    if dt.tzinfo is None:
        return False, "fenced_at_utc_naive"
    offset = dt.utcoffset()
    if offset is None or offset != timedelta(0):
        return False, "fenced_at_utc_non_utc"
    return True, raw


def _extract_raw_entries(
    payload: Any,
) -> tuple[list[tuple[int, str | None, Any]] | None, list[dict[str, Any]]]:
    """Normalize accepted payload shapes into ``(index, fallback_role_key, raw_entry)`` items."""
    violations: list[dict[str, Any]] = []

    if isinstance(payload, (str, bytes, bytearray)) or payload is None:
        violations.append(_make_violation("malformed_payload_type", index=None))
        return None, violations

    if isinstance(payload, Sequence):
        return [(idx, None, item) for idx, item in enumerate(payload)], violations

    if isinstance(payload, Mapping):
        container: Any = payload
        container_name: str | None = None
        if "entries" in payload:
            container = payload["entries"]
            container_name = "entries"
        elif "conversations" in payload:
            container = payload["conversations"]
            container_name = "conversations"

        if container_name is not None:
            if isinstance(container, (str, bytes, bytearray)) or container is None:
                violations.append(
                    _make_violation(f"malformed_{container_name}_container", index=None)
                )
                return None, violations
            if isinstance(container, Sequence):
                return [(idx, None, item) for idx, item in enumerate(container)], violations
            if isinstance(container, Mapping):
                items: list[tuple[int, str | None, Any]] = []
                for idx, (k, v) in enumerate(container.items()):
                    items.append((idx, str(k), v))
                return items, violations
            violations.append(
                _make_violation(f"malformed_{container_name}_container", index=None)
            )
            return None, violations

        items = []
        for idx, (k, v) in enumerate(payload.items()):
            items.append((idx, str(k), v))
        return items, violations

    violations.append(_make_violation("malformed_payload_type", index=None))
    return None, violations


def verify_bus_directory_entries(
    entries: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    baseline_rotation_seq: Mapping[str, int] | None = None,
) -> LeaseVerificationResult:
    """Verify bus directory entries enforce exclusive, monotonic, UTC-fenced leases."""
    raw_items, struct_violations = _extract_raw_entries(entries)
    if raw_items is None:
        return _fail_result(struct_violations)

    violations: list[dict[str, Any]] = []
    if baseline_rotation_seq is not None and not isinstance(baseline_rotation_seq, Mapping):
        violations.append(_make_violation("invalid_baseline_rotation_seq_mapping", index=None))
        return _fail_result(violations)

    verified_entries: list[dict[str, Any]] = []
    highest_seen_seq: dict[str, int] = {}
    active_holders: dict[str, tuple[int, str]] = {}

    for idx, fallback_role_key, raw_entry in raw_items:
        entry_violations: list[dict[str, Any]] = []
        if not isinstance(raw_entry, Mapping):
            violations.append(
                _make_violation(
                    "entry_not_mapping",
                    role_key=fallback_role_key or "",
                    index=idx,
                )
            )
            continue

        entry = dict(raw_entry)
        if fallback_role_key is not None and "role_key" not in entry:
            entry["role_key"] = fallback_role_key

        # 1. role_key validation
        raw_role_key = entry.get("role_key")
        role_key_norm = ""
        role_key_valid = False
        if not isinstance(raw_role_key, str):
            entry_violations.append(
                _make_violation("role_key_invalid_type", role_key="", index=idx)
            )
        else:
            role_key_norm = raw_role_key.strip()
            if not role_key_norm:
                entry_violations.append(
                    _make_violation("role_key_empty", role_key="", index=idx)
                )
            else:
                role_key_valid = True
                entry["role_key"] = role_key_norm

        # Determine active/inactive status
        raw_status = entry.get("status")
        status_norm = str(raw_status if raw_status is not None else "active").strip().lower()
        if not status_norm:
            status_norm = "active"
        is_active = status_norm not in INACTIVE_STATUSES

        # 2. rotation_seq validation (monotonic non-negative int, strictly excluding bool)
        raw_seq = entry.get("rotation_seq")
        seq_val = -1
        if not _is_valid_non_negative_int(raw_seq):
            entry_violations.append(
                _make_violation(
                    "rotation_seq_invalid",
                    role_key=role_key_norm,
                    index=idx,
                )
            )
        else:
            seq_val = int(raw_seq)
            if role_key_valid:
                if baseline_rotation_seq is not None and role_key_norm in baseline_rotation_seq:
                    baseline_val = baseline_rotation_seq[role_key_norm]
                    if not _is_valid_non_negative_int(baseline_val):
                        entry_violations.append(
                            _make_violation(
                                "baseline_rotation_seq_invalid",
                                role_key=role_key_norm,
                                index=idx,
                            )
                        )
                    elif seq_val < baseline_val:
                        entry_violations.append(
                            _make_violation(
                                "rotation_seq_regression_vs_baseline",
                                role_key=role_key_norm,
                                index=idx,
                                detail={
                                    "rotation_seq": seq_val,
                                    "baseline_rotation_seq": baseline_val,
                                },
                            )
                        )

                prev_high = highest_seen_seq.get(role_key_norm)
                if prev_high is not None and seq_val < prev_high:
                    entry_violations.append(
                        _make_violation(
                            "rotation_seq_regression",
                            role_key=role_key_norm,
                            index=idx,
                            detail={
                                "rotation_seq": seq_val,
                                "previous_rotation_seq": prev_high,
                            },
                        )
                    )
                else:
                    highest_seen_seq[role_key_norm] = seq_val

        # 3. lease_cid validation (required non-empty trimmed str for active entries)
        raw_cid = entry.get("lease_cid")
        cid_norm = ""
        if is_active:
            if not isinstance(raw_cid, str):
                entry_violations.append(
                    _make_violation(
                        "lease_cid_invalid_type",
                        role_key=role_key_norm,
                        index=idx,
                    )
                )
            else:
                cid_norm = raw_cid.strip()
                if not cid_norm:
                    entry_violations.append(
                        _make_violation(
                            "lease_cid_empty",
                            role_key=role_key_norm,
                            index=idx,
                        )
                    )
                else:
                    entry["lease_cid"] = cid_norm
        elif isinstance(raw_cid, str):
            cid_norm = raw_cid.strip()
            entry["lease_cid"] = cid_norm

        # 4. Exclusive active holder invariant per role_key
        if is_active and role_key_valid:
            existing = active_holders.get(role_key_norm)
            if existing is not None:
                prev_idx, prev_cid = existing
                reason = (
                    "split_brain_active_holders"
                    if prev_cid != cid_norm
                    else "duplicate_active_holder"
                )
                entry_violations.append(
                    _make_violation(
                        reason,
                        role_key=role_key_norm,
                        index=idx,
                        detail={
                            "existing_index": prev_idx,
                            "existing_lease_cid": prev_cid,
                            "lease_cid": cid_norm,
                        },
                    )
                )
            else:
                active_holders[role_key_norm] = (idx, cid_norm)

        # 5. fenced_at_utc validation (strict ISO-8601 UTC timestamp)
        ts_ok, ts_info = _parse_utc_timestamp(entry.get("fenced_at_utc"))
        if not ts_ok:
            entry_violations.append(
                _make_violation(
                    ts_info,
                    role_key=role_key_norm,
                    index=idx,
                )
            )
        else:
            entry["fenced_at_utc"] = ts_info

        if entry_violations:
            violations.extend(entry_violations)
        else:
            verified_entries.append(entry)

    ok = len(violations) == 0
    return LeaseVerificationResult(
        ok=ok,
        error_code="" if ok else LEASE_FENCE_CONFLICT,
        violations=violations,
        verified_entries=verified_entries,
        verified_at_utc=_now_utc_iso(),
    )


def verify_bus_directory_file(
    path: str | pathlib.Path,
    *,
    baseline_rotation_seq: Mapping[str, int] | None = None,
) -> LeaseVerificationResult:
    """Read a JSON bus directory file and verify all lease fencing invariants."""
    target = pathlib.Path(path)
    try:
        raw_text = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return _fail_result([
            _make_violation(
                f"file_read_error:{type(exc).__name__}",
                detail={"path": str(target)},
            )
        ])

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return _fail_result([
            _make_violation(
                f"json_decode_error:{exc.msg}",
                detail={"path": str(target)},
            )
        ])

    return verify_bus_directory_entries(
        payload,
        baseline_rotation_seq=baseline_rotation_seq,
    )


def verify_directory_lease_failover(
    *,
    role_key: str,
    previous_leader_cid: str,
    previous_rotation_seq: int,
    candidate_leader_cid: str,
    voters: Sequence[str],
    votes_for_candidate: Sequence[Any] | None = None,
    quorum_required: int | None = None,
    simulated_crash_utc: str | None = None,
    signature_alg: str = "ml-dsa-65",
    pqc_strict: bool = True,
    test_stale_write: bool = True,
) -> FailoverVerificationResult:
    """Verify quorum failover and validate transitioned entries against directory rules."""
    failover = verify_quorum_lease_failover(
        role_key=role_key,
        previous_leader_cid=previous_leader_cid,
        previous_rotation_seq=previous_rotation_seq,
        candidate_leader_cid=candidate_leader_cid,
        voters=voters,
        votes_for_candidate=votes_for_candidate,
        quorum_required=quorum_required,
        simulated_crash_utc=simulated_crash_utc,
        signature_alg=signature_alg,
        pqc_strict=pqc_strict,
        test_stale_write=test_stale_write,
    )
    if not failover.ok:
        return failover

    dir_result = verify_bus_directory_entries(
        failover.directory_entries,
        baseline_rotation_seq={failover.role_key: failover.previous_rotation_seq},
    )
    if dir_result.ok:
        return failover

    split_reasons = {
        str(v.get("reason", ""))
        for v in dir_result.violations
    }
    err_code = (
        SPLIT_BRAIN_DETECTED
        if "split_brain_active_holders" in split_reasons
        else LEASE_FENCE_CONFLICT
    )
    verified_at = _now_utc_iso()
    digest = compute_failover_digest({
        "role_key": failover.role_key,
        "previous_leader_cid": failover.previous_leader_cid,
        "previous_rotation_seq": failover.previous_rotation_seq,
        "new_leader_cid": failover.previous_leader_cid,
        "new_rotation_seq": failover.previous_rotation_seq,
        "error_code": err_code,
        "transition_utc": verified_at,
    })
    return FailoverVerificationResult(
        ok=False,
        error_code=err_code,
        reason="directory_lease_invariant_failed",
        role_key=failover.role_key,
        previous_leader_cid=failover.previous_leader_cid,
        previous_rotation_seq=failover.previous_rotation_seq,
        new_leader_cid=failover.previous_leader_cid,
        new_rotation_seq=failover.previous_rotation_seq,
        quorum_votes=failover.quorum_votes,
        quorum_required=failover.quorum_required,
        split_brain_windows=1 if err_code == SPLIT_BRAIN_DETECTED else failover.split_brain_windows,
        stale_write_blocked=failover.stale_write_blocked,
        stale_write_result=failover.stale_write_result,
        directory_entries=[dict(e) for e in failover.directory_entries],
        digest_sha384=digest,
        verified_at_utc=verified_at,
        violations=[*failover.violations, *dir_result.violations],
    )


def verify_directory_session_pool_failover(
    snapshots: Sequence[Sequence[Mapping[str, Any]]],
    *,
    pool_id: str = "default-pool",
    messages: Sequence[str] | None = None,
    quorum_required: int | None = None,
    baseline_rotation_seq: Mapping[str, int] | None = None,
    verified_at_utc: str | None = None,
) -> Any:
    """Delegate to ``directory_pool_failover_verifier.verify_session_pool_failover``.

    Uses a deferred import to avoid circular import errors regardless of module
    import order.
    """
    from fractalpus.bus_cells.directory_pool_failover_verifier import (
        verify_session_pool_failover,
    )

    return verify_session_pool_failover(
        snapshots,
        pool_id=pool_id,
        messages=messages,
        quorum_required=quorum_required,
        baseline_rotation_seq=baseline_rotation_seq,
        verified_at_utc=verified_at_utc,
    )
