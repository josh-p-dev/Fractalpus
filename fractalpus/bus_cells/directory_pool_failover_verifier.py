"""Fail-closed verifier for distributed bus directory session-pool failover.

Verifies zero-drop session-pool failover and instant stale-endpoint quarantine
and eviction across concurrent bus directory snapshots, cross-checked against
:func:`fractalpus.bus_cells.directory_lease_verifier.verify_bus_directory_entries`.
Emits deterministic ``SHA-384`` receipts over canonical sorted JSON fields.
Pure Python 3.10+ stdlib; zero invented concurrency or pool-size caps.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.bus_cells.directory_lease_verifier import (
    INACTIVE_STATUSES,
    LEASE_FENCE_CONFLICT,
    QUORUM_UNAVAILABLE,
    SPLIT_BRAIN_DETECTED,
    STALE_LEADER_FENCED,
    verify_bus_directory_entries,
)

ROTATION_SEQ_REGRESSION = "ROTATION_SEQ_REGRESSION"
ZERO_DROP_VIOLATION = "ZERO_DROP_VIOLATION"
INVALID_POOL_INPUT = "INVALID_POOL_INPUT"

STALE_ENDPOINT_STATUSES: frozenset[str] = INACTIVE_STATUSES | frozenset({
    "dead",
    "fenced",
    "stale",
    "superseded",
    "evicted",
    "quarantined",
    "unreachable",
})

__all__ = [
    "INVALID_POOL_INPUT",
    "LEASE_FENCE_CONFLICT",
    "QUORUM_UNAVAILABLE",
    "ROTATION_SEQ_REGRESSION",
    "SPLIT_BRAIN_DETECTED",
    "STALE_ENDPOINT_STATUSES",
    "STALE_LEADER_FENCED",
    "ZERO_DROP_VIOLATION",
    "EndpointQuarantineRecord",
    "PoolFailoverReceipt",
    "PoolFailoverVerificationResult",
    "compute_pool_failover_digest",
    "verify_session_pool_failover",
]


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_valid_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _endpoint_id_of(entry: Mapping[str, Any], fallback_index: int) -> str:
    for key in ("endpoint_id", "lease_cid", "id", "role_key"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return f"endpoint-{fallback_index}"


def _entry_status(entry: Mapping[str, Any]) -> str:
    raw = entry.get("status")
    norm = str(raw if raw is not None else "active").strip().lower()
    return norm or "active"


def compute_pool_failover_digest(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-384 hex digest over canonical sorted JSON."""
    canonical = json.dumps(
        dict(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EndpointQuarantineRecord:
    """Record of an endpoint quarantined/evicted during pool failover verification."""

    endpoint_id: str
    role_key: str
    lease_cid: str
    rotation_seq: int
    reason: str
    snapshot_index: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "endpoint_id": self.endpoint_id,
            "role_key": self.role_key,
            "lease_cid": self.lease_cid,
            "rotation_seq": self.rotation_seq,
            "reason": self.reason,
            "snapshot_index": self.snapshot_index,
        }


@dataclass(frozen=True)
class PoolFailoverReceipt:
    """Deterministic SHA-384 receipt for a session-pool failover verification."""

    pool_id: str
    snapshot_count: int
    healthy_endpoint_count: int
    quarantined_endpoint_count: int
    quorum_required: int
    total_messages: int
    delivered_messages: int
    dropped_messages: int
    routed_to_quarantined: int
    ok: bool
    error_code: str
    verified_at_utc: str
    digest_sha384: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "snapshot_count": self.snapshot_count,
            "healthy_endpoint_count": self.healthy_endpoint_count,
            "quarantined_endpoint_count": self.quarantined_endpoint_count,
            "quorum_required": self.quorum_required,
            "total_messages": self.total_messages,
            "delivered_messages": self.delivered_messages,
            "dropped_messages": self.dropped_messages,
            "routed_to_quarantined": self.routed_to_quarantined,
            "ok": self.ok,
            "error_code": self.error_code,
            "verified_at_utc": self.verified_at_utc,
            "digest_sha384": self.digest_sha384,
        }


