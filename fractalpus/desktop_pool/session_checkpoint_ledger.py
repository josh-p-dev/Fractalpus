"""Deterministic multi-seat session checkpoint ledger with SHA-256 hash chaining.

Pure Python 3.11+ standard library module with atomic JSON persistence via
``fractalpus.fs_atomic.atomic_write_json``. Records, verifies, lists, and replays
seat session checkpoints across lease epochs with zero invented concurrency caps.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.session_replay_verifier import (
    ChainedReplayStepDigest,
    ReplayStepSnapshot,
    ReplayVerificationResult,
    build_replay_digest_chain,
    verify_replay_determinism,
)
from fractalpus.fs_atomic import atomic_write_json

SESSION_CHECKPOINT_SCHEMA = "SeatSessionCheckpointV1"
SESSION_CHECKPOINT_LEDGER_SCHEMA = "SeatSessionCheckpointLedgerV1"

__all__ = [
    "SESSION_CHECKPOINT_LEDGER_SCHEMA",
    "SESSION_CHECKPOINT_SCHEMA",
    "CheckpointIntegrityReport",
    "SeatCheckpointRecord",
    "SessionCheckpointLedger",
    "canonical_json_bytes",
    "compute_checkpoint_entry_hash",
    "compute_sha256_hex",
]


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` into deterministic canonical UTF-8 JSON bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def compute_sha256_hex(payload: Any) -> str:
    """Return the lowercase SHA-256 hex digest of ``canonical_json_bytes(payload)``."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def compute_checkpoint_entry_hash(fields: Mapping[str, Any]) -> str:
    """Compute the canonical SHA-256 hash of a checkpoint record excluding ``entry_hash``."""
    body = {k: v for k, v in fields.items() if k != "entry_hash"}
    return compute_sha256_hex(body)


def _deterministic_checkpoint_id(
    *,
    seat_id: str,
    lease_id: str,
    epoch: int,
    sequence: int,
    entry_hash: str,
) -> str:
    seed = f"{seat_id}|{lease_id}|{epoch}|{sequence}|{entry_hash}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return f"ckpt-{digest}"


@dataclass(frozen=True)
class SeatCheckpointRecord:
    """Immutable, hash-chained checkpoint entry for a seat session."""

    schema: str
    checkpoint_id: str
    seat_id: str
    lease_id: str
    holder_cid: str
    resource_kind: str
    epoch: int
    sequence: int
    recorded_at_ms: int
    status: str
    reason: str = ""
    state: dict[str, Any] = field(default_factory=dict)
    state_hash: str = ""
    prev_hash: str = ""
    entry_hash: str = ""

    def hash_payload(self) -> dict[str, Any]:
        """Return the dict covered by ``entry_hash``."""
        return {
            "schema": self.schema,
            "seat_id": self.seat_id,
            "lease_id": self.lease_id,
            "holder_cid": self.holder_cid,
            "resource_kind": self.resource_kind,
            "epoch": int(self.epoch),
            "sequence": int(self.sequence),
            "recorded_at_ms": int(self.recorded_at_ms),
            "status": self.status,
            "reason": self.reason,
            "state": self.state,
            "state_hash": self.state_hash,
            "prev_hash": self.prev_hash,
        }

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        payload = self.hash_payload()
        payload["checkpoint_id"] = self.checkpoint_id
        payload["entry_hash"] = self.entry_hash
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SeatCheckpointRecord:
        """Construct a ``SeatCheckpointRecord`` from a mapping."""
        raw_state = raw.get("state")
        state = dict(raw_state) if isinstance(raw_state, Mapping) else {}
        return cls(
            schema=str(raw.get("schema", SESSION_CHECKPOINT_SCHEMA)),
            checkpoint_id=str(raw.get("checkpoint_id", "")),
            seat_id=str(raw.get("seat_id", "")),
            lease_id=str(raw.get("lease_id", "")),
            holder_cid=str(raw.get("holder_cid", "")),
            resource_kind=str(raw.get("resource_kind", "lock")),
            epoch=int(raw.get("epoch", 0)),
            sequence=int(raw.get("sequence", 0)),
            recorded_at_ms=int(raw.get("recorded_at_ms", 0)),
            status=str(raw.get("status", "")),
            reason=str(raw.get("reason", "")),
            state=state,
            state_hash=str(raw.get("state_hash", "")),
            prev_hash=str(raw.get("prev_hash", "")),
            entry_hash=str(raw.get("entry_hash", "")),
        )

    def verify_integrity(self, *, expected_prev_hash: str | None = None) -> tuple[bool, str]:
        """Verify ``state_hash``, ``entry_hash``, and optional ``prev_hash`` chain link."""
        expected_state_hash = compute_sha256_hex(self.state)
        if self.state_hash != expected_state_hash:
            return False, "state_hash_mismatch"

        if expected_prev_hash is not None and self.prev_hash != expected_prev_hash:
            return False, "prev_hash_mismatch"

        expected_entry_hash = compute_checkpoint_entry_hash(self.hash_payload())
        if self.entry_hash != expected_entry_hash:
            return False, "entry_hash_mismatch"

        return True, ""


