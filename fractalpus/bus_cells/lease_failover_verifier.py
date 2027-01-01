"""Distributed bus quorum lease failover and split-brain recovery verifier.

Pure Python 3.10+ stdlib only (uses ``datetime.timezone.utc``, never ``UTC``).
PQC-first algorithm enforcement (FIPS 204/205) and CNSA 2.0 SHA-384 digesting.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

STALE_LEADER_FENCED = "STALE_LEADER_FENCED"
QUORUM_UNAVAILABLE = "QUORUM_UNAVAILABLE"
SPLIT_BRAIN_DETECTED = "SPLIT_BRAIN_DETECTED"
LEASE_FAILOVER_OK = "LEASE_FAILOVER_OK"
PQC_LEGACY_ALG_REJECTED = "PQC_LEGACY_ALG_REJECTED"

SUPPORTED_PQC_ALGORITHMS: frozenset[str] = frozenset({
    "ml-dsa-65",
    "ml-dsa-87",
    "slh-dsa-sha2-128s",
    "slh-dsa-sha2-256f",
    "slh-dsa-shake-256f",
})

LEGACY_DISALLOWED_ALGORITHMS: frozenset[str] = frozenset({
    "ed25519",
    "ed448",
    "rsa",
    "ecdsa",
    "dsa",
    "x25519",
    "hmac-sha1",
    "hmac-md5",
})

_INACTIVE_STATUSES: frozenset[str] = frozenset({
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
    "LEASE_FAILOVER_OK",
    "LEGACY_DISALLOWED_ALGORITHMS",
    "PQC_LEGACY_ALG_REJECTED",
    "QUORUM_UNAVAILABLE",
    "SPLIT_BRAIN_DETECTED",
    "STALE_LEADER_FENCED",
    "SUPPORTED_PQC_ALGORITHMS",
    "FailoverNodeVote",
    "FailoverVerificationResult",
    "QuorumVote",
    "StaleWriteCheckResult",
    "compute_failover_digest",
    "simulate_coordinator_crash_failover",
    "verify_quorum_lease_failover",
    "verify_stale_leader_write",
]


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_valid_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_valid_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _normalize_non_empty_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    norm = value.strip()
    return norm if norm else None


def _parse_utc_timestamp(value: Any) -> tuple[bool, str]:
    """Return ``(is_valid_utc, normalized_or_error_reason)``."""
    if not isinstance(value, str):
        return False, "timestamp_not_string"
    raw = value.strip()
    if not raw:
        return False, "timestamp_empty"
    normalized = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return False, "timestamp_unparseable"
    if dt.tzinfo is None:
        return False, "timestamp_naive"
    offset = dt.utcoffset()
    if offset is None or offset != timedelta(0):
        return False, "timestamp_non_utc"
    return True, raw


def _validate_signature_alg(signature_alg: Any, *, pqc_strict: bool) -> tuple[bool, str, str]:
    """Validate signature algorithm.

    Returns ``(ok, normalized_alg, error_reason)``.
    """
    alg_norm = _normalize_non_empty_str(signature_alg)
    if alg_norm is None:
        return False, "", "signature_alg_invalid"
    alg_lower = alg_norm.lower()
    if pqc_strict:
        if alg_lower in LEGACY_DISALLOWED_ALGORITHMS:
            return False, alg_lower, f"legacy_algorithm_rejected:{alg_lower}"
        if alg_lower not in SUPPORTED_PQC_ALGORITHMS:
            return False, alg_lower, f"unsupported_pqc_algorithm:{alg_lower}"
    return True, alg_lower, ""


def _make_violation(
    code: str,
    reason: str,
    *,
    role_key: str = "",
    detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "code": code,
        "reason": reason,
        "role_key": role_key,
    }
    if detail:
        record.update(dict(detail))
    return record


def _count_split_brain_windows(entries: Sequence[Mapping[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
    """Count overlapping active holders per ``role_key`` across directory entries."""
    active_by_role: dict[str, list[dict[str, Any]]] = {}
    violations: list[dict[str, Any]] = []
    windows = 0

    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        role_key = _normalize_non_empty_str(entry.get("role_key")) or ""
        raw_status = entry.get("status")
        status_norm = str(raw_status if raw_status is not None else "active").strip().lower()
        if not status_norm:
            status_norm = "active"
        if status_norm in _INACTIVE_STATUSES:
            continue
        holders = active_by_role.setdefault(role_key, [])
        if holders:
            windows += 1
            prev = holders[0]
            violations.append(
                _make_violation(
                    SPLIT_BRAIN_DETECTED,
                    "overlapping_active_leaders",
                    role_key=role_key,
                    detail={
                        "existing_lease_cid": prev.get("lease_cid"),
                        "existing_rotation_seq": prev.get("rotation_seq"),
                        "conflicting_lease_cid": entry.get("lease_cid"),
                        "conflicting_rotation_seq": entry.get("rotation_seq"),
                    },
                )
            )
        holders.append(dict(entry))

    return windows, violations


@dataclass(frozen=True)
class FailoverNodeVote:
    """Single voter attestation in a quorum lease failover election."""

    voter_id: str
    voted_for_cid: str
    signature_alg: str = "ml-dsa-65"
    rotation_seq: int = 0
    voted_at_utc: str = ""
    approved: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Serialize the vote to a plain dictionary copy."""
        return {
            "voter_id": self.voter_id,
            "voted_for_cid": self.voted_for_cid,
            "signature_alg": self.signature_alg,
            "rotation_seq": self.rotation_seq,
            "voted_at_utc": self.voted_at_utc,
            "approved": self.approved,
        }