@dataclass(frozen=True)
class PoolFailoverVerificationResult:
    """Outcome of verifying zero-drop session-pool failover across snapshots."""

    ok: bool
    error_code: str
    pool_id: str
    healthy_endpoints: list[dict[str, Any]]
    quarantined_endpoints: list[EndpointQuarantineRecord]
    routing_table: dict[str, str]
    delivered_messages: int
    dropped_messages: int
    routed_to_quarantined: int
    quorum_required: int
    violations: list[dict[str, Any]]
    receipt: PoolFailoverReceipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "pool_id": self.pool_id,
            "healthy_endpoints": [dict(e) for e in self.healthy_endpoints],
            "quarantined_endpoints": [q.to_dict() for q in self.quarantined_endpoints],
            "routing_table": dict(self.routing_table),
            "delivered_messages": self.delivered_messages,
            "dropped_messages": self.dropped_messages,
            "routed_to_quarantined": self.routed_to_quarantined,
            "quorum_required": self.quorum_required,
            "violations": [dict(v) for v in self.violations],
            "receipt": self.receipt.to_dict(),
        }


def _build_result(
    *,
    ok: bool,
    error_code: str,
    pool_id: str,
    snapshot_count: int,
    healthy_endpoints: list[dict[str, Any]],
    quarantined_endpoints: list[EndpointQuarantineRecord],
    routing_table: dict[str, str],
    total_messages: int,
    delivered_messages: int,
    dropped_messages: int,
    routed_to_quarantined: int,
    quorum_required: int,
    violations: list[dict[str, Any]],
    verified_at_utc: str,
) -> PoolFailoverVerificationResult:
    receipt_body: dict[str, Any] = {
        "pool_id": pool_id,
        "snapshot_count": snapshot_count,
        "healthy_endpoint_count": len(healthy_endpoints),
        "quarantined_endpoint_count": len(quarantined_endpoints),
        "quorum_required": quorum_required,
        "total_messages": total_messages,
        "delivered_messages": delivered_messages,
        "dropped_messages": dropped_messages,
        "routed_to_quarantined": routed_to_quarantined,
        "ok": ok,
        "error_code": error_code,
        "verified_at_utc": verified_at_utc,
        "healthy_endpoint_ids": sorted(
            _endpoint_id_of(e, i) for i, e in enumerate(healthy_endpoints)
        ),
        "quarantined_endpoint_ids": sorted(
            q.endpoint_id for q in quarantined_endpoints
        ),
        "routing_table": dict(sorted(routing_table.items())),
    }
    digest = compute_pool_failover_digest(receipt_body)
    receipt = PoolFailoverReceipt(
        pool_id=pool_id,
        snapshot_count=snapshot_count,
        healthy_endpoint_count=len(healthy_endpoints),
        quarantined_endpoint_count=len(quarantined_endpoints),
        quorum_required=quorum_required,
        total_messages=total_messages,
        delivered_messages=delivered_messages,
        dropped_messages=dropped_messages,
        routed_to_quarantined=routed_to_quarantined,
        ok=ok,
        error_code=error_code,
        verified_at_utc=verified_at_utc,
        digest_sha384=digest,
    )
    return PoolFailoverVerificationResult(
        ok=ok,
        error_code=error_code,
        pool_id=pool_id,
        healthy_endpoints=healthy_endpoints,
        quarantined_endpoints=quarantined_endpoints,
        routing_table=routing_table,
        delivered_messages=delivered_messages,
        dropped_messages=dropped_messages,
        routed_to_quarantined=routed_to_quarantined,
        quorum_required=quorum_required,
        violations=violations,
        receipt=receipt,
    )


def _normalize_snapshots(
    snapshots: Sequence[Sequence[Mapping[str, Any]]],
) -> tuple[list[list[dict[str, Any]]] | None, str]:
    if not isinstance(snapshots, Sequence) or isinstance(
        snapshots, (str, bytes, bytearray)
    ):
        return None, "snapshots_not_sequence"
    if len(snapshots) == 0:
        return None, "snapshots_empty"

    normalized: list[list[dict[str, Any]]] = []
    for snap in snapshots:
        if not isinstance(snap, Sequence) or isinstance(
            snap, (str, bytes, bytearray)
        ):
            return None, "snapshot_not_sequence"
        items: list[dict[str, Any]] = []
        for entry in snap:
            if not isinstance(entry, Mapping):
                return None, "snapshot_entry_not_mapping"
            items.append(dict(entry))
        normalized.append(items)
    return normalized, ""


