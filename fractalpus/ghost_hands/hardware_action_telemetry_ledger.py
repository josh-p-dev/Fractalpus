"""Canon Law 1 Generic Hardware Action Telemetry Ledger (AS-2, Issue #8070).

Records an immutable, tamper-evident SHA-256 hash-chained ledger of genuine OS
hardware input provenance receipts (mouse move/click/drag/scroll, key press/chord,
scancode, send-input) across isolated desktop seats.

Invariants:
- 100% pure-Python stdlib; zero third-party runtime dependencies.
- Strictly app-agnostic: zero hardcoded vendor or application names.
- Fail-closed Canon Law 1 enforcement: every event is validated through
  :func:`check_hardware_input_purity` before append; any non-hardware or
  hollowing bypass event raises :class:`NonHardwareActionRejectedError` and
  is never recorded as a verified receipt.
- Atomic persistence via :func:`fractalpus.fs_atomic.atomic_write_json`.
- Honest verification labeling: ``verification_mode`` is ``"live_verified"``
  ONLY when ``is_live_hardware`` is ``True``; otherwise ``"unit_verified"``.
- Safe parameter hashing: raw action parameters are never persisted; only a
  deterministic SHA-256 ``params_digest`` is stored.
- Zero ``INVENTED_CAP`` concurrency constants and zero machine-local paths.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.ghost_hands.hardware_choreographer import (
    VALID_HARDWARE_INPUT_KINDS,
    check_hardware_input_purity,
)
from fractalpus.ghost_hands.hardware_telemetry_integrity_verifier import (
    SHA384_GENESIS_DIGEST,
    HardwareTelemetryEntry,
    TelemetryIntegrityReceipt,
    build_chained_telemetry_entry,
    verify_hardware_telemetry_integrity,
)

__all__ = [
    "GENESIS_DIGEST",
    "LEDGER_SCHEMA_VERSION",
    "HardwareActionReceipt",
    "HardwareActionTelemetryLedger",
    "NonHardwareActionRejectedError",
    "TelemetryLedgerError",
    "hash_action_params",
]

LEDGER_SCHEMA_VERSION: str = "1.0"
GENESIS_DIGEST: str = "0" * 64


class TelemetryLedgerError(RuntimeError):
    """Base error for hardware action telemetry ledger operations."""


class NonHardwareActionRejectedError(TelemetryLedgerError):
    """Raised fail-closed when a non-hardware or bypass action is submitted."""

    def __init__(self, message: str, *, matched_rules: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.matched_rules = matched_rules


def hash_action_params(params: Mapping[str, Any] | None) -> str:
    """Return a deterministic SHA-256 hex digest of action parameters without storing secrets."""
    canonical = json.dumps(
        dict(params) if params is not None else {},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _compute_receipt_digest(
    *,
    sequence: int,
    prev_digest: str,
    timestamp_utc: str,
    session_id: str,
    seat_id: str,
    track: str,
    desktop_lease_id: str,
    step_id: str,
    input_kind: str,
    is_live_hardware: bool,
    verification_mode: str,
    isolated_desktop: bool,
    focus_steal_allowed: bool,
    status: str,
    elapsed_ms: float,
    params_digest: str,
) -> str:
    payload = {
        "sequence": sequence,
        "prev_digest": prev_digest,
        "timestamp_utc": timestamp_utc,
        "session_id": session_id,
        "seat_id": seat_id,
        "track": track,
        "desktop_lease_id": desktop_lease_id,
        "step_id": step_id,
        "input_kind": input_kind,
        "is_live_hardware": is_live_hardware,
        "verification_mode": verification_mode,
        "isolated_desktop": isolated_desktop,
        "focus_steal_allowed": focus_steal_allowed,
        "status": status,
        "elapsed_ms": round(elapsed_ms, 3),
        "params_digest": params_digest,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class HardwareActionReceipt:
    """Immutable provenance receipt for a single genuine OS hardware input event."""

    sequence: int
    prev_digest: str
    receipt_digest: str
    timestamp_utc: str
    session_id: str
    seat_id: str
    track: str
    desktop_lease_id: str
    step_id: str
    input_kind: str
    is_live_hardware: bool
    verification_mode: str
    isolated_desktop: bool
    focus_steal_allowed: bool
    status: str
    elapsed_ms: float
    params_digest: str

    def compute_digest(self) -> str:
        """Recompute the SHA-256 chain digest for tamper detection."""
        return _compute_receipt_digest(
            sequence=self.sequence,
            prev_digest=self.prev_digest,
            timestamp_utc=self.timestamp_utc,
            session_id=self.session_id,
            seat_id=self.seat_id,
            track=self.track,
            desktop_lease_id=self.desktop_lease_id,
            step_id=self.step_id,
            input_kind=self.input_kind,
            is_live_hardware=self.is_live_hardware,
            verification_mode=self.verification_mode,
            isolated_desktop=self.isolated_desktop,
            focus_steal_allowed=self.focus_steal_allowed,
            status=self.status,
            elapsed_ms=self.elapsed_ms,
            params_digest=self.params_digest,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "prev_digest": self.prev_digest,
            "receipt_digest": self.receipt_digest,
            "timestamp_utc": self.timestamp_utc,
            "session_id": self.session_id,
            "seat_id": self.seat_id,
            "track": self.track,
            "desktop_lease_id": self.desktop_lease_id,
            "step_id": self.step_id,
            "input_kind": self.input_kind,
            "is_live_hardware": self.is_live_hardware,
            "verification_mode": self.verification_mode,
            "isolated_desktop": self.isolated_desktop,
            "focus_steal_allowed": self.focus_steal_allowed,
            "status": self.status,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "params_digest": self.params_digest,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HardwareActionReceipt:
        return cls(
            sequence=int(data["sequence"]),
            prev_digest=str(data["prev_digest"]),
            receipt_digest=str(data["receipt_digest"]),
            timestamp_utc=str(data["timestamp_utc"]),
            session_id=str(data["session_id"]),
            seat_id=str(data["seat_id"]),
            track=str(data["track"]),
            desktop_lease_id=str(data["desktop_lease_id"]),
            step_id=str(data["step_id"]),
            input_kind=str(data["input_kind"]),
            is_live_hardware=bool(data["is_live_hardware"]),
            verification_mode=str(data["verification_mode"]),
            isolated_desktop=bool(data["isolated_desktop"]),
            focus_steal_allowed=bool(data["focus_steal_allowed"]),
            status=str(data["status"]),
            elapsed_ms=float(data["elapsed_ms"]),
            params_digest=str(data["params_digest"]),
        )


class HardwareActionTelemetryLedger:
    """Append-only, hash-chained OS hardware input provenance telemetry ledger."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        receipts: Sequence[HardwareActionReceipt] = (),
    ) -> None:
        self._path: Path | None = Path(path) if path is not None else None
        self._receipts: list[HardwareActionReceipt] = list(receipts)

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def receipts(self) -> tuple[HardwareActionReceipt, ...]:
        return tuple(self._receipts)

    def __len__(self) -> int:
        return len(self._receipts)

    def append(
        self,
        *,
        session_id: str,
        seat_id: str,
        track: str,
        desktop_lease_id: str,
        step_id: str,
        input_kind: str,
        is_live_hardware: bool,
        isolated_desktop: bool = True,
        focus_steal_allowed: bool = False,
        status: str = "verified",
        elapsed_ms: float = 0.0,
        params: Mapping[str, Any] | None = None,
        params_digest: str | None = None,
        command: str = "",
        backend: str = "sendinput",
        metadata: Mapping[str, Any] | None = None,
        timestamp_utc: str | None = None,
        persist: bool = True,
    ) -> HardwareActionReceipt:
        """Validate a hardware input event fail-closed and append a chained receipt."""
        normalized_kind = input_kind.strip().lower()
        violations = check_hardware_input_purity(
            kind=normalized_kind,
            command=command,
            backend=backend,
            metadata={
                **(dict(metadata) if metadata else {}),
                **(dict(params) if params else {}),
            },
        )
        if normalized_kind not in VALID_HARDWARE_INPUT_KINDS and not violations:
            violations = (f"invalid_hardware_kind:{normalized_kind or 'empty'}",)
        if violations:
            raise NonHardwareActionRejectedError(
                f"Rejected non-hardware or bypass action for step_id={step_id!r}: {', '.join(violations)}",
                matched_rules=violations,
            )

        sequence = len(self._receipts)
        prev_digest = self._receipts[-1].receipt_digest if self._receipts else GENESIS_DIGEST
        ts = timestamp_utc if timestamp_utc is not None else _utc_now_iso()
        verification_mode = "live_verified" if bool(is_live_hardware) else "unit_verified"
        digest_of_params = params_digest if params_digest is not None else hash_action_params(params)
        rounded_elapsed = round(float(elapsed_ms), 3)

        receipt_digest = _compute_receipt_digest(
            sequence=sequence,
            prev_digest=prev_digest,
            timestamp_utc=ts,
            session_id=session_id,
            seat_id=seat_id,
            track=track,
            desktop_lease_id=desktop_lease_id,
            step_id=step_id,
            input_kind=normalized_kind,
            is_live_hardware=bool(is_live_hardware),
            verification_mode=verification_mode,
            isolated_desktop=bool(isolated_desktop),
            focus_steal_allowed=bool(focus_steal_allowed),
            status=status,
            elapsed_ms=rounded_elapsed,
            params_digest=digest_of_params,
        )

        receipt = HardwareActionReceipt(
            sequence=sequence,
            prev_digest=prev_digest,
            receipt_digest=receipt_digest,
            timestamp_utc=ts,
            session_id=session_id,
            seat_id=seat_id,
            track=track,
            desktop_lease_id=desktop_lease_id,
            step_id=step_id,
            input_kind=normalized_kind,
            is_live_hardware=bool(is_live_hardware),
            verification_mode=verification_mode,
            isolated_desktop=bool(isolated_desktop),
            focus_steal_allowed=bool(focus_steal_allowed),
            status=status,
            elapsed_ms=rounded_elapsed,
            params_digest=digest_of_params,
        )
        self._receipts.append(receipt)
        if persist and self._path is not None:
            self.persist(self._path)
        return receipt

    def verify_chain(self) -> bool:
        """Verify sequential indices, prev_digest linkage, and SHA-256 digests."""
        expected_prev = GENESIS_DIGEST
        for idx, receipt in enumerate(self._receipts):
            if receipt.sequence != idx:
                return False
            if receipt.prev_digest != expected_prev:
                return False
            if receipt.receipt_digest != receipt.compute_digest():
                return False
            expected_mode = "live_verified" if receipt.is_live_hardware else "unit_verified"
            if receipt.verification_mode != expected_mode:
                return False
            expected_prev = receipt.receipt_digest
        return True

    def to_sha384_entries(self) -> tuple[HardwareTelemetryEntry, ...]:
        """Project ledger receipts into a SHA-384 hash-chained sequence for integrity verification."""
        entries: list[HardwareTelemetryEntry] = []
        prev_hash = SHA384_GENESIS_DIGEST
        for idx, receipt in enumerate(self._receipts):
            entry = build_chained_telemetry_entry(
                sequence=idx,
                prev_hash=prev_hash,
                timestamp_utc=receipt.timestamp_utc,
                action_kind=receipt.input_kind,
                session_id=receipt.session_id,
                seat_id=receipt.seat_id,
                step_id=receipt.step_id,
                is_live_hardware=receipt.is_live_hardware,
                verification_mode=receipt.verification_mode,
                params_digest=receipt.params_digest,
                metadata={
                    "track": receipt.track,
                    "desktop_lease_id": receipt.desktop_lease_id,
                    "status": receipt.status,
                    "sha256_receipt_digest": receipt.receipt_digest,
                },
            )
            entries.append(entry)
            prev_hash = entry.entry_hash
        return tuple(entries)

    def verify_sha384_integrity(self, *, allow_empty: bool = False) -> TelemetryIntegrityReceipt:
        """Verify the ledger's projected SHA-384 chain and Canon Law 1 purity fail-closed."""
        raw_entries: list[HardwareTelemetryEntry | dict[str, Any]] = []
        prev_hash = SHA384_GENESIS_DIGEST
        expected_prev_sha256 = GENESIS_DIGEST
        for idx, receipt in enumerate(self._receipts):
            entry = build_chained_telemetry_entry(
                sequence=idx,
                prev_hash=prev_hash,
                timestamp_utc=receipt.timestamp_utc,
                action_kind=receipt.input_kind,
                session_id=receipt.session_id,
                seat_id=receipt.seat_id,
                step_id=receipt.step_id,
                is_live_hardware=receipt.is_live_hardware,
                verification_mode=receipt.verification_mode,
                params_digest=receipt.params_digest,
                metadata={
                    "track": receipt.track,
                    "desktop_lease_id": receipt.desktop_lease_id,
                    "status": receipt.status,
                    "sha256_receipt_digest": receipt.receipt_digest,
                },
            )
            chain_ok = (
                receipt.sequence == idx
                and receipt.prev_digest == expected_prev_sha256
                and receipt.receipt_digest == receipt.compute_digest()
            )
            if not chain_ok:
                tampered = entry.to_dict()
                tampered["entry_hash"] = "f" * 96
                raw_entries.append(tampered)
            else:
                raw_entries.append(entry)
            prev_hash = entry.entry_hash
            expected_prev_sha256 = receipt.receipt_digest
        return verify_hardware_telemetry_integrity(
            raw_entries,
            genesis_hash=SHA384_GENESIS_DIGEST,
            allow_empty=allow_empty,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "genesis_digest": GENESIS_DIGEST,
            "count": len(self._receipts),
            "receipts": [receipt.to_dict() for receipt in self._receipts],
        }

    def persist(self, path: Path | str | None = None) -> Path:
        """Atomically persist the ledger JSON using :func:`atomic_write_json`."""
        target = Path(path) if path is not None else self._path
        if target is None:
            raise TelemetryLedgerError("No target path configured for telemetry ledger persistence.")
        atomic_write_json(target, self.to_dict())
        return target

    @classmethod
    def from_file(cls, path: Path | str) -> HardwareActionTelemetryLedger:
        """Load a persisted telemetry ledger from JSON on disk."""
        target = Path(path)
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise TelemetryLedgerError(f"Telemetry ledger at {target} must be a JSON object.")
        entries = raw.get("receipts", ())
        if not isinstance(entries, list):
            raise TelemetryLedgerError(f"Telemetry ledger at {target} has non-list 'receipts'.")
        receipts = tuple(HardwareActionReceipt.from_dict(item) for item in entries)
        return cls(path=target, receipts=receipts)

    @classmethod
    def load(cls, path: Path | str) -> HardwareActionTelemetryLedger:
        """Alias for :meth:`from_file`."""
        return cls.from_file(path)