QuorumVote = FailoverNodeVote


@dataclass(frozen=True)
class StaleWriteCheckResult:
    """Result of verifying whether a leader write is fenced or authorized."""

    ok: bool
    error_code: str
    reason: str
    attempted_rotation_seq: int
    active_rotation_seq: int
    attempted_cid: str
    active_cid: str
    checked_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the stale-write check result to a plain dictionary copy."""
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "reason": self.reason,
            "attempted_rotation_seq": self.attempted_rotation_seq,
            "active_rotation_seq": self.active_rotation_seq,
            "attempted_cid": self.attempted_cid,
            "active_cid": self.active_cid,
            "checked_at_utc": self.checked_at_utc,
        }


@dataclass(frozen=True)
class FailoverVerificationResult:
    """Result of verifying a quorum lease failover and split-brain recovery."""

    ok: bool
    error_code: str
    reason: str
    role_key: str
    previous_leader_cid: str
    previous_rotation_seq: int
    new_leader_cid: str
    new_rotation_seq: int
    quorum_votes: int
    quorum_required: int
    split_brain_windows: int
    stale_write_blocked: bool
    stale_write_result: StaleWriteCheckResult | None
    directory_entries: list[dict[str, Any]]
    digest_sha384: str
    verified_at_utc: str
    violations: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the failover verification result with defensive copies."""
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "reason": self.reason,
            "role_key": self.role_key,
            "previous_leader_cid": self.previous_leader_cid,
            "previous_rotation_seq": self.previous_rotation_seq,
            "new_leader_cid": self.new_leader_cid,
            "new_rotation_seq": self.new_rotation_seq,
            "quorum_votes": self.quorum_votes,
            "quorum_required": self.quorum_required,
            "split_brain_windows": self.split_brain_windows,
            "stale_write_blocked": self.stale_write_blocked,
            "stale_write_result": (
                self.stale_write_result.to_dict()
                if self.stale_write_result is not None
                else None
            ),
            "directory_entries": [dict(entry) for entry in self.directory_entries],
            "digest_sha384": self.digest_sha384,
            "verified_at_utc": self.verified_at_utc,
            "violations": [dict(v) for v in self.violations],
        }


