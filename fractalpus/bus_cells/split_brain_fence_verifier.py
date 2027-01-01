"""Distributed bus directory split-brain and stale-lease fencing chaos verifier.

Pure Python 3.10+ stdlib only (uses ``datetime.timezone.utc``, never ``UTC``).
Provides a real SQLite-WAL fenced bus directory and idempotent inbox ledger,
plus concurrent Shift N vs Shift N+1 chaos verification reusing
``fractalpus.bus_cells.lease_failover_verifier``.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus_cells.lease_failover_verifier import (
    LEASE_FAILOVER_OK,
    LEGACY_DISALLOWED_ALGORITHMS,
    PQC_LEGACY_ALG_REJECTED,
    SPLIT_BRAIN_DETECTED,
    STALE_LEADER_FENCED,
    SUPPORTED_PQC_ALGORITHMS,
    compute_failover_digest,
    verify_quorum_lease_failover,
    verify_stale_leader_write,
)

ROTATION_SEQ_REGRESSED = "ROTATION_SEQ_REGRESSED"
INBOX_CLOBBER_REJECTED = "INBOX_CLOBBER_REJECTED"
INBOX_DUPLICATE_NOOP = "INBOX_DUPLICATE_NOOP"
INBOX_DELIVERED = "INBOX_DELIVERED"

__all__ = [
    "INBOX_CLOBBER_REJECTED",
    "INBOX_DELIVERED",
    "INBOX_DUPLICATE_NOOP",
    "LEASE_FAILOVER_OK",
    "LEGACY_DISALLOWED_ALGORITHMS",
    "PQC_LEGACY_ALG_REJECTED",
    "ROTATION_SEQ_REGRESSED",
    "SPLIT_BRAIN_DETECTED",
    "STALE_LEADER_FENCED",
    "SUPPORTED_PQC_ALGORITHMS",
    "FencedBusLedger",
    "FencedWriteAttempt",
    "InboxDeliveryRecord",
    "SplitBrainChaosResult",
    "verify_split_brain_fencing_chaos",
]


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_pqc_alg(signature_alg: str, *, pqc_strict: bool) -> tuple[bool, str, str]:
    if not isinstance(signature_alg, str) or not signature_alg.strip():
        return False, "", "signature_alg_invalid"
    alg = signature_alg.strip().lower()
    if pqc_strict:
        if alg in LEGACY_DISALLOWED_ALGORITHMS:
            return False, alg, f"legacy_algorithm_rejected:{alg}"
        if alg not in SUPPORTED_PQC_ALGORITHMS:
            return False, alg, f"unsupported_pqc_algorithm:{alg}"
    return True, alg, ""


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@dataclass(frozen=True)
class FencedWriteAttempt:
    """Recorded outcome of a fenced write attempt against the WAL ledger."""

    ok: bool
    error_code: str
    reason: str
    role_key: str
    attempted_cid: str
    attempted_rotation_seq: int
    active_cid: str
    active_rotation_seq: int
    payload_digest: str
    recorded_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "reason": self.reason,
            "role_key": self.role_key,
            "attempted_cid": self.attempted_cid,
            "attempted_rotation_seq": self.attempted_rotation_seq,
            "active_cid": self.active_cid,
            "active_rotation_seq": self.active_rotation_seq,
            "payload_digest": self.payload_digest,
            "recorded_at_utc": self.recorded_at_utc,
        }


@dataclass(frozen=True)
class InboxDeliveryRecord:
    """Recorded outcome of an idempotent inbox delivery."""

    ok: bool
    status: str
    error_code: str
    reason: str
    message_id: str
    role_key: str
    recipient_role: str
    sender_cid: str
    sender_rotation_seq: int
    partition_tag: str
    payload_digest: str
    delivered_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "error_code": self.error_code,
            "reason": self.reason,
            "message_id": self.message_id,
            "role_key": self.role_key,
            "recipient_role": self.recipient_role,
            "sender_cid": self.sender_cid,
            "sender_rotation_seq": self.sender_rotation_seq,
            "partition_tag": self.partition_tag,
            "payload_digest": self.payload_digest,
            "delivered_at_utc": self.delivered_at_utc,
        }


@dataclass(frozen=True)
class SplitBrainChaosResult:
    """Deterministic result and SHA-384 receipt from a split-brain chaos run."""

    ok: bool
    error_code: str
    reason: str
    role_key: str
    shift_n_cid: str
    shift_n1_cid: str
    initial_rotation_seq: int
    active_rotation_seq: int
    stale_writes_attempted: int
    stale_writes_fenced: int
    authorized_writes_succeeded: int
    split_brain_windows: int
    regressed_rebind_rejected: bool
    legacy_alg_rejected: bool
    inbox_expected: int
    inbox_delivered: int
    inbox_dropped: int
    inbox_clobbers_rejected: int
    digest_sha384: str
    verified_at_utc: str
    violations: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "reason": self.reason,
            "role_key": self.role_key,
            "shift_n_cid": self.shift_n_cid,
            "shift_n1_cid": self.shift_n1_cid,
            "initial_rotation_seq": self.initial_rotation_seq,
            "active_rotation_seq": self.active_rotation_seq,
            "stale_writes_attempted": self.stale_writes_attempted,
            "stale_writes_fenced": self.stale_writes_fenced,
            "authorized_writes_succeeded": self.authorized_writes_succeeded,
            "split_brain_windows": self.split_brain_windows,
            "regressed_rebind_rejected": self.regressed_rebind_rejected,
            "legacy_alg_rejected": self.legacy_alg_rejected,
            "inbox_expected": self.inbox_expected,
            "inbox_delivered": self.inbox_delivered,
            "inbox_dropped": self.inbox_dropped,
            "inbox_clobbers_rejected": self.inbox_clobbers_rejected,
            "digest_sha384": self.digest_sha384,
            "verified_at_utc": self.verified_at_utc,
            "violations": [dict(v) for v in self.violations],
        }


class FencedBusLedger:
    """SQLite-WAL fenced bus directory and idempotent inbox ledger."""

    def __init__(self, db_path: str | Path, *, busy_timeout_ms: int = 5000) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._busy_timeout_ms = int(busy_timeout_ms)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=max(1.0, self._busy_timeout_ms / 1000.0),
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms}")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bus_leases (
                        role_key TEXT NOT NULL,
                        lease_cid TEXT NOT NULL,
                        rotation_seq INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        signature_alg TEXT NOT NULL,
                        updated_at_utc TEXT NOT NULL,
                        PRIMARY KEY (role_key, rotation_seq)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bus_fenced_writes (
                        write_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        role_key TEXT NOT NULL,
                        attempted_cid TEXT NOT NULL,
                        attempted_rotation_seq INTEGER NOT NULL,
                        active_cid TEXT NOT NULL,
                        active_rotation_seq INTEGER NOT NULL,
                        payload_digest TEXT NOT NULL,
                        allowed INTEGER NOT NULL,
                        error_code TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        recorded_at_utc TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bus_inbox (
                        message_id TEXT PRIMARY KEY,
                        role_key TEXT NOT NULL,
                        sender_cid TEXT NOT NULL,
                        sender_rotation_seq INTEGER NOT NULL,
                        recipient_role TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        payload_digest TEXT NOT NULL,
                        delivered_at_utc TEXT NOT NULL,
                        partition_tag TEXT NOT NULL
                    )
                    """
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def close(self) -> None:
        """No-op hook for lifecycle symmetry (connections are scoped per tx)."""

    def init_lease(
        self,
        *,
        role_key: str,
        lease_cid: str,
        rotation_seq: int = 1,
        signature_alg: str = "ml-dsa-65",
        pqc_strict: bool = True,
    ) -> dict[str, Any]:
        """Register the initial active lease for ``role_key``."""
        return self.rebind_lease(
            role_key=role_key,
            new_leader_cid=lease_cid,
            new_rotation_seq=rotation_seq,
            signature_alg=signature_alg,
            pqc_strict=pqc_strict,
        )

    def rebind_lease(
        self,
        *,
        role_key: str,
        new_leader_cid: str,
        new_rotation_seq: int,
        signature_alg: str = "ml-dsa-65",
        pqc_strict: bool = True,
    ) -> dict[str, Any]:
        """Atomically advance ``role_key`` to a strictly higher ``rotation_seq``.

        Marks any prior active holder ``retired`` in the same SQLite-WAL
        transaction so there is never an overlapping active holder.
        """
        alg_ok, alg_norm, alg_reason = _check_pqc_alg(signature_alg, pqc_strict=pqc_strict)
        if not alg_ok:
            return {"ok": False, "error_code": PQC_LEGACY_ALG_REJECTED, "reason": alg_reason}

        role_norm = role_key.strip() if isinstance(role_key, str) else ""
        cid_norm = new_leader_cid.strip() if isinstance(new_leader_cid, str) else ""
        if not role_norm or not cid_norm:
            return {
                "ok": False,
                "error_code": STALE_LEADER_FENCED,
                "reason": "role_or_cid_invalid",
            }
        if not isinstance(new_rotation_seq, int) or isinstance(new_rotation_seq, bool) or new_rotation_seq < 0:
            return {
                "ok": False,
                "error_code": ROTATION_SEQ_REGRESSED,
                "reason": "rotation_seq_invalid",
            }

        now_utc = _now_utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """
                    SELECT lease_cid, rotation_seq, status
                    FROM bus_leases
                    WHERE role_key = ?
                    ORDER BY rotation_seq DESC
                    LIMIT 1
                    """,
                    (role_norm,),
                ).fetchone()
                if row is not None:
                    current_seq = int(row["rotation_seq"])
                    if new_rotation_seq <= current_seq:
                        conn.execute("ROLLBACK")
                        return {
                            "ok": False,
                            "error_code": ROTATION_SEQ_REGRESSED,
                            "reason": f"non_monotonic_rotation_seq:{new_rotation_seq}<={current_seq}",
                            "current_rotation_seq": current_seq,
                        }
                active_rows = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM bus_leases WHERE role_key = ? AND status = 'active'",
                    (role_norm,),
                ).fetchone()
                if active_rows is not None and int(active_rows["cnt"]) > 1:
                    conn.execute("ROLLBACK")
                    return {
                        "ok": False,
                        "error_code": SPLIT_BRAIN_DETECTED,
                        "reason": "multiple_active_holders_detected",
                    }
                conn.execute(
                    """
                    UPDATE bus_leases
                    SET status = 'retired', updated_at_utc = ?
                    WHERE role_key = ? AND status = 'active'
                    """,
                    (now_utc, role_norm),
                )
                conn.execute(
                    """
                    INSERT INTO bus_leases (role_key, lease_cid, rotation_seq, status, signature_alg, updated_at_utc)
                    VALUES (?, ?, ?, 'active', ?, ?)
                    """,
                    (role_norm, cid_norm, new_rotation_seq, alg_norm, now_utc),
                )
                conn.execute("COMMIT")
                return {
                    "ok": True,
                    "error_code": "",
                    "reason": LEASE_FAILOVER_OK,
                    "role_key": role_norm,
                    "lease_cid": cid_norm,
                    "rotation_seq": new_rotation_seq,
                    "signature_alg": alg_norm,
                    "updated_at_utc": now_utc,
                }
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK")
                return {
                    "ok": False,
                    "error_code": ROTATION_SEQ_REGRESSED,
                    "reason": f"integrity_error:{exc}",
                }
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def active_lease(self, role_key: str) -> dict[str, Any] | None:
        """Return the current active lease row for ``role_key`` or ``None``."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT role_key, lease_cid, rotation_seq, status, signature_alg, updated_at_utc
                    FROM bus_leases
                    WHERE role_key = ? AND status = 'active'
                    ORDER BY rotation_seq DESC
                    LIMIT 1
                    """,
                    (role_key,),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                conn.close()

    def count_active_holders(self, role_key: str) -> int:
        """Return the number of active lease holders for ``role_key``."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM bus_leases WHERE role_key = ? AND status = 'active'",
                    (role_key,),
                ).fetchone()
                return int(row["cnt"]) if row is not None else 0
            finally:
                conn.close()

    def list_leases(self, role_key: str) -> list[dict[str, Any]]:
        """Return all lease history rows for ``role_key`` ordered by ``rotation_seq``."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT role_key, lease_cid, rotation_seq, status, signature_alg, updated_at_utc
                    FROM bus_leases
                    WHERE role_key = ?
                    ORDER BY rotation_seq ASC
                    """,
                    (role_key,),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def try_fenced_write(
        self,
        *,
        role_key: str,
        attempted_cid: str,
        attempted_rotation_seq: int,
        payload: Mapping[str, Any],
        signature_alg: str = "ml-dsa-65",
        pqc_strict: bool = True,
    ) -> FencedWriteAttempt:
        """Attempt a leader-fenced write atomically against the active WAL lease."""
        payload_digest = compute_failover_digest(payload)
        now_utc = _now_utc_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """
                    SELECT lease_cid, rotation_seq
                    FROM bus_leases
                    WHERE role_key = ? AND status = 'active'
                    ORDER BY rotation_seq DESC
                    LIMIT 1
                    """,
                    (role_key,),
                ).fetchone()
                if row is None:
                    active_cid = ""
                    active_seq = -1
                    allowed = False
                    error_code = STALE_LEADER_FENCED
                    reason = "no_active_lease"
                else:
                    active_cid = str(row["lease_cid"])
                    active_seq = int(row["rotation_seq"])
                    check = verify_stale_leader_write(
                        role_key=role_key,
                        active_leader_cid=active_cid,
                        active_rotation_seq=active_seq,
                        attempted_leader_cid=attempted_cid,
                        attempted_rotation_seq=attempted_rotation_seq,
                        signature_alg=signature_alg,
                        pqc_strict=pqc_strict,
                    )
                    allowed = check.ok
                    error_code = check.error_code
                    reason = check.reason

                conn.execute(
                    """
                    INSERT INTO bus_fenced_writes (
                        role_key, attempted_cid, attempted_rotation_seq,
                        active_cid, active_rotation_seq, payload_digest,
                        allowed, error_code, reason, recorded_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        role_key,
                        attempted_cid,
                        attempted_rotation_seq,
                        active_cid,
                        active_seq,
                        payload_digest,
                        1 if allowed else 0,
                        error_code,
                        reason,
                        now_utc,
                    ),
                )
                conn.execute("COMMIT")
                return FencedWriteAttempt(
                    ok=allowed,
                    error_code=error_code,
                    reason=reason,
                    role_key=role_key,
                    attempted_cid=attempted_cid,
                    attempted_rotation_seq=attempted_rotation_seq,
                    active_cid=active_cid,
                    active_rotation_seq=active_seq,
                    payload_digest=payload_digest,
                    recorded_at_utc=now_utc,
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def deliver_inbox_message(
        self,
        *,
        message_id: str,
        role_key: str,
        sender_cid: str,
        sender_rotation_seq: int,
        recipient_role: str,
        payload: Mapping[str, Any],
        signature_alg: str = "ml-dsa-65",
        partition_tag: str = "primary",
        pqc_strict: bool = True,
    ) -> InboxDeliveryRecord:
        """Idempotently persist an inbox message under SQLite-WAL.

        Duplicate deliveries with identical ``payload_digest`` succeed as no-ops.
        Conflicting payloads reusing an existing ``message_id`` are rejected to
        prevent silent clobbers.
        """
        now_utc = _now_utc_iso()
        payload_digest = compute_failover_digest(payload)
        payload_json = _canonical_json(payload)

        alg_ok, _alg_norm, alg_reason = _check_pqc_alg(signature_alg, pqc_strict=pqc_strict)
        if not alg_ok:
            return InboxDeliveryRecord(
                ok=False,
                status="rejected",
                error_code=PQC_LEGACY_ALG_REJECTED,
                reason=alg_reason,
                message_id=message_id,
                role_key=role_key,
                recipient_role=recipient_role,
                sender_cid=sender_cid,
                sender_rotation_seq=sender_rotation_seq,
                partition_tag=partition_tag,
                payload_digest=payload_digest,
                delivered_at_utc=now_utc,
            )

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT payload_digest FROM bus_inbox WHERE message_id = ?",
                    (message_id,),
                ).fetchone()
                if existing is not None:
                    conn.execute("ROLLBACK")
                    if str(existing["payload_digest"]) == payload_digest:
                        return InboxDeliveryRecord(
                            ok=True,
                            status=INBOX_DUPLICATE_NOOP,
                            error_code="",
                            reason="idempotent_duplicate_noop",
                            message_id=message_id,
                            role_key=role_key,
                            recipient_role=recipient_role,
                            sender_cid=sender_cid,
                            sender_rotation_seq=sender_rotation_seq,
                            partition_tag=partition_tag,
                            payload_digest=payload_digest,
                            delivered_at_utc=now_utc,
                        )
                    return InboxDeliveryRecord(
                        ok=False,
                        status="rejected",
                        error_code=INBOX_CLOBBER_REJECTED,
                        reason="message_id_payload_conflict",
                        message_id=message_id,
                        role_key=role_key,
                        recipient_role=recipient_role,
                        sender_cid=sender_cid,
                        sender_rotation_seq=sender_rotation_seq,
                        partition_tag=partition_tag,
                        payload_digest=payload_digest,
                        delivered_at_utc=now_utc,
                    )

                conn.execute(
                    """
                    INSERT INTO bus_inbox (
                        message_id, role_key, sender_cid, sender_rotation_seq,
                        recipient_role, payload_json, payload_digest,
                        delivered_at_utc, partition_tag
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        message_id,
                        role_key,
                        sender_cid,
                        sender_rotation_seq,
                        recipient_role,
                        payload_json,
                        payload_digest,
                        now_utc,
                        partition_tag,
                    ),
                )
                conn.execute("COMMIT")
                return InboxDeliveryRecord(
                    ok=True,
                    status=INBOX_DELIVERED,
                    error_code="",
                    reason="persisted_wal",
                    message_id=message_id,
                    role_key=role_key,
                    recipient_role=recipient_role,
                    sender_cid=sender_cid,
                    sender_rotation_seq=sender_rotation_seq,
                    partition_tag=partition_tag,
                    payload_digest=payload_digest,
                    delivered_at_utc=now_utc,
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def fetch_inbox_messages(self, recipient_role: str) -> list[dict[str, Any]]:
        """Fetch all persisted inbox messages for ``recipient_role``."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT message_id, role_key, sender_cid, sender_rotation_seq,
                           recipient_role, payload_json, payload_digest,
                           delivered_at_utc, partition_tag
                    FROM bus_inbox
                    WHERE recipient_role = ?
                    ORDER BY message_id ASC
                    """,
                    (recipient_role,),
                ).fetchall()
                result: list[dict[str, Any]] = []
                for row in rows:
                    item = dict(row)
                    item["payload"] = json.loads(item["payload_json"])
                    result.append(item)
                return result
            finally:
                conn.close()


def verify_split_brain_fencing_chaos(
    *,
    role_key: str = "l1-coordinator",
    shift_n_cid: str = "cid-shift-n",
    shift_n1_cid: str = "cid-shift-n1",
    initial_rotation_seq: int = 1,
    stale_write_threads: int = 4,
    authorized_write_threads: int = 4,
    inbox_message_count: int = 8,
    voters: Sequence[str] = ("v1", "v2", "v3"),
    signature_alg: str = "ml-dsa-65",
    db_path: str | Path | None = None,
) -> SplitBrainChaosResult:
    """Run a concurrent Shift N vs Shift N+1 split-brain and fencing chaos test."""
    verified_at = _now_utc_iso()
    violations: list[dict[str, Any]] = []

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="gn2_split_brain_")
        resolved_db = Path(temp_dir.name) / "bus_ledger.sqlite"
    else:
        resolved_db = Path(db_path)

    try:
        ledger = FencedBusLedger(resolved_db)
        init_res = ledger.init_lease(
            role_key=role_key,
            lease_cid=shift_n_cid,
            rotation_seq=initial_rotation_seq,
            signature_alg=signature_alg,
        )
        if not init_res.get("ok"):
            violations.append(init_res)

        failover_res = verify_quorum_lease_failover(
            role_key=role_key,
            previous_leader_cid=shift_n_cid,
            previous_rotation_seq=initial_rotation_seq,
            candidate_leader_cid=shift_n1_cid,
            voters=voters,
            signature_alg=signature_alg,
        )
        if not failover_res.ok:
            violations.append({"error_code": failover_res.error_code, "reason": failover_res.reason})

        next_seq = initial_rotation_seq + 1
        rebind_res = ledger.rebind_lease(
            role_key=role_key,
            new_leader_cid=shift_n1_cid,
            new_rotation_seq=next_seq,
            signature_alg=signature_alg,
        )
        if not rebind_res.get("ok"):
            violations.append(rebind_res)

        # Verify regressed/equal rotation_seq is rejected fail-closed
        regressed_res = ledger.rebind_lease(
            role_key=role_key,
            new_leader_cid="cid-regressed",
            new_rotation_seq=initial_rotation_seq,
            signature_alg=signature_alg,
        )
        regressed_rejected = not regressed_res.get("ok")

        # Verify legacy non-PQC algorithm is rejected fail-closed
        legacy_res = ledger.rebind_lease(
            role_key=role_key,
            new_leader_cid="cid-legacy",
            new_rotation_seq=next_seq + 1,
            signature_alg="ed25519",
        )
        legacy_rejected = (
            not legacy_res.get("ok") and legacy_res.get("error_code") == PQC_LEGACY_ALG_REJECTED
        )

        # Concurrent Shift N stale writes vs Shift N+1 authorized writes
        stale_results: list[FencedWriteAttempt] = []
        auth_results: list[FencedWriteAttempt] = []
        results_lock = threading.Lock()
        total_writers = stale_write_threads + authorized_write_threads
        barrier = threading.Barrier(total_writers) if total_writers > 0 else None

        def _run_stale(idx: int) -> None:
            if barrier is not None:
                barrier.wait()
            res = ledger.try_fenced_write(
                role_key=role_key,
                attempted_cid=shift_n_cid,
                attempted_rotation_seq=initial_rotation_seq,
                payload={"kind": "stale_write", "idx": idx},
                signature_alg=signature_alg,
            )
            with results_lock:
                stale_results.append(res)

        def _run_auth(idx: int) -> None:
            if barrier is not None:
                barrier.wait()
            res = ledger.try_fenced_write(
                role_key=role_key,
                attempted_cid=shift_n1_cid,
                attempted_rotation_seq=next_seq,
                payload={"kind": "auth_write", "idx": idx},
                signature_alg=signature_alg,
            )
            with results_lock:
                auth_results.append(res)

        threads: list[threading.Thread] = []
        for idx in range(stale_write_threads):
            t = threading.Thread(target=_run_stale, args=(idx,))
            threads.append(t)
        for idx in range(authorized_write_threads):
            t = threading.Thread(target=_run_auth, args=(idx,))
            threads.append(t)
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        stale_fenced = sum(1 for r in stale_results if not r.ok and r.error_code == STALE_LEADER_FENCED)
        auth_ok = sum(1 for r in auth_results if r.ok)

        # Concurrent inbox delivery across simulated partitions
        inbox_threads: list[threading.Thread] = []
        inbox_clobbers_rejected = 0
        inbox_lock = threading.Lock()

        def _deliver(idx: int) -> None:
            part = "partition-a" if idx % 2 == 0 else "partition-b"
            ledger.deliver_inbox_message(
                message_id=f"msg-{idx:04d}",
                role_key=role_key,
                sender_cid=shift_n1_cid,
                sender_rotation_seq=next_seq,
                recipient_role=role_key,
                payload={"seq": idx, "partition": part},
                signature_alg=signature_alg,
                partition_tag=part,
            )

        for idx in range(inbox_message_count):
            t = threading.Thread(target=_deliver, args=(idx,))
            inbox_threads.append(t)
        for t in inbox_threads:
            t.start()
        for t in inbox_threads:
            t.join()

        # Verify silent clobber is rejected on an existing message_id
        if inbox_message_count > 0:
            clobber = ledger.deliver_inbox_message(
                message_id="msg-0000",
                role_key=role_key,
                sender_cid=shift_n_cid,
                sender_rotation_seq=initial_rotation_seq,
                recipient_role=role_key,
                payload={"seq": 0, "tampered": True},
                signature_alg=signature_alg,
                partition_tag="partition-a",
            )
            with inbox_lock:
                if not clobber.ok and clobber.error_code == INBOX_CLOBBER_REJECTED:
                    inbox_clobbers_rejected += 1

        persisted_inbox = ledger.fetch_inbox_messages(role_key)
        inbox_delivered = len(persisted_inbox)
        inbox_dropped = max(0, inbox_message_count - inbox_delivered)

        active_holders = ledger.count_active_holders(role_key)
        split_brain_windows = max(0, active_holders - 1)

        ok = (
            not violations
            and stale_fenced == stale_write_threads
            and auth_ok == authorized_write_threads
            and split_brain_windows == 0
            and regressed_rejected
            and legacy_rejected
            and inbox_dropped == 0
        )
        error_code = "" if ok else SPLIT_BRAIN_DETECTED
        reason = LEASE_FAILOVER_OK if ok else "chaos_verification_failed"

        digest_payload = {
            "role_key": role_key,
            "shift_n_cid": shift_n_cid,
            "shift_n1_cid": shift_n1_cid,
            "initial_rotation_seq": initial_rotation_seq,
            "active_rotation_seq": next_seq,
            "stale_writes_attempted": stale_write_threads,
            "stale_writes_fenced": stale_fenced,
            "authorized_writes_succeeded": auth_ok,
            "split_brain_windows": split_brain_windows,
            "regressed_rebind_rejected": regressed_rejected,
            "legacy_alg_rejected": legacy_rejected,
            "inbox_expected": inbox_message_count,
            "inbox_delivered": inbox_delivered,
            "inbox_dropped": inbox_dropped,
            "inbox_clobbers_rejected": inbox_clobbers_rejected,
            "error_code": error_code,
        }
        digest = compute_failover_digest(digest_payload)

        return SplitBrainChaosResult(
            ok=ok,
            error_code=error_code,
            reason=reason,
            role_key=role_key,
            shift_n_cid=shift_n_cid,
            shift_n1_cid=shift_n1_cid,
            initial_rotation_seq=initial_rotation_seq,
            active_rotation_seq=next_seq,
            stale_writes_attempted=stale_write_threads,
            stale_writes_fenced=stale_fenced,
            authorized_writes_succeeded=auth_ok,
            split_brain_windows=split_brain_windows,
            regressed_rebind_rejected=regressed_rejected,
            legacy_alg_rejected=legacy_rejected,
            inbox_expected=inbox_message_count,
            inbox_delivered=inbox_delivered,
            inbox_dropped=inbox_dropped,
            inbox_clobbers_rejected=inbox_clobbers_rejected,
            digest_sha384=digest,
            verified_at_utc=verified_at,
            violations=violations,
        )
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
