"""Crash-safe append-only per-seat Tier B consent journal (XJ-3 / #7414).

Pure Python standard library implementation providing:
- Append-only JSONL persistence with ``flush()`` + ``os.fsync()`` durability.
- Monotonic sequence numbers starting at ``1``.
- SHA-256 hash chain over canonical JSON (``"0" * 64`` genesis ``prev_hash``).
- Fail-closed tamper detection for non-tail corruption or hash/seq mismatch.
- Safe tail recovery: a truncated/corrupt final trailing line is quarantined
  to ``<journal_path>.corrupt_tail`` (or ``quarantine_dir``), the live file is
  truncated back to the last valid byte offset with ``os.fsync()``, and valid
  history is preserved.
- Recursive metadata redaction for sensitive keys and raw byte payloads.
- Explicit Stage B (#5610) non-bypass guard on resume.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

GENESIS_PREV_HASH: str = "0" * 64

TIER_B_CATEGORIES: frozenset[str] = frozenset(
    {
        "payment",
        "external_post",
        "destructive_mutation",
        "login_mfa",
        "captcha_wall",
    }
)

_SENSITIVE_METADATA_KEYS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "cookie",
    "authorization",
    "api_key",
    "apikey",
    "card",
    "cvv",
    "cvc",
    "pan",
    "ssn",
    "private_key",
    "seed_phrase",
    "mnemonic",
    "credential",
    "screenshot",
    "capture",
    "image_bytes",
    "raw_pixels",
)


class SeatConsentState(str, Enum):
    """Per-seat Tier B consent lifecycle state."""

    ACTIVE = "active"
    PAUSED_PENDING_CONSENT = "paused_pending_consent"
    RESUMED_APPROVED = "resumed_approved"
    ABORTED_DENIED = "aborted_denied"


class ConsentJournalError(RuntimeError):
    """Base exception for Tier B consent journal errors."""


class JournalTamperError(ConsentJournalError):
    """Raised when non-tail corruption, sequence gap, or hash mismatch is found."""


class ConsentMismatchError(ConsentJournalError):
    """Raised when a resume or deny violates fail-closed consent invariants."""


@dataclass(frozen=True)
class JournalRecoveryReport:
    """Summary returned by :meth:`TierBConsentJournal.reload`."""

    journal_path: str
    valid_entries: int = 0
    had_truncated_tail: bool = False
    quarantine_path: str | None = None
    truncated_bytes: int = 0
    head_hash: str = GENESIS_PREV_HASH
    last_seq: int = 0


@dataclass(frozen=True)
class JournalEntry:
    """Single immutable hash-chained record in the Tier B consent journal."""

    seq: int
    event_type: str
    seat_id: str
    pause_id: str
    category: str
    state: str
    actor: str
    reason: str
    stage_b_paused: bool
    timestamp: str
    metadata: dict[str, Any]
    prev_hash: str
    entry_hash: str

    def payload_dict(self) -> dict[str, Any]:
        """Return canonical entry fields excluding ``entry_hash``."""
        return {
            "seq": self.seq,
            "event_type": self.event_type,
            "seat_id": self.seat_id,
            "pause_id": self.pause_id,
            "category": self.category,
            "state": self.state,
            "actor": self.actor,
            "reason": self.reason,
            "stage_b_paused": self.stage_b_paused,
            "timestamp": self.timestamp,
            "metadata": self.metadata,
            "prev_hash": self.prev_hash,
        }

    def to_dict(self) -> dict[str, Any]:
        """Return full JSON-serializable dict including ``entry_hash``."""
        data = self.payload_dict()
        data["entry_hash"] = self.entry_hash
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> JournalEntry:
        """Construct a :class:`JournalEntry` from a parsed JSON mapping."""
        required = (
            "seq",
            "event_type",
            "seat_id",
            "pause_id",
            "category",
            "state",
            "actor",
            "reason",
            "stage_b_paused",
            "timestamp",
            "metadata",
            "prev_hash",
            "entry_hash",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise JournalTamperError(f"Journal entry missing required fields: {missing}")
        if not isinstance(data["seq"], int) or isinstance(data["seq"], bool):
            raise JournalTamperError(f"Journal entry seq must be int, got {type(data['seq']).__name__}")
        if not isinstance(data["metadata"], dict):
            raise JournalTamperError("Journal entry metadata must be a dict")
        return cls(
            seq=data["seq"],
            event_type=str(data["event_type"]),
            seat_id=str(data["seat_id"]),
            pause_id=str(data["pause_id"]),
            category=str(data["category"]),
            state=str(data["state"]),
            actor=str(data["actor"]),
            reason=str(data["reason"]),
            stage_b_paused=bool(data["stage_b_paused"]),
            timestamp=str(data["timestamp"]),
            metadata=data["metadata"],
            prev_hash=str(data["prev_hash"]),
            entry_hash=str(data["entry_hash"]),
        )


@dataclass
class SeatRecord:
    """Latest reconstructed consent state for a single seat."""

    seat_id: str
    state: SeatConsentState = SeatConsentState.ACTIVE
    pause_id: str | None = None
    category: str | None = None
    stage_b_paused: bool = False
    approver: str | None = None
    last_actor: str = ""
    last_reason: str = ""
    last_seq: int = 0
    updated_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(tok in lowered for tok in _SENSITIVE_METADATA_KEYS)


def sanitize_metadata(metadata: Any) -> Any:
    """Recursively redact sensitive keys and raw byte payloads."""
    if isinstance(metadata, (bytes, bytearray)):
        return "[REDACTED_BYTES]"
    if isinstance(metadata, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in metadata.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                cleaned[key_str] = "[REDACTED]"
            else:
                cleaned[key_str] = sanitize_metadata(v)
        return cleaned
    if isinstance(metadata, list):
        return [sanitize_metadata(item) for item in metadata]
    if isinstance(metadata, tuple):
        return [sanitize_metadata(item) for item in metadata]
    if metadata is None or isinstance(metadata, (bool, int, float, str)):
        return metadata
    return str(metadata)


def _canonical_json(data: Mapping[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _compute_entry_hash(payload: Mapping[str, Any]) -> str:
    digest = hashlib.sha256(_canonical_json(payload).encode("utf-8"))
    return digest.hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_non_empty(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConsentMismatchError(f"{name} must be a non-empty string")
    return value.strip()


def _validate_category(category: str) -> str:
    if not isinstance(category, str) or category not in TIER_B_CATEGORIES:
        raise ConsentMismatchError(
            f"Unsupported Tier B category {category!r}; expected one of {sorted(TIER_B_CATEGORIES)}"
        )
    return category


class TierBConsentJournal:
    """Crash-safe append-only per-seat Tier B consent journal."""

    def __init__(
        self,
        journal_path: Path | str,
        *,
        quarantine_dir: Path | str | None = None,
    ) -> None:
        self.journal_path = Path(journal_path)
        self.quarantine_dir = Path(quarantine_dir) if quarantine_dir is not None else None
        self._lock = threading.Lock()
        self._entries: list[JournalEntry] = []
        self._seats: dict[str, SeatRecord] = {}
        self._head_hash: str = GENESIS_PREV_HASH
        self._last_seq: int = 0
        self.last_recovery_report: JournalRecoveryReport | None = None
        if self.journal_path.exists():
            self.last_recovery_report = self.reload()

    def _quarantine_tail_path(self) -> Path:
        if self.quarantine_dir is not None:
            self.quarantine_dir.mkdir(parents=True, exist_ok=True)
            return self.quarantine_dir / f"{self.journal_path.name}.corrupt_tail"
        return self.journal_path.with_name(f"{self.journal_path.name}.corrupt_tail")

    def _apply_entry_locked(self, entry: JournalEntry) -> None:
        self._entries.append(entry)
        self._head_hash = entry.entry_hash
        self._last_seq = entry.seq
        state = SeatConsentState(entry.state)
        approver = entry.actor if state == SeatConsentState.RESUMED_APPROVED else None
        self._seats[entry.seat_id] = SeatRecord(
            seat_id=entry.seat_id,
            state=state,
            pause_id=entry.pause_id,
            category=entry.category,
            stage_b_paused=entry.stage_b_paused,
            approver=approver,
            last_actor=entry.actor,
            last_reason=entry.reason,
            last_seq=entry.seq,
            updated_at=entry.timestamp,
            metadata=dict(entry.metadata),
        )

    def _append_entry_locked(
        self,
        *,
        event_type: str,
        seat_id: str,
        pause_id: str,
        category: str,
        state: SeatConsentState,
        actor: str,
        reason: str,
        stage_b_paused: bool,
        metadata: Mapping[str, Any] | None,
    ) -> JournalEntry:
        clean_meta = sanitize_metadata(metadata) if metadata is not None else {}
        if not isinstance(clean_meta, dict):
            clean_meta = {"value": clean_meta}

        seq = self._last_seq + 1
        prev_hash = self._head_hash
        timestamp = _utc_now_iso()
        payload: dict[str, Any] = {
            "seq": seq,
            "event_type": event_type,
            "seat_id": seat_id,
            "pause_id": pause_id,
            "category": category,
            "state": state.value,
            "actor": actor,
            "reason": reason,
            "stage_b_paused": bool(stage_b_paused),
            "timestamp": timestamp,
            "metadata": clean_meta,
            "prev_hash": prev_hash,
        }
        entry_hash = _compute_entry_hash(payload)
        entry = JournalEntry(
            seq=seq,
            event_type=event_type,
            seat_id=seat_id,
            pause_id=pause_id,
            category=category,
            state=state.value,
            actor=actor,
            reason=reason,
            stage_b_paused=bool(stage_b_paused),
            timestamp=timestamp,
            metadata=clean_meta,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )

        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        encoded = (_canonical_json(entry.to_dict()) + "\n").encode("utf-8")
        with self.journal_path.open("ab") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())

        self._apply_entry_locked(entry)
        return entry

    def reload(self) -> JournalRecoveryReport:
        """Reload and verify the JSONL journal from disk, quarantining a corrupt tail."""
        with self._lock:
            self._entries = []
            self._seats = {}
            self._head_hash = GENESIS_PREV_HASH
            self._last_seq = 0

            if not self.journal_path.exists():
                report = JournalRecoveryReport(journal_path=str(self.journal_path))
                self.last_recovery_report = report
                return report

            raw = self.journal_path.read_bytes()
            if not raw:
                report = JournalRecoveryReport(journal_path=str(self.journal_path))
                self.last_recovery_report = report
                return report

            lines = raw.splitlines(keepends=True)
            offset = 0
            last_valid_offset = 0
            had_truncated_tail = False
            quarantine_path_str: str | None = None
            truncated_bytes = 0

            expected_seq = 1
            expected_prev = GENESIS_PREV_HASH

            for idx, raw_line in enumerate(lines):
                is_last = idx == len(lines) - 1
                stripped = raw_line.strip()
                if not stripped:
                    if is_last:
                        last_valid_offset = offset + len(raw_line)
                    else:
                        raise JournalTamperError(
                            f"Unexpected blank non-tail line at line {idx + 1} in {self.journal_path}"
                        )
                    offset += len(raw_line)
                    continue

                try:
                    decoded = stripped.decode("utf-8")
                    obj = json.loads(decoded)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    if is_last:
                        tail_bytes = raw[last_valid_offset:]
                        qpath = self._quarantine_tail_path()
                        qpath.write_bytes(tail_bytes)
                        quarantine_path_str = str(qpath)
                        truncated_bytes = len(tail_bytes)
                        had_truncated_tail = True
                        with self.journal_path.open("r+b") as fh:
                            fh.truncate(last_valid_offset)
                            fh.flush()
                            os.fsync(fh.fileno())
                        break
                    raise JournalTamperError(
                        f"Corrupt non-tail JSON at line {idx + 1} in {self.journal_path}: {exc}"
                    ) from exc

                if not isinstance(obj, dict):
                    if is_last:
                        tail_bytes = raw[last_valid_offset:]
                        qpath = self._quarantine_tail_path()
                        qpath.write_bytes(tail_bytes)
                        quarantine_path_str = str(qpath)
                        truncated_bytes = len(tail_bytes)
                        had_truncated_tail = True
                        with self.journal_path.open("r+b") as fh:
                            fh.truncate(last_valid_offset)
                            fh.flush()
                            os.fsync(fh.fileno())
                        break
                    raise JournalTamperError(
                        f"Non-object JSON entry at line {idx + 1} in {self.journal_path}"
                    )

                entry = JournalEntry.from_dict(obj)
                if entry.seq != expected_seq:
                    raise JournalTamperError(
                        f"Sequence mismatch at line {idx + 1}: expected {expected_seq}, got {entry.seq}"
                    )
                if entry.prev_hash != expected_prev:
                    raise JournalTamperError(
                        f"prev_hash mismatch at seq {entry.seq}: expected {expected_prev}, got {entry.prev_hash}"
                    )
                computed = _compute_entry_hash(entry.payload_dict())
                if entry.entry_hash != computed:
                    raise JournalTamperError(
                        f"entry_hash mismatch at seq {entry.seq}: expected {computed}, got {entry.entry_hash}"
                    )

                self._apply_entry_locked(entry)
                expected_seq += 1
                expected_prev = entry.entry_hash
                offset += len(raw_line)
                last_valid_offset = offset

            report = JournalRecoveryReport(
                journal_path=str(self.journal_path),
                valid_entries=len(self._entries),
                had_truncated_tail=had_truncated_tail,
                quarantine_path=quarantine_path_str,
                truncated_bytes=truncated_bytes,
                head_hash=self._head_hash,
                last_seq=self._last_seq,
            )
            self.last_recovery_report = report
            return report

    def record_pause(
        self,
        seat_id: str,
        category: str,
        pause_id: str | None = None,
        reason: str = "",
        stage_b_paused: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> JournalEntry:
        """Record a Tier B pause for ``seat_id``."""
        clean_seat = _require_non_empty(seat_id, "seat_id")
        clean_cat = _validate_category(category)
        clean_pause_id = (
            _require_non_empty(pause_id, "pause_id") if pause_id is not None else uuid.uuid4().hex
        )
        with self._lock:
            return self._append_entry_locked(
                event_type="pause",
                seat_id=clean_seat,
                pause_id=clean_pause_id,
                category=clean_cat,
                state=SeatConsentState.PAUSED_PENDING_CONSENT,
                actor="system",
                reason=str(reason),
                stage_b_paused=bool(stage_b_paused),
                metadata=metadata,
            )

    def record_resume(
        self,
        seat_id: str,
        pause_id: str,
        category: str,
        approver: str,
        reason: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> JournalEntry:
        """Record an approved resume for a paused seat (fail-closed)."""
        clean_seat = _require_non_empty(seat_id, "seat_id")
        clean_pause_id = _require_non_empty(pause_id, "pause_id")
        clean_cat = _validate_category(category)
        clean_approver = _require_non_empty(approver, "approver")

        with self._lock:
            seat = self._seats.get(clean_seat)
            if seat is None or seat.state != SeatConsentState.PAUSED_PENDING_CONSENT:
                raise ConsentMismatchError(
                    f"Seat {clean_seat!r} is not in PAUSED_PENDING_CONSENT state"
                )
            if seat.stage_b_paused:
                raise ConsentMismatchError(
                    f"Seat {clean_seat!r} cannot be resumed while Stage B (#5610) is paused"
                )
            if seat.pause_id != clean_pause_id:
                raise ConsentMismatchError(
                    f"pause_id mismatch for seat {clean_seat!r}: expected {seat.pause_id!r}, got {clean_pause_id!r}"
                )
            if seat.category != clean_cat:
                raise ConsentMismatchError(
                    f"category mismatch for seat {clean_seat!r}: expected {seat.category!r}, got {clean_cat!r}"
                )
            return self._append_entry_locked(
                event_type="resume",
                seat_id=clean_seat,
                pause_id=clean_pause_id,
                category=clean_cat,
                state=SeatConsentState.RESUMED_APPROVED,
                actor=clean_approver,
                reason=str(reason),
                stage_b_paused=False,
                metadata=metadata,
            )

    def record_deny(
        self,
        seat_id: str,
        pause_id: str,
        category: str,
        actor: str = "human",
        reason: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> JournalEntry:
        """Record a denied/aborted Tier B pause for a paused seat."""
        clean_seat = _require_non_empty(seat_id, "seat_id")
        clean_pause_id = _require_non_empty(pause_id, "pause_id")
        clean_cat = _validate_category(category)
        clean_actor = _require_non_empty(actor, "actor")

        with self._lock:
            seat = self._seats.get(clean_seat)
            if seat is None or seat.state != SeatConsentState.PAUSED_PENDING_CONSENT:
                raise ConsentMismatchError(
                    f"Seat {clean_seat!r} is not in PAUSED_PENDING_CONSENT state"
                )
            if seat.pause_id != clean_pause_id:
                raise ConsentMismatchError(
                    f"pause_id mismatch for seat {clean_seat!r}: expected {seat.pause_id!r}, got {clean_pause_id!r}"
                )
            if seat.category != clean_cat:
                raise ConsentMismatchError(
                    f"category mismatch for seat {clean_seat!r}: expected {seat.category!r}, got {clean_cat!r}"
                )
            return self._append_entry_locked(
                event_type="deny",
                seat_id=clean_seat,
                pause_id=clean_pause_id,
                category=clean_cat,
                state=SeatConsentState.ABORTED_DENIED,
                actor=clean_actor,
                reason=str(reason),
                stage_b_paused=seat.stage_b_paused,
                metadata=metadata,
            )

    def get_seat_record(self, seat_id: str) -> SeatRecord | None:
        """Return the latest :class:`SeatRecord` for ``seat_id``, if any."""
        with self._lock:
            return self._seats.get(seat_id)

    def list_seat_records(self) -> dict[str, SeatRecord]:
        """Return a snapshot mapping of seat_id -> :class:`SeatRecord`."""
        with self._lock:
            return dict(self._seats)

    def entries(self) -> list[JournalEntry]:
        """Return a shallow copy of all verified journal entries."""
        with self._lock:
            return list(self._entries)

    def verify_chain(self) -> bool:
        """Verify monotonic sequence numbers and SHA-256 hash chain in memory."""
        with self._lock:
            expected_seq = 1
            expected_prev = GENESIS_PREV_HASH
            for entry in self._entries:
                if entry.seq != expected_seq:
                    return False
                if entry.prev_hash != expected_prev:
                    return False
                if entry.entry_hash != _compute_entry_hash(entry.payload_dict()):
                    return False
                expected_seq += 1
                expected_prev = entry.entry_hash
            return True

    def verify_pause_resume_proof(
        self,
        *,
        approver: str = "human_operator",
    ) -> dict[str, Any]:
        """Run the per-seat Tier-B pause/resume proof verifier and return its report dict."""
        from fractalpus.ghost_hands.tier_b_pause_resume_proof import (
            run_tier_b_pause_resume_proof,
        )

        return run_tier_b_pause_resume_proof(approver=approver).to_dict()


__all__ = [
    "GENESIS_PREV_HASH",
    "TIER_B_CATEGORIES",
    "ConsentJournalError",
    "ConsentMismatchError",
    "JournalEntry",
    "JournalRecoveryReport",
    "JournalTamperError",
    "SeatConsentState",
    "SeatRecord",
    "TierBConsentJournal",
    "sanitize_metadata",
]