def _quarantine_snapshot_entries(
    snapshot: Sequence[Mapping[str, Any]],
    snapshot_index: int,
    highest_seq_by_role: dict[str, int],
    quarantined: list[EndpointQuarantineRecord],
    quarantined_ids: set[str],
    violations: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Quarantine stale/fenced/superseded endpoints in a single snapshot.

    Returns ``(active_candidates, saw_regression, saw_split_brain)``.
    """
    active_by_role: dict[str, list[dict[str, Any]]] = {}
    saw_regression = False
    saw_split_brain = False

    for idx, raw_entry in enumerate(snapshot):
        entry = dict(raw_entry)
        endpoint_id = _endpoint_id_of(entry, idx)
        role_key = str(entry.get("role_key") or "").strip()
        lease_cid = str(entry.get("lease_cid") or "").strip()
        status = _entry_status(entry)
        raw_seq = entry.get("rotation_seq")
        seq = int(raw_seq) if _is_valid_non_negative_int(raw_seq) else -1

        if status in STALE_ENDPOINT_STATUSES:
            quarantined_ids.add(endpoint_id)
            quarantined.append(
                EndpointQuarantineRecord(
                    endpoint_id=endpoint_id,
                    role_key=role_key,
                    lease_cid=lease_cid,
                    rotation_seq=seq,
                    reason=f"status:{status}",
                    snapshot_index=snapshot_index,
                )
            )
            continue

        if role_key and seq >= 0:
            prev_seq = highest_seq_by_role.get(role_key)
            if prev_seq is not None and seq < prev_seq:
                saw_regression = True
                quarantined_ids.add(endpoint_id)
                quarantined.append(
                    EndpointQuarantineRecord(
                        endpoint_id=endpoint_id,
                        role_key=role_key,
                        lease_cid=lease_cid,
                        rotation_seq=seq,
                        reason="rotation_seq_regression",
                        snapshot_index=snapshot_index,
                    )
                )
                violations.append({
                    "code": ROTATION_SEQ_REGRESSION,
                    "reason": "rotation_seq_regression",
                    "role_key": role_key,
                    "endpoint_id": endpoint_id,
                    "rotation_seq": seq,
                    "previous_rotation_seq": prev_seq,
                    "snapshot_index": snapshot_index,
                })
                continue
            highest_seq_by_role[role_key] = seq

        if role_key:
            active_by_role.setdefault(role_key, []).append(entry)
        else:
            active_by_role.setdefault(f"__unkeyed_{idx}", []).append(entry)

    active_candidates: list[dict[str, Any]] = []
    for role_key, entries in active_by_role.items():
        if len(entries) > 1:
            cids = {str(e.get("lease_cid") or "").strip() for e in entries}
            if len(cids) > 1:
                saw_split_brain = True
                violations.append({
                    "code": SPLIT_BRAIN_DETECTED,
                    "reason": "split_brain_active_holders",
                    "role_key": role_key,
                    "lease_cids": sorted(cids),
                    "snapshot_index": snapshot_index,
                })
        active_candidates.extend(entries)

    return active_candidates, saw_regression, saw_split_brain


def verify_session_pool_failover(
    snapshots: Sequence[Sequence[Mapping[str, Any]]],
    *,
    pool_id: str = "default-pool",
    messages: Sequence[str] | None = None,
    quorum_required: int | None = None,
    baseline_rotation_seq: Mapping[str, int] | None = None,
    verified_at_utc: str | None = None,
) -> PoolFailoverVerificationResult:
    """Verify zero-drop session-pool failover and stale-endpoint eviction.

    Dynamically handles arbitrary pool sizes with zero invented caps.
    """
    ts = verified_at_utc if isinstance(verified_at_utc, str) and verified_at_utc.strip() else _now_utc_iso()
    norm_snapshots, input_err = _normalize_snapshots(snapshots)
    msg_list = list(messages) if messages is not None else []

    if norm_snapshots is None:
        return _build_result(
            ok=False,
            error_code=INVALID_POOL_INPUT,
            pool_id=pool_id,
            snapshot_count=0,
            healthy_endpoints=[],
            quarantined_endpoints=[],
            routing_table={},
            total_messages=len(msg_list),
            delivered_messages=0,
            dropped_messages=len(msg_list),
            routed_to_quarantined=0,
            quorum_required=0 if quorum_required is None else int(quorum_required),
            violations=[{"code": INVALID_POOL_INPUT, "reason": input_err}],
            verified_at_utc=ts,
        )

    violations: list[dict[str, Any]] = []
    quarantined: list[EndpointQuarantineRecord] = []
    quarantined_ids: set[str] = set()
    highest_seq_by_role: dict[str, int] = (
        dict(baseline_rotation_seq)
        if isinstance(baseline_rotation_seq, Mapping)
        else {}
    )

    saw_regression = False
    saw_split_brain = False
    final_active: list[dict[str, Any]] = []

    for snap_idx, snap in enumerate(norm_snapshots):
        active_candidates, snap_reg, snap_split = _quarantine_snapshot_entries(
            snap,
            snap_idx,
            highest_seq_by_role,
            quarantined,
            quarantined_ids,
            violations,
        )
        saw_regression = saw_regression or snap_reg
        saw_split_brain = saw_split_brain or snap_split

        if active_candidates:
            dir_res = verify_bus_directory_entries(
                active_candidates,
                baseline_rotation_seq=baseline_rotation_seq if snap_idx == 0 else None,
            )
            if not dir_res.ok:
                for v in dir_res.violations:
                    reason = str(v.get("reason", ""))
                    if reason == "split_brain_active_holders":
                        saw_split_brain = True
                    elif "rotation_seq_regression" in reason:
                        saw_regression = True
                    violations.append(dict(v))
            final_active = [dict(e) for e in dir_res.verified_entries]
        else:
            final_active = []

    if quorum_required is not None:
        required_q = max(0, int(quorum_required))
    else:
        required_q = 1

    # Fail-closed precedence: split-brain -> rotation regression -> lease fence -> quorum loss
    error_code = ""
    if saw_split_brain:
        error_code = SPLIT_BRAIN_DETECTED
    elif saw_regression:
        error_code = ROTATION_SEQ_REGRESSION
    elif any(v.get("code") == LEASE_FENCE_CONFLICT for v in violations):
        error_code = LEASE_FENCE_CONFLICT
    elif len(final_active) < required_q:
        error_code = QUORUM_UNAVAILABLE
        violations.append({
            "code": QUORUM_UNAVAILABLE,
            "reason": "healthy_endpoints_below_quorum",
            "healthy_count": len(final_active),
            "quorum_required": required_q,
        })

    routing_table: dict[str, str] = {}
    delivered = 0
    dropped = 0
    routed_to_quarantined = 0

    if not error_code and final_active:
        healthy_ids = [_endpoint_id_of(e, i) for i, e in enumerate(final_active)]
        healthy_count = len(healthy_ids)
        for msg_idx, msg_id in enumerate(msg_list):
            target_id = healthy_ids[msg_idx % healthy_count]
            routing_table[str(msg_id)] = target_id
            if target_id in quarantined_ids:
                routed_to_quarantined += 1
            delivered += 1
        if routed_to_quarantined > 0 or dropped > 0:
            error_code = ZERO_DROP_VIOLATION
    else:
        dropped = len(msg_list)

    ok = error_code == "" and dropped == 0 and routed_to_quarantined == 0
    return _build_result(
        ok=ok,
        error_code=error_code,
        pool_id=pool_id,
        snapshot_count=len(norm_snapshots),
        healthy_endpoints=final_active,
        quarantined_endpoints=quarantined,
        routing_table=routing_table,
        total_messages=len(msg_list),
        delivered_messages=delivered,
        dropped_messages=dropped,
        routed_to_quarantined=routed_to_quarantined,
        quorum_required=required_q,
        violations=violations,
        verified_at_utc=ts,
    )
