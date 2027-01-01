"""Canon Law 1 Hardware-Action Telemetry SHA-384 Integrity & Zero-Bypass Verifier (GF-1, Issue #9089).

Pure Python 3.10+ standard-library verifier enforcing:
- Sequential SHA-384 hash-chain continuity across hardware telemetry entries
  (detects modified fields, dropped/reordered entries, and broken chain links).
- Canon Law 1 fail-closed blocking of banned bypass/hollowing actions
  (``WM_SETTEXT``, ``bpy``, ``fluidsynth``, ``Runtime.evaluate``,
  headless CLI render bypasses, ``curl``, ``urllib``, private OSC/RPC bypasses, etc.)
  by reusing :func:`fractalpus.ghost_hands.hardware_choreographer.check_hardware_input_purity`.
- Honest verification labeling (``live_verified`` iff ``is_live_hardware`` is True,
  otherwise ``unit_verified``).
- Fail-closed handling of empty or malformed inputs with exact entry index and
  structured violation code.

Invariants:
- 100% pure-Python stdlib; zero third-party runtime dependencies.
- Zero Stage B (#5610) touches.
- Zero ``INVENTED_CAP`` concurrency constants.
- Zero machine-local paths or secrets.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.ghost_hands.hardware_choreographer import (
    VALID_HARDWARE_INPUT_KINDS,
    check_hardware_input_purity,
)

__all__ = [
    "HASH_ALGORITHM",
    "INTEGRITY_VERIFIER_SCHEMA_VERSION",
    "SHA384_GENESIS_DIGEST",
    "HardwareTelemetryEntry",
    "TelemetryIntegrityReceipt",
    "TelemetryIntegrityViolation",
    "build_chained_telemetry_entry",
    "compute_telemetry_entry_sha384",
    "verify_hardware_telemetry_integrity",
]

INTEGRITY_VERIFIER_SCHEMA_VERSION: str = "1.0"
HASH_ALGORITHM: str = "sha384"
SHA384_HEX_LENGTH: int = 96
SHA384_GENESIS_DIGEST: str = "0" * SHA384_HEX_LENGTH

_VALID_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")
_REQUIRED_ENTRY_FIELDS: tuple[str, ...] = (
    "sequence",
    "prev_hash",
    "entry_hash",
    "timestamp_utc",
    "action_kind",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_metadata(metadata: Mapping[str, Any] | Sequence[tuple[str, str]] | None) -> tuple[tuple[str, str], ...]:
    if metadata is None:
        return ()
    if isinstance(metadata, Mapping):
        return tuple(sorted((str(k), str(v)) for k, v in metadata.items()))
    return tuple(sorted((str(k), str(v)) for k, v in metadata))


def _is_valid_sha384_hex(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != SHA384_HEX_LENGTH:
        return False
    return all(ch in _VALID_HEX_CHARS for ch in value)


def compute_telemetry_entry_sha384(
    *,
    sequence: int,
    prev_hash: str,
    timestamp_utc: str,
    action_kind: str,
    command: str = "",
    backend: str = "sendinput",
    session_id: str = "",
    seat_id: str = "",
    step_id: str = "",
    is_live_hardware: bool = False,
    verification_mode: str = "unit_verified",
    params_digest: str = "",
    metadata: Mapping[str, Any] | Sequence[tuple[str, str]] | None = None,
) -> str:
    """Compute the deterministic SHA-384 hex digest for a telemetry entry payload."""
    normalized_meta = _normalize_metadata(metadata)
    payload = {
        "sequence": sequence,
        "prev_hash": prev_hash,
        "timestamp_utc": timestamp_utc,
        "action_kind": action_kind,
        "command": command,
        "backend": backend,
        "session_id": session_id,
        "seat_id": seat_id,
        "step_id": step_id,
        "is_live_hardware": bool(is_live_hardware),
        "verification_mode": verification_mode,
        "params_digest": params_digest,
        "metadata": [list(pair) for pair in normalized_meta],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(encoded).hexdigest()


@dataclass(frozen=True)
class TelemetryIntegrityViolation:
    """Structured violation emitted when integrity or Canon Law 1 verification fails."""

    entry_index: int
    code: str
    message: str
    matched_rules: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_index": self.entry_index,
            "code": self.code,
            "message": self.message,
            "matched_rules": list(self.matched_rules),
        }


@dataclass(frozen=True)
class HardwareTelemetryEntry:
    """Immutable SHA-384 hash-chained hardware-action telemetry entry."""

    sequence: int
    prev_hash: str
    entry_hash: str
    timestamp_utc: str
    action_kind: str
    command: str = ""
    backend: str = "sendinput"
    session_id: str = ""
    seat_id: str = ""
    step_id: str = ""
    is_live_hardware: bool = False
    verification_mode: str = "unit_verified"
    params_digest: str = ""
    metadata: tuple[tuple[str, str], ...] = ()

    def compute_hash(self) -> str:
        """Recompute the SHA-384 digest over all entry fields excluding ``entry_hash``."""
        return compute_telemetry_entry_sha384(
            sequence=self.sequence,
            prev_hash=self.prev_hash,
            timestamp_utc=self.timestamp_utc,
            action_kind=self.action_kind,
            command=self.command,
            backend=self.backend,
            session_id=self.session_id,
            seat_id=self.seat_id,
            step_id=self.step_id,
            is_live_hardware=self.is_live_hardware,
            verification_mode=self.verification_mode,
            params_digest=self.params_digest,
            metadata=self.metadata,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "timestamp_utc": self.timestamp_utc,
            "action_kind": self.action_kind,
            "command": self.command,
            "backend": self.backend,
            "session_id": self.session_id,
            "seat_id": self.seat_id,
            "step_id": self.step_id,
            "is_live_hardware": self.is_live_hardware,
            "verification_mode": self.verification_mode,
            "params_digest": self.params_digest,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HardwareTelemetryEntry:
        """Parse a telemetry entry mapping strictly, raising ValueError/TypeError if malformed."""
        if not isinstance(data, Mapping):
            raise TypeError("Telemetry entry must be a mapping.")
        missing = [field for field in _REQUIRED_ENTRY_FIELDS if field not in data]
        if missing:
            raise ValueError(f"Missing required telemetry entry fields: {', '.join(missing)}")

        raw_seq = data["sequence"]
        if isinstance(raw_seq, bool) or not isinstance(raw_seq, int):
            raise TypeError("Telemetry entry 'sequence' must be an integer.")

        raw_prev = data["prev_hash"]
        raw_hash = data["entry_hash"]
        raw_ts = data["timestamp_utc"]
        raw_kind = data["action_kind"]
        if not all(isinstance(val, str) for val in (raw_prev, raw_hash, raw_ts, raw_kind)):
            raise ValueError("Telemetry entry hash, timestamp, and action_kind fields must be strings.")

        raw_is_live = data.get("is_live_hardware", False)
        if not isinstance(raw_is_live, bool):
            raise TypeError("Telemetry entry 'is_live_hardware' must be a boolean.")

        raw_meta = data.get("metadata")
        if raw_meta is not None and not isinstance(raw_meta, Mapping):
            raise ValueError("Telemetry entry 'metadata' must be a mapping when provided.")

        return cls(
            sequence=raw_seq,
            prev_hash=raw_prev,
            entry_hash=raw_hash,
            timestamp_utc=raw_ts,
            action_kind=raw_kind,
            command=str(data.get("command", "")),
            backend=str(data.get("backend", "sendinput")),
            session_id=str(data.get("session_id", "")),
            seat_id=str(data.get("seat_id", "")),
            step_id=str(data.get("step_id", "")),
            is_live_hardware=raw_is_live,
            verification_mode=str(data.get("verification_mode", "unit_verified")),
            params_digest=str(data.get("params_digest", "")),
            metadata=_normalize_metadata(raw_meta),
        )


def build_chained_telemetry_entry(
    *,
    sequence: int,
    prev_hash: str,
    action_kind: str,
    timestamp_utc: str | None = None,
    command: str = "",
    backend: str = "sendinput",
    session_id: str = "",
    seat_id: str = "",
    step_id: str = "",
    is_live_hardware: bool = False,
    verification_mode: str | None = None,
    params_digest: str = "",
    metadata: Mapping[str, Any] | Sequence[tuple[str, str]] | None = None,
) -> HardwareTelemetryEntry:
    """Construct a properly SHA-384-chained :class:`HardwareTelemetryEntry`."""
    ts = timestamp_utc if timestamp_utc is not None else _utc_now_iso()
    mode = (
        verification_mode
        if verification_mode is not None
        else ("live_verified" if is_live_hardware else "unit_verified")
    )
    normalized_meta = _normalize_metadata(metadata)
    entry_hash = compute_telemetry_entry_sha384(
        sequence=sequence,
        prev_hash=prev_hash,
        timestamp_utc=ts,
        action_kind=action_kind,
        command=command,
        backend=backend,
        session_id=session_id,
        seat_id=seat_id,
        step_id=step_id,
        is_live_hardware=is_live_hardware,
        verification_mode=mode,
        params_digest=params_digest,
        metadata=normalized_meta,
    )
    return HardwareTelemetryEntry(
        sequence=sequence,
        prev_hash=prev_hash,
        entry_hash=entry_hash,
        timestamp_utc=ts,
        action_kind=action_kind,
        command=command,
        backend=backend,
        session_id=session_id,
        seat_id=seat_id,
        step_id=step_id,
        is_live_hardware=is_live_hardware,
        verification_mode=mode,
        params_digest=params_digest,
        metadata=normalized_meta,
    )


@dataclass(frozen=True)
class TelemetryIntegrityReceipt:
    """Immutable receipt produced by :func:`verify_hardware_telemetry_integrity`."""

    schema_version: str
    hash_algorithm: str
    integrity_ok: bool
    entry_count: int
    verified_count: int
    first_failure_index: int | None
    first_violation_code: str | None
    genesis_hash: str
    final_hash: str
    violations: tuple[TelemetryIntegrityViolation, ...]
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "hash_algorithm": self.hash_algorithm,
            "integrity_ok": self.integrity_ok,
            "entry_count": self.entry_count,
            "verified_count": self.verified_count,
            "first_failure_index": self.first_failure_index,
            "first_violation_code": self.first_violation_code,
            "genesis_hash": self.genesis_hash,
            "final_hash": self.final_hash,
            "violations": [v.to_dict() for v in self.violations],
            "verified_at_utc": self.verified_at_utc,
        }


def _check_entry_integrity(
    entry: HardwareTelemetryEntry,
    *,
    idx: int,
    expected_prev: str,
) -> list[TelemetryIntegrityViolation]:
    entry_violations: list[TelemetryIntegrityViolation] = []

    if isinstance(entry.sequence, bool) or entry.sequence != idx:
        entry_violations.append(
            TelemetryIntegrityViolation(
                entry_index=idx,
                code="invalid_sequence_index",
                message=f"Entry {idx} has unexpected sequence index {entry.sequence!r} (expected {idx}).",
            )
        )

    if entry.prev_hash != expected_prev:
        entry_violations.append(
            TelemetryIntegrityViolation(
                entry_index=idx,
                code="chain_break",
                message=(
                    f"Entry {idx} prev_hash does not match expected predecessor digest "
                    f"(chain continuity broken)."
                ),
            )
        )

    if not _is_valid_sha384_hex(entry.entry_hash):
        entry_violations.append(
            TelemetryIntegrityViolation(
                entry_index=idx,
                code="malformed_digest",
                message=f"Entry {idx} entry_hash is not a valid 96-character lowercase SHA-384 hex digest.",
            )
        )
    else:
        expected_hash = entry.compute_hash()
        if entry.entry_hash != expected_hash:
            entry_violations.append(
                TelemetryIntegrityViolation(
                    entry_index=idx,
                    code="digest_mismatch",
                    message=f"Entry {idx} SHA-384 digest mismatch (field tampering detected).",
                )
            )

    normalized_kind = entry.action_kind.strip().lower()
    purity_rules = check_hardware_input_purity(
        kind=normalized_kind,
        command=entry.command,
        backend=entry.backend,
        metadata=dict(entry.metadata),
    )
    bypass_rules = tuple(r for r in purity_rules if not r.startswith("invalid_hardware_kind:"))
    kind_rules = tuple(r for r in purity_rules if r.startswith("invalid_hardware_kind:"))

    if bypass_rules:
        entry_violations.append(
            TelemetryIntegrityViolation(
                entry_index=idx,
                code="canon_law_1_bypass",
                message=(
                    f"Entry {idx} blocked by Canon Law 1 banned bypass rule(s): "
                    f"{', '.join(bypass_rules)}."
                ),
                matched_rules=bypass_rules,
            )
        )
    elif kind_rules or normalized_kind not in VALID_HARDWARE_INPUT_KINDS:
        matched = kind_rules or (f"invalid_hardware_kind:{normalized_kind or 'empty'}",)
        entry_violations.append(
            TelemetryIntegrityViolation(
                entry_index=idx,
                code="invalid_hardware_kind",
                message=f"Entry {idx} has non-hardware action_kind {entry.action_kind!r}.",
                matched_rules=matched,
            )
        )

    expected_mode = "live_verified" if entry.is_live_hardware else "unit_verified"
    if entry.verification_mode != expected_mode:
        entry_violations.append(
            TelemetryIntegrityViolation(
                entry_index=idx,
                code="honesty_mode_mismatch",
                message=(
                    f"Entry {idx} verification_mode {entry.verification_mode!r} does not match "
                    f"expected {expected_mode!r} for is_live_hardware={entry.is_live_hardware!r}."
                ),
            )
        )

    return entry_violations


def verify_hardware_telemetry_integrity(
    entries: Sequence[HardwareTelemetryEntry | Mapping[str, Any]],
    *,
    genesis_hash: str = SHA384_GENESIS_DIGEST,
    allow_empty: bool = False,
) -> TelemetryIntegrityReceipt:
    """Verify SHA-384 chain integrity and Canon Law 1 purity fail-closed."""
    verified_at = _utc_now_iso()

    if not _is_valid_sha384_hex(genesis_hash):
        violation = TelemetryIntegrityViolation(
            entry_index=-1,
            code="malformed_genesis_hash",
            message="genesis_hash must be a 96-character lowercase SHA-384 hex digest.",
        )
        return TelemetryIntegrityReceipt(
            schema_version=INTEGRITY_VERIFIER_SCHEMA_VERSION,
            hash_algorithm=HASH_ALGORITHM,
            integrity_ok=False,
            entry_count=0,
            verified_count=0,
            first_failure_index=-1,
            first_violation_code=violation.code,
            genesis_hash=str(genesis_hash),
            final_hash="",
            violations=(violation,),
            verified_at_utc=verified_at,
        )

    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes, bytearray)):
        violation = TelemetryIntegrityViolation(
            entry_index=-1,
            code="malformed_sequence",
            message="Telemetry entries input must be a sequence of entries or mappings.",
        )
        return TelemetryIntegrityReceipt(
            schema_version=INTEGRITY_VERIFIER_SCHEMA_VERSION,
            hash_algorithm=HASH_ALGORITHM,
            integrity_ok=False,
            entry_count=0,
            verified_count=0,
            first_failure_index=-1,
            first_violation_code=violation.code,
            genesis_hash=genesis_hash,
            final_hash=genesis_hash,
            violations=(violation,),
            verified_at_utc=verified_at,
        )

    if len(entries) == 0:
        if allow_empty:
            return TelemetryIntegrityReceipt(
                schema_version=INTEGRITY_VERIFIER_SCHEMA_VERSION,
                hash_algorithm=HASH_ALGORITHM,
                integrity_ok=True,
                entry_count=0,
                verified_count=0,
                first_failure_index=None,
                first_violation_code=None,
                genesis_hash=genesis_hash,
                final_hash=genesis_hash,
                violations=(),
                verified_at_utc=verified_at,
            )
        violation = TelemetryIntegrityViolation(
            entry_index=-1,
            code="empty_sequence",
            message="Telemetry sequence is empty; fail-closed verification requires at least one entry.",
        )
        return TelemetryIntegrityReceipt(
            schema_version=INTEGRITY_VERIFIER_SCHEMA_VERSION,
            hash_algorithm=HASH_ALGORITHM,
            integrity_ok=False,
            entry_count=0,
            verified_count=0,
            first_failure_index=-1,
            first_violation_code=violation.code,
            genesis_hash=genesis_hash,
            final_hash=genesis_hash,
            violations=(violation,),
            verified_at_utc=verified_at,
        )

    violations: list[TelemetryIntegrityViolation] = []
    expected_prev = genesis_hash
    verified_count = 0

    for idx, raw_entry in enumerate(entries):
        entry: HardwareTelemetryEntry | None
        if isinstance(raw_entry, HardwareTelemetryEntry):
            entry = raw_entry
        elif isinstance(raw_entry, Mapping):
            try:
                entry = HardwareTelemetryEntry.from_dict(raw_entry)
            except (TypeError, ValueError) as exc:
                violations.append(
                    TelemetryIntegrityViolation(
                        entry_index=idx,
                        code="malformed_entry",
                        message=f"Entry {idx} is malformed: {exc}",
                    )
                )
                continue
        else:
            violations.append(
                TelemetryIntegrityViolation(
                    entry_index=idx,
                    code="malformed_entry",
                    message=(
                        f"Entry {idx} must be a HardwareTelemetryEntry or mapping, "
                        f"got {type(raw_entry).__name__}."
                    ),
                )
            )
            continue

        entry_violations = _check_entry_integrity(entry, idx=idx, expected_prev=expected_prev)
        if entry_violations:
            violations.extend(entry_violations)
        else:
            verified_count += 1
        expected_prev = entry.entry_hash

    integrity_ok = len(violations) == 0
    return TelemetryIntegrityReceipt(
        schema_version=INTEGRITY_VERIFIER_SCHEMA_VERSION,
        hash_algorithm=HASH_ALGORITHM,
        integrity_ok=integrity_ok,
        entry_count=len(entries),
        verified_count=verified_count,
        first_failure_index=violations[0].entry_index if violations else None,
        first_violation_code=violations[0].code if violations else None,
        genesis_hash=genesis_hash,
        final_hash=expected_prev,
        violations=tuple(violations),
        verified_at_utc=verified_at,
    )