@dataclass(frozen=True)
class CheckpointIntegrityReport:
    """Summary of integrity verification across a checkpoint ledger."""

    ok: bool
    checked: int
    valid: int
    invalid: int
    errors: list[dict[str, str]]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return {
            "ok": self.ok,
            "checked": self.checked,
            "valid": self.valid,
            "invalid": self.invalid,
            "errors": [dict(err) for err in self.errors],
        }


class SessionCheckpointLedger:
    """Deterministic append-only ledger for multi-seat session checkpoints."""

    def __init__(
        self,
        ledger_path: str | Path | None = None,
        *,
        entries: list[SeatCheckpointRecord] | None = None,
    ) -> None:
        self.ledger_path: Path | None = Path(ledger_path) if ledger_path is not None else None
        self._entries: list[SeatCheckpointRecord] = list(entries) if entries else []

    def __len__(self) -> int:
        return len(self._entries)

    def record(
        self,
        *,
        seat_id: str,
        lease_id: str,
        holder_cid: str,
        resource_kind: str = "lock",
        epoch: int = 0,
        recorded_at_ms: int = 0,
        status: str = "active",
        reason: str = "",
        state: Mapping[str, Any] | None = None,
        persist: bool = True,
    ) -> SeatCheckpointRecord:
        """Append a deterministic hash-chained checkpoint entry to the ledger."""
        normalized_state = dict(state) if state is not None else {}
        state_hash = compute_sha256_hex(normalized_state)
        prev_hash = self._entries[-1].entry_hash if self._entries else ""
        sequence = len(self._entries)

        hash_payload: dict[str, Any] = {
            "schema": SESSION_CHECKPOINT_SCHEMA,
            "seat_id": str(seat_id),
            "lease_id": str(lease_id),
            "holder_cid": str(holder_cid),
            "resource_kind": str(resource_kind),
            "epoch": int(epoch),
            "sequence": sequence,
            "recorded_at_ms": int(recorded_at_ms),
            "status": str(status),
            "reason": str(reason),
            "state": normalized_state,
            "state_hash": state_hash,
            "prev_hash": prev_hash,
        }
        entry_hash = compute_checkpoint_entry_hash(hash_payload)
        checkpoint_id = _deterministic_checkpoint_id(
            seat_id=str(seat_id),
            lease_id=str(lease_id),
            epoch=int(epoch),
            sequence=sequence,
            entry_hash=entry_hash,
        )
        record = SeatCheckpointRecord(
            schema=SESSION_CHECKPOINT_SCHEMA,
            checkpoint_id=checkpoint_id,
            seat_id=str(seat_id),
            lease_id=str(lease_id),
            holder_cid=str(holder_cid),
            resource_kind=str(resource_kind),
            epoch=int(epoch),
            sequence=sequence,
            recorded_at_ms=int(recorded_at_ms),
            status=str(status),
            reason=str(reason),
            state=normalized_state,
            state_hash=state_hash,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
        self._entries.append(record)
        if persist and self.ledger_path is not None:
            self.save(self.ledger_path)
        return record

    def verify(self) -> CheckpointIntegrityReport:
        """Verify hash integrity and prev_hash chain continuity for all entries."""
        errors: list[dict[str, str]] = []
        valid = 0
        expected_prev = ""
        for entry in self._entries:
            ok, err = entry.verify_integrity(expected_prev_hash=expected_prev)
            if ok:
                valid += 1
            else:
                errors.append(
                    {
                        "checkpoint_id": entry.checkpoint_id,
                        "sequence": str(entry.sequence),
                        "error": err,
                    }
                )
            expected_prev = entry.entry_hash
        return CheckpointIntegrityReport(
            ok=len(errors) == 0,
            checked=len(self._entries),
            valid=valid,
            invalid=len(errors),
            errors=errors,
        )

    def list_checkpoints(
        self,
        *,
        seat_id: str | None = None,
        lease_id: str | None = None,
        epoch: int | None = None,
        status: str | None = None,
    ) -> list[SeatCheckpointRecord]:
        """Return checkpoints matching the provided filters in ledger order."""
        results: list[SeatCheckpointRecord] = []
        for entry in self._entries:
            if seat_id is not None and entry.seat_id != seat_id:
                continue
            if lease_id is not None and entry.lease_id != lease_id:
                continue
            if epoch is not None and entry.epoch != epoch:
                continue
            if status is not None and entry.status != status:
                continue
            results.append(entry)
        return results

    def latest_valid(
        self,
        seat_id: str,
        *,
        epoch: int | None = None,
    ) -> SeatCheckpointRecord | None:
        """Return the latest integrity-verified checkpoint for ``seat_id``."""
        expected_prev = ""
        latest: SeatCheckpointRecord | None = None
        for entry in self._entries:
            ok, _ = entry.verify_integrity(expected_prev_hash=expected_prev)
            expected_prev = entry.entry_hash
            if not ok:
                continue
            if entry.seat_id != seat_id:
                continue
            if epoch is not None and entry.epoch != epoch:
                continue
            latest = entry
        return latest

    def replay(
        self,
        seat_id: str,
        *,
        from_epoch: int | None = None,
        to_epoch: int | None = None,
    ) -> list[SeatCheckpointRecord]:
        """Return ordered integrity-verified checkpoints for deterministic seat replay."""
        expected_prev = ""
        replayed: list[SeatCheckpointRecord] = []
        for entry in self._entries:
            ok, _ = entry.verify_integrity(expected_prev_hash=expected_prev)
            expected_prev = entry.entry_hash
            if not ok:
                continue
            if entry.seat_id != seat_id:
                continue
            if from_epoch is not None and entry.epoch < from_epoch:
                continue
            if to_epoch is not None and entry.epoch > to_epoch:
                continue
            replayed.append(entry)
        return replayed

    def build_frame_replay_chain(
        self,
        steps: Sequence[ReplayStepSnapshot],
    ) -> list[ChainedReplayStepDigest]:
        """Build a CNSA 2.0 SHA-384 replay digest chain for frame/UIA snapshots."""
        return build_replay_digest_chain(steps)

    def verify_replay_steps(
        self,
        golden_chain: Sequence[ChainedReplayStepDigest],
        candidate_steps: Sequence[ReplayStepSnapshot],
    ) -> ReplayVerificationResult:
        """Verify candidate frame/UIA replay steps against a golden SHA-384 chain."""
        return verify_replay_determinism(golden_chain, candidate_steps)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the ledger to a deterministic JSON-compatible dict."""
        return {
            "schema": SESSION_CHECKPOINT_LEDGER_SCHEMA,
            "count": len(self._entries),
            "entries": [entry.to_dict() for entry in self._entries],
        }

    def save(self, path: str | Path | None = None) -> Path:
        """Atomically persist the ledger via ``fractalpus.fs_atomic.atomic_write_json``."""
        target = Path(path) if path is not None else self.ledger_path
        if target is None:
            raise ValueError("ledger_path is required to save SessionCheckpointLedger")
        atomic_write_json(target, self.to_dict(), indent=2, sort_keys=True)
        return target

    @classmethod
    def load(cls, path: str | Path) -> SessionCheckpointLedger:
        """Load a ledger from disk without modifying or sanitizing tampered entries."""
        target = Path(path)
        payload = json.loads(target.read_text(encoding="utf-8"))
        raw_entries = payload.get("entries", []) if isinstance(payload, Mapping) else []
        entries = [
            SeatCheckpointRecord.from_dict(item)
            for item in raw_entries
            if isinstance(item, Mapping)
        ]
        return cls(ledger_path=target, entries=entries)