def compute_failover_digest(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic canonical JSON SHA-384 hex digest."""
    if not isinstance(payload, Mapping):
        msg = "Failover digest payload must be a mapping"
        raise TypeError(msg)
    canonical = json.dumps(
        dict(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha384(canonical).hexdigest()


def verify_stale_leader_write(
    *,
    role_key: str,
    active_leader_cid: str,
    active_rotation_seq: int,
    attempted_leader_cid: str,
    attempted_rotation_seq: int,
    signature_alg: str = "ml-dsa-65",
    pqc_strict: bool = True,
) -> StaleWriteCheckResult:
    """Verify that a write comes from the active fenced leader at exact ``rotation_seq``."""
    checked_at = _now_utc_iso()
    safe_active_seq = (
        int(active_rotation_seq) if _is_valid_non_negative_int(active_rotation_seq) else -1
    )
    safe_attempted_seq = (
        int(attempted_rotation_seq) if _is_valid_non_negative_int(attempted_rotation_seq) else -1
    )
    safe_active_cid = active_leader_cid.strip() if isinstance(active_leader_cid, str) else ""
    safe_attempted_cid = (
        attempted_leader_cid.strip() if isinstance(attempted_leader_cid, str) else ""
    )

    alg_ok, _alg_norm, alg_reason = _validate_signature_alg(
        signature_alg,
        pqc_strict=pqc_strict,
    )
    if not alg_ok:
        return StaleWriteCheckResult(
            ok=False,
            error_code=PQC_LEGACY_ALG_REJECTED,
            reason=alg_reason,
            attempted_rotation_seq=safe_attempted_seq,
            active_rotation_seq=safe_active_seq,
            attempted_cid=safe_attempted_cid,
            active_cid=safe_active_cid,
            checked_at_utc=checked_at,
        )

    if _normalize_non_empty_str(role_key) is None:
        return StaleWriteCheckResult(
            ok=False,
            error_code=STALE_LEADER_FENCED,
            reason="role_key_invalid",
            attempted_rotation_seq=safe_attempted_seq,
            active_rotation_seq=safe_active_seq,
            attempted_cid=safe_attempted_cid,
            active_cid=safe_active_cid,
            checked_at_utc=checked_at,
        )

    if not safe_active_cid or not safe_attempted_cid:
        return StaleWriteCheckResult(
            ok=False,
            error_code=STALE_LEADER_FENCED,
            reason="leader_cid_invalid",
            attempted_rotation_seq=safe_attempted_seq,
            active_rotation_seq=safe_active_seq,
            attempted_cid=safe_attempted_cid,
            active_cid=safe_active_cid,
            checked_at_utc=checked_at,
        )

    if safe_active_seq < 0 or safe_attempted_seq < 0:
        return StaleWriteCheckResult(
            ok=False,
            error_code=STALE_LEADER_FENCED,
            reason="rotation_seq_invalid",
            attempted_rotation_seq=safe_attempted_seq,
            active_rotation_seq=safe_active_seq,
            attempted_cid=safe_attempted_cid,
            active_cid=safe_active_cid,
            checked_at_utc=checked_at,
        )

    if safe_attempted_seq < safe_active_seq:
        return StaleWriteCheckResult(
            ok=False,
            error_code=STALE_LEADER_FENCED,
            reason="stale_rotation_seq",
            attempted_rotation_seq=safe_attempted_seq,
            active_rotation_seq=safe_active_seq,
            attempted_cid=safe_attempted_cid,
            active_cid=safe_active_cid,
            checked_at_utc=checked_at,
        )

    if safe_attempted_seq > safe_active_seq:
        return StaleWriteCheckResult(
            ok=False,
            error_code=STALE_LEADER_FENCED,
            reason="rotation_seq_mismatch",
            attempted_rotation_seq=safe_attempted_seq,
            active_rotation_seq=safe_active_seq,
            attempted_cid=safe_attempted_cid,
            active_cid=safe_active_cid,
            checked_at_utc=checked_at,
        )

    if safe_attempted_cid != safe_active_cid:
        return StaleWriteCheckResult(
            ok=False,
            error_code=STALE_LEADER_FENCED,
            reason="stale_leader_cid_mismatch",
            attempted_rotation_seq=safe_attempted_seq,
            active_rotation_seq=safe_active_seq,
            attempted_cid=safe_attempted_cid,
            active_cid=safe_active_cid,
            checked_at_utc=checked_at,
        )

    return StaleWriteCheckResult(
        ok=True,
        error_code="",
        reason="active_leader_authorized",
        attempted_rotation_seq=safe_attempted_seq,
        active_rotation_seq=safe_active_seq,
        attempted_cid=safe_attempted_cid,
        active_cid=safe_active_cid,
        checked_at_utc=checked_at,
    )


def _failover_digest_payload(
    *,
    role_key: str,
    previous_leader_cid: str,
    previous_rotation_seq: int,
    new_leader_cid: str,
    new_rotation_seq: int,
    quorum_votes: int,
    quorum_required: int,
    split_brain_windows: int,
    stale_write_blocked: bool,
    error_code: str,
    transition_utc: str,
) -> dict[str, Any]:
    return {
        "role_key": role_key,
        "previous_leader_cid": previous_leader_cid,
        "previous_rotation_seq": previous_rotation_seq,
        "new_leader_cid": new_leader_cid,
        "new_rotation_seq": new_rotation_seq,
        "quorum_votes": quorum_votes,
        "quorum_required": quorum_required,
        "split_brain_windows": split_brain_windows,
        "stale_write_blocked": stale_write_blocked,
        "error_code": error_code,
        "transition_utc": transition_utc,
    }


def _build_fail_result(
    *,
    error_code: str,
    reason: str,
    role_key: str,
    previous_leader_cid: str,
    previous_rotation_seq: int,
    quorum_votes: int = 0,
    quorum_required: int = 0,
    split_brain_windows: int = 0,
    stale_write_blocked: bool = False,
    stale_write_result: StaleWriteCheckResult | None = None,
    directory_entries: list[dict[str, Any]] | None = None,
    violations: list[dict[str, Any]] | None = None,
    transition_utc: str = "",
) -> FailoverVerificationResult:
    verified_at = _now_utc_iso()
    ts = transition_utc or verified_at
    digest = compute_failover_digest(
        _failover_digest_payload(
            role_key=role_key,
            previous_leader_cid=previous_leader_cid,
            previous_rotation_seq=previous_rotation_seq,
            new_leader_cid=previous_leader_cid,
            new_rotation_seq=previous_rotation_seq,
            quorum_votes=quorum_votes,
            quorum_required=quorum_required,
            split_brain_windows=split_brain_windows,
            stale_write_blocked=stale_write_blocked,
            error_code=error_code,
            transition_utc=ts,
        )
    )
    return FailoverVerificationResult(
        ok=False,
        error_code=error_code,
        reason=reason,
        role_key=role_key,
        previous_leader_cid=previous_leader_cid,
        previous_rotation_seq=previous_rotation_seq,
        new_leader_cid=previous_leader_cid,
        new_rotation_seq=previous_rotation_seq,
        quorum_votes=quorum_votes,
        quorum_required=quorum_required,
        split_brain_windows=split_brain_windows,
        stale_write_blocked=stale_write_blocked,
        stale_write_result=stale_write_result,
        directory_entries=list(directory_entries or []),
        digest_sha384=digest,
        verified_at_utc=verified_at,
        violations=list(violations or [_make_violation(error_code, reason, role_key=role_key)]),
    )


def _normalize_voters(voters: Any) -> tuple[list[str], list[dict[str, Any]]]:
    """Return ``(unique_valid_voters, violations)``."""
    violations: list[dict[str, Any]] = []
    if not isinstance(voters, Sequence) or isinstance(voters, (str, bytes, bytearray)):
        violations.append(_make_violation(QUORUM_UNAVAILABLE, "voters_invalid_type"))
        return [], violations

    seen: set[str] = set()
    unique: list[str] = []
    for raw in voters:
        voter_id = _normalize_non_empty_str(raw)
        if voter_id is None:
            violations.append(_make_violation(QUORUM_UNAVAILABLE, "voter_id_invalid"))
            continue
        if voter_id in seen:
            violations.append(
                _make_violation(
                    QUORUM_UNAVAILABLE,
                    "duplicate_voter_in_pool",
                    detail={"voter_id": voter_id},
                )
            )
            continue
        seen.add(voter_id)
        unique.append(voter_id)
    return unique, violations


def _count_valid_votes(
    *,
    role_key: str,
    unique_voters: set[str],
    candidate_leader_cid: str,
    votes_for_candidate: Sequence[Any] | None,
    default_signature_alg: str,
    pqc_strict: bool,
) -> tuple[int, list[dict[str, Any]]]:
    """Count deduplicated, authorized, PQC-compliant affirmative votes for candidate."""
    violations: list[dict[str, Any]] = []

    if votes_for_candidate is None:
        return len(unique_voters), violations

    if not isinstance(votes_for_candidate, Sequence) or isinstance(
        votes_for_candidate, (str, bytes, bytearray)
    ):
        violations.append(
            _make_violation(QUORUM_UNAVAILABLE, "votes_invalid_type", role_key=role_key)
        )
        return 0, violations

    counted_voters: set[str] = set()
    for raw_vote in votes_for_candidate:
        voter_id: str | None = None
        voted_for_cid = candidate_leader_cid
        vote_alg = default_signature_alg
        approved = True

        if isinstance(raw_vote, FailoverNodeVote):
            voter_id = _normalize_non_empty_str(raw_vote.voter_id)
            voted_for_cid = _normalize_non_empty_str(raw_vote.voted_for_cid) or ""
            vote_alg = raw_vote.signature_alg
            approved = raw_vote.approved
        elif isinstance(raw_vote, Mapping):
            voter_id = _normalize_non_empty_str(raw_vote.get("voter_id"))
            voted_for_cid = _normalize_non_empty_str(raw_vote.get("voted_for_cid")) or ""
            vote_alg = str(raw_vote.get("signature_alg", default_signature_alg))
            raw_approved = raw_vote.get("approved", True)
            approved = raw_approved if isinstance(raw_approved, bool) else False
        elif isinstance(raw_vote, str):
            voter_id = _normalize_non_empty_str(raw_vote)
        else:
            violations.append(
                _make_violation(QUORUM_UNAVAILABLE, "vote_entry_invalid_type", role_key=role_key)
            )
            continue

        if voter_id is None:
            violations.append(
                _make_violation(QUORUM_UNAVAILABLE, "vote_voter_id_invalid", role_key=role_key)
            )
            continue

        if voter_id not in unique_voters:
            violations.append(
                _make_violation(
                    QUORUM_UNAVAILABLE,
                    "vote_from_non_member_voter",
                    role_key=role_key,
                    detail={"voter_id": voter_id},
                )
            )
            continue

        if voter_id in counted_voters:
            violations.append(
                _make_violation(
                    QUORUM_UNAVAILABLE,
                    "duplicate_voter_spoof",
                    role_key=role_key,
                    detail={"voter_id": voter_id},
                )
            )
            continue

        alg_ok, _alg_norm, alg_reason = _validate_signature_alg(vote_alg, pqc_strict=pqc_strict)
        if not alg_ok:
            violations.append(
                _make_violation(
                    PQC_LEGACY_ALG_REJECTED,
                    alg_reason,
                    role_key=role_key,
                    detail={"voter_id": voter_id},
                )
            )
            continue

        if not approved:
            continue

        if voted_for_cid != candidate_leader_cid:
            violations.append(
                _make_violation(
                    QUORUM_UNAVAILABLE,
                    "vote_candidate_mismatch",
                    role_key=role_key,
                    detail={"voter_id": voter_id, "voted_for_cid": voted_for_cid},
                )
            )
            continue

        counted_voters.add(voter_id)

    return len(counted_voters), violations


def verify_quorum_lease_failover(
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
    """Verify a monotonic, quorum-backed lease failover with split-brain fencing.

    When ``votes_for_candidate`` is ``None``, all unique valid voters in
    ``voters`` are treated as casting affirmative votes signed with
    ``signature_alg``. Pass an explicit sequence (including ``[]``) to test
    partial, spoofed, or unavailable quorums.
    """
    role_norm = _normalize_non_empty_str(role_key) or ""
    prev_cid = _normalize_non_empty_str(previous_leader_cid) or ""
    cand_cid = _normalize_non_empty_str(candidate_leader_cid) or ""
    prev_seq = int(previous_rotation_seq) if _is_valid_non_negative_int(previous_rotation_seq) else -1

    # 1. PQC signature algorithm gate
    alg_ok, alg_norm, alg_reason = _validate_signature_alg(
        signature_alg,
        pqc_strict=pqc_strict,
    )
    if not alg_ok:
        return _build_fail_result(
            error_code=PQC_LEGACY_ALG_REJECTED,
            reason=alg_reason,
            role_key=role_norm,
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
        )

    # 2. Core identity and sequence validation
    if not role_norm:
        return _build_fail_result(
            error_code=STALE_LEADER_FENCED,
            reason="role_key_invalid",
            role_key="",
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
        )
    if not prev_cid or not cand_cid:
        return _build_fail_result(
            error_code=STALE_LEADER_FENCED,
            reason="leader_cid_invalid",
            role_key=role_norm,
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
        )
    if prev_seq < 0:
        return _build_fail_result(
            error_code=STALE_LEADER_FENCED,
            reason="previous_rotation_seq_invalid",
            role_key=role_norm,
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
        )
    if cand_cid == prev_cid:
        return _build_fail_result(
            error_code=STALE_LEADER_FENCED,
            reason="candidate_matches_previous_leader",
            role_key=role_norm,
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
        )

    # 3. UTC timestamp validation
    if simulated_crash_utc is None:
        crash_utc = _now_utc_iso()
    else:
        ts_ok, ts_info = _parse_utc_timestamp(simulated_crash_utc)
        if not ts_ok:
            return _build_fail_result(
                error_code=STALE_LEADER_FENCED,
                reason=ts_info,
                role_key=role_norm,
                previous_leader_cid=prev_cid,
                previous_rotation_seq=prev_seq,
            )
        crash_utc = ts_info

    # 4. Quorum pool & threshold validation
    unique_voters, voter_violations = _normalize_voters(voters)
    if not unique_voters:
        return _build_fail_result(
            error_code=QUORUM_UNAVAILABLE,
            reason="empty_voter_pool",
            role_key=role_norm,
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
            quorum_votes=0,
            quorum_required=0,
            violations=voter_violations
            or [_make_violation(QUORUM_UNAVAILABLE, "empty_voter_pool", role_key=role_norm)],
            transition_utc=crash_utc,
        )

    if quorum_required is None:
        required = (len(unique_voters) // 2) + 1
    elif not _is_valid_positive_int(quorum_required) or int(quorum_required) > len(unique_voters):
        return _build_fail_result(
            error_code=QUORUM_UNAVAILABLE,
            reason="quorum_required_invalid",
            role_key=role_norm,
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
            quorum_votes=0,
            quorum_required=int(quorum_required) if _is_valid_non_negative_int(quorum_required) else 0,
            violations=[
                *voter_violations,
                _make_violation(QUORUM_UNAVAILABLE, "quorum_required_invalid", role_key=role_norm),
            ],
            transition_utc=crash_utc,
        )
    else:
        required = int(quorum_required)

    # 5. Tally deduplicated affirmative votes
    vote_count, vote_violations = _count_valid_votes(
        role_key=role_norm,
        unique_voters=set(unique_voters),
        candidate_leader_cid=cand_cid,
        votes_for_candidate=votes_for_candidate,
        default_signature_alg=alg_norm,
        pqc_strict=pqc_strict,
    )
    all_violations = [*voter_violations, *vote_violations]

    if vote_count < required:
        all_violations.append(
            _make_violation(
                QUORUM_UNAVAILABLE,
                "insufficient_quorum_votes",
                role_key=role_norm,
                detail={"quorum_votes": vote_count, "quorum_required": required},
            )
        )
        return _build_fail_result(
            error_code=QUORUM_UNAVAILABLE,
            reason="insufficient_quorum_votes",
            role_key=role_norm,
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
            quorum_votes=vote_count,
            quorum_required=required,
            violations=all_violations,
            transition_utc=crash_utc,
        )

    # 6. Monotonic lease handoff & directory transition snapshot
    new_seq = prev_seq + 1
    transition_dt = datetime.fromisoformat(
        f"{crash_utc[:-1]}+00:00" if crash_utc.endswith(("Z", "z")) else crash_utc
    )
    new_utc = (transition_dt + timedelta(seconds=1)).isoformat()

    directory_entries: list[dict[str, Any]] = [
        {
            "role_key": role_norm,
            "rotation_seq": prev_seq,
            "lease_cid": prev_cid,
            "fenced_at_utc": crash_utc,
            "status": "retired",
            "signature_alg": alg_norm,
        },
        {
            "role_key": role_norm,
            "rotation_seq": new_seq,
            "lease_cid": cand_cid,
            "fenced_at_utc": new_utc,
            "status": "active",
            "signature_alg": alg_norm,
        },
    ]

    split_windows, sb_violations = _count_split_brain_windows(directory_entries)
    if split_windows > 0:
        return _build_fail_result(
            error_code=SPLIT_BRAIN_DETECTED,
            reason="overlapping_active_leaders",
            role_key=role_norm,
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
            quorum_votes=vote_count,
            quorum_required=required,
            split_brain_windows=split_windows,
            directory_entries=directory_entries,
            violations=[*all_violations, *sb_violations],
            transition_utc=crash_utc,
        )

    # 7. Resurrected zombie former leader write check
    stale_result: StaleWriteCheckResult | None = None
    stale_blocked = False
    if test_stale_write:
        stale_result = verify_stale_leader_write(
            role_key=role_norm,
            active_leader_cid=cand_cid,
            active_rotation_seq=new_seq,
            attempted_leader_cid=prev_cid,
            attempted_rotation_seq=prev_seq,
            signature_alg=alg_norm,
            pqc_strict=pqc_strict,
        )
        stale_blocked = (not stale_result.ok) and stale_result.error_code == STALE_LEADER_FENCED
        if not stale_blocked:
            return _build_fail_result(
                error_code=STALE_LEADER_FENCED,
                reason="stale_leader_not_fenced",
                role_key=role_norm,
                previous_leader_cid=prev_cid,
                previous_rotation_seq=prev_seq,
                quorum_votes=vote_count,
                quorum_required=required,
                stale_write_blocked=False,
                stale_write_result=stale_result,
                directory_entries=directory_entries,
                violations=[
                    *all_violations,
                    _make_violation(STALE_LEADER_FENCED, "stale_leader_not_fenced", role_key=role_norm),
                ],
                transition_utc=crash_utc,
            )

    digest = compute_failover_digest(
        _failover_digest_payload(
            role_key=role_norm,
            previous_leader_cid=prev_cid,
            previous_rotation_seq=prev_seq,
            new_leader_cid=cand_cid,
            new_rotation_seq=new_seq,
            quorum_votes=vote_count,
            quorum_required=required,
            split_brain_windows=split_windows,
            stale_write_blocked=stale_blocked,
            error_code=LEASE_FAILOVER_OK,
            transition_utc=crash_utc,
        )
    )

    return FailoverVerificationResult(
        ok=True,
        error_code=LEASE_FAILOVER_OK,
        reason="quorum_lease_failover_verified",
        role_key=role_norm,
        previous_leader_cid=prev_cid,
        previous_rotation_seq=prev_seq,
        new_leader_cid=cand_cid,
        new_rotation_seq=new_seq,
        quorum_votes=vote_count,
        quorum_required=required,
        split_brain_windows=split_windows,
        stale_write_blocked=stale_blocked,
        stale_write_result=stale_result,
        directory_entries=directory_entries,
        digest_sha384=digest,
        verified_at_utc=_now_utc_iso(),
        violations=all_violations,
    )


def simulate_coordinator_crash_failover(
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
    injected_entries: Sequence[Mapping[str, Any]] | None = None,
) -> FailoverVerificationResult:
    """Simulate an L0/L1 coordinator crash-to-successor lease failover timeline.

    Optional ``injected_entries`` allow adversarial falsification tests to inject
    dual-active directory entries and assert fail-closed ``SPLIT_BRAIN_DETECTED``.
    """
    result = verify_quorum_lease_failover(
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
    if not result.ok or not injected_entries:
        return result

    combined_entries = [dict(e) for e in result.directory_entries] + [
        dict(e) for e in injected_entries if isinstance(e, Mapping)
    ]
    split_windows, sb_violations = _count_split_brain_windows(combined_entries)
    if split_windows > 0:
        return _build_fail_result(
            error_code=SPLIT_BRAIN_DETECTED,
            reason="injected_split_brain_detected",
            role_key=result.role_key,
            previous_leader_cid=result.previous_leader_cid,
            previous_rotation_seq=result.previous_rotation_seq,
            quorum_votes=result.quorum_votes,
            quorum_required=result.quorum_required,
            split_brain_windows=split_windows,
            stale_write_blocked=result.stale_write_blocked,
            stale_write_result=result.stale_write_result,
            directory_entries=combined_entries,
            violations=[*result.violations, *sb_violations],
            transition_utc=result.verified_at_utc,
        )

    return result
