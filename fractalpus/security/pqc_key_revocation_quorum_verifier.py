"""CNSA 2.0 PQC Key-Rotation Overlap & Quorum-Backed Revocation Verifier.

Pure Python 3.10+ stdlib ONLY. Zero mocked cryptography.

Builds on ``fractalpus.security.pqc_crypto`` (FIPS 205 ``SLH-DSA`` / FIPS 204
``ML-DSA-87`` hook) and ``fractalpus.security.cnsa2_digest`` (``SHA-384`` /
``SHA-512``) to enforce:
  - Strict majority quorum revocation (``valid_acks * 2 > total_voters``) over
    canonical revocation statements signed by distinct registered voters.
  - Immediate fail-closed rejection of revoked keys even during active overlap
    / grace windows.
  - Fail-closed rejection of expired key epochs and expired grace boundaries.
  - Deterministic ``SHA-384`` revocation ledger and verification receipts.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Final

from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    hash_bytes,
    normalize_digest_alg,
)
from fractalpus.security.pqc_crypto import (
    ERR_MALFORMED_ENVELOPE,
    SignatureEnvelopeV2,
    verify_envelope,
)

if TYPE_CHECKING:
    from fractalpus.security.pqc_key_rotation_verifier import PqcKeyRing

ERR_QUORUM_NOT_MET: Final[str] = "QUORUM_NOT_MET"
ERR_QUORUM_VOTER_UNKNOWN: Final[str] = "QUORUM_VOTER_UNKNOWN"
ERR_QUORUM_VOTER_DUPLICATE: Final[str] = "QUORUM_VOTER_DUPLICATE"
ERR_QUORUM_SIGNATURE_INVALID: Final[str] = "QUORUM_SIGNATURE_INVALID"
ERR_QUORUM_EMPTY_VOTER_SET: Final[str] = "QUORUM_EMPTY_VOTER_SET"
ERR_KEY_EPOCH_EXPIRED: Final[str] = "KEY_EPOCH_EXPIRED"
ERR_KEY_REVOKED_CODE: Final[str] = "KEY_REVOKED"
ERR_DIGEST_REJECTED_CODE: Final[str] = "DIGEST_ALG_REJECTED"

ALLOWED_QUORUM_DIGEST_ALGS: Final[frozenset[str]] = frozenset({"sha384", "sha512"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: str) -> datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _canonical_json_bytes(data: dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True, slots=True)
class RevocationStatement:
    """Canonical CNSA 2.0 key-revocation statement signed by quorum voters."""

    key_id: str
    reason: str
    epoch: int
    issued_utc: str
    digest_alg: str = DEFAULT_DIGEST_ALG

    def to_dict(self) -> dict[str, Any]:
        return {
            "digest_alg": self.digest_alg,
            "epoch": self.epoch,
            "issued_utc": self.issued_utc,
            "key_id": self.key_id,
            "reason": self.reason,
        }

    def canonical_bytes(self) -> bytes:
        return _canonical_json_bytes(self.to_dict())

    def digest_hex(self) -> str:
        norm = normalize_digest_alg(self.digest_alg)
        return hash_bytes(self.canonical_bytes(), alg=norm)


@dataclass(frozen=True, slots=True)
class VoterSignature:
    """A voter's PQC signature envelope over a :class:`RevocationStatement`."""

    voter_id: str
    envelope: SignatureEnvelopeV2


@dataclass(frozen=True, slots=True)
class RevocationQuorumProof:
    """Fail-closed verification result of a quorum-backed key revocation."""

    statement: RevocationStatement
    voter_count: int
    valid_acks: int
    quorum_met: bool
    verified_voter_ids: tuple[str, ...]
    receipt_sha384: str
    error_code: str | None = None
    detail: str | None = None

    def __bool__(self) -> bool:
        return self.quorum_met

    def to_dict(self) -> dict[str, Any]:
        return {
            "detail": self.detail,
            "error_code": self.error_code,
            "quorum_met": self.quorum_met,
            "receipt_sha384": self.receipt_sha384,
            "statement": self.statement.to_dict(),
            "valid_acks": self.valid_acks,
            "verified_voter_ids": list(self.verified_voter_ids),
            "voter_count": self.voter_count,
        }


def _compute_quorum_receipt_sha384(
    statement: RevocationStatement,
    voter_count: int,
    valid_acks: int,
    quorum_met: bool,
    verified_voter_ids: tuple[str, ...],
    error_code: str | None,
) -> str:
    payload = {
        "error_code": error_code,
        "quorum_met": quorum_met,
        "statement": statement.to_dict(),
        "valid_acks": valid_acks,
        "verified_voter_ids": list(verified_voter_ids),
        "voter_count": voter_count,
    }
    return hash_bytes(_canonical_json_bytes(payload), alg="sha384")


def verify_revocation_quorum(
    statement: RevocationStatement,
    votes: tuple[VoterSignature, ...] | list[VoterSignature],
    voter_keyring: dict[str, bytes],
    *,
    pqc_strict: bool = True,
) -> RevocationQuorumProof:
    """Verify strict majority quorum (``valid_acks * 2 > voter_count``) for a revocation.

    Rejects fail-closed:
      - Empty voter keyring (``QUORUM_EMPTY_VOTER_SET``)
      - Non-CNSA-2.0 digest algorithm (``DIGEST_ALG_REJECTED``)
      - Duplicate voter IDs (``QUORUM_VOTER_DUPLICATE``)
      - Unknown voter IDs (``QUORUM_VOTER_UNKNOWN``)
      - Invalid/tampered voter signatures (``QUORUM_SIGNATURE_INVALID``)
      - Sub-quorum ack counts where ``valid_acks * 2 <= voter_count`` (``QUORUM_NOT_MET``)
    """
    voter_count = len(voter_keyring)
    if voter_count == 0:
        receipt = _compute_quorum_receipt_sha384(
            statement, 0, 0, False, (), ERR_QUORUM_EMPTY_VOTER_SET
        )
        return RevocationQuorumProof(
            statement=statement,
            voter_count=0,
            valid_acks=0,
            quorum_met=False,
            verified_voter_ids=(),
            receipt_sha384=receipt,
            error_code=ERR_QUORUM_EMPTY_VOTER_SET,
            detail="Voter keyring is empty; quorum revocation cannot be established",
        )

    try:
        norm_digest = normalize_digest_alg(statement.digest_alg)
    except ValueError as exc:
        receipt = _compute_quorum_receipt_sha384(
            statement, voter_count, 0, False, (), ERR_DIGEST_REJECTED_CODE
        )
        return RevocationQuorumProof(
            statement=statement,
            voter_count=voter_count,
            valid_acks=0,
            quorum_met=False,
            verified_voter_ids=(),
            receipt_sha384=receipt,
            error_code=ERR_DIGEST_REJECTED_CODE,
            detail=str(exc),
        )

    if norm_digest not in ALLOWED_QUORUM_DIGEST_ALGS:
        receipt = _compute_quorum_receipt_sha384(
            statement, voter_count, 0, False, (), ERR_DIGEST_REJECTED_CODE
        )
        return RevocationQuorumProof(
            statement=statement,
            voter_count=voter_count,
            valid_acks=0,
            quorum_met=False,
            verified_voter_ids=(),
            receipt_sha384=receipt,
            error_code=ERR_DIGEST_REJECTED_CODE,
            detail=(
                f"Digest algorithm {norm_digest!r} is not allowed for revocation quorum; "
                f"allowed: {sorted(ALLOWED_QUORUM_DIGEST_ALGS)}"
            ),
        )

    stmt_bytes = statement.canonical_bytes()
    seen_voters: set[str] = set()
    verified: list[str] = []

    for vote in votes:
        if vote.voter_id in seen_voters:
            receipt = _compute_quorum_receipt_sha384(
                statement, voter_count, len(verified), False, tuple(sorted(verified)), ERR_QUORUM_VOTER_DUPLICATE
            )
            return RevocationQuorumProof(
                statement=statement,
                voter_count=voter_count,
                valid_acks=len(verified),
                quorum_met=False,
                verified_voter_ids=tuple(sorted(verified)),
                receipt_sha384=receipt,
                error_code=ERR_QUORUM_VOTER_DUPLICATE,
                detail=f"Duplicate vote detected for voter_id {vote.voter_id!r}",
            )
        seen_voters.add(vote.voter_id)

        pub_key = voter_keyring.get(vote.voter_id)
        if pub_key is None:
            receipt = _compute_quorum_receipt_sha384(
                statement, voter_count, len(verified), False, tuple(sorted(verified)), ERR_QUORUM_VOTER_UNKNOWN
            )
            return RevocationQuorumProof(
                statement=statement,
                voter_count=voter_count,
                valid_acks=len(verified),
                quorum_met=False,
                verified_voter_ids=tuple(sorted(verified)),
                receipt_sha384=receipt,
                error_code=ERR_QUORUM_VOTER_UNKNOWN,
                detail=f"Unknown voter_id {vote.voter_id!r} not in voter keyring",
            )

        res = verify_envelope(vote.envelope, pub_key, payload=stmt_bytes, pqc_strict=pqc_strict)
        if not res.ok:
            receipt = _compute_quorum_receipt_sha384(
                statement,
                voter_count,
                len(verified),
                False,
                tuple(sorted(verified)),
                ERR_QUORUM_SIGNATURE_INVALID,
            )
            return RevocationQuorumProof(
                statement=statement,
                voter_count=voter_count,
                valid_acks=len(verified),
                quorum_met=False,
                verified_voter_ids=tuple(sorted(verified)),
                receipt_sha384=receipt,
                error_code=ERR_QUORUM_SIGNATURE_INVALID,
                detail=(
                    f"Invalid signature from voter {vote.voter_id!r}: "
                    f"{res.error_code or 'SIGNATURE_INVALID'}"
                ),
            )
        verified.append(vote.voter_id)

    verified_sorted = tuple(sorted(verified))
    valid_acks = len(verified_sorted)
    quorum_met = (valid_acks * 2) > voter_count
    err_code = None if quorum_met else ERR_QUORUM_NOT_MET
    detail = (
        None
        if quorum_met
        else f"Quorum not met: {valid_acks}/{voter_count} valid acks (need > {voter_count / 2:.1f})"
    )
    receipt = _compute_quorum_receipt_sha384(
        statement, voter_count, valid_acks, quorum_met, verified_sorted, err_code
    )
    return RevocationQuorumProof(
        statement=statement,
        voter_count=voter_count,
        valid_acks=valid_acks,
        quorum_met=quorum_met,
        verified_voter_ids=verified_sorted,
        receipt_sha384=receipt,
        error_code=err_code,
        detail=detail,
    )


@dataclass(frozen=True, slots=True)
class RevocationLedgerEntry:
    """Append-only hash-chained entry in :class:`PqcRevocationQuorumLedger`."""

    key_id: str
    reason: str
    epoch: int
    issued_utc: str
    receipt_sha384: str
    valid_acks: int
    voter_count: int
    prev_entry_sha384: str
    entry_sha384: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_sha384": self.entry_sha384,
            "epoch": self.epoch,
            "issued_utc": self.issued_utc,
            "key_id": self.key_id,
            "prev_entry_sha384": self.prev_entry_sha384,
            "reason": self.reason,
            "receipt_sha384": self.receipt_sha384,
            "valid_acks": self.valid_acks,
            "voter_count": self.voter_count,
        }


class PqcRevocationQuorumLedger:
    """Deterministic SHA-384 hash-chained ledger of quorum-verified key revocations."""

    _GENESIS_DIGEST: Final[str] = "0" * 96

    def __init__(self) -> None:
        self._entries: list[RevocationLedgerEntry] = []
        self._revoked_ids: dict[str, RevocationLedgerEntry] = {}

    def entries(self) -> tuple[RevocationLedgerEntry, ...]:
        return tuple(self._entries)

    def is_revoked(self, key_id: str) -> bool:
        return key_id in self._revoked_ids

    def get_entry(self, key_id: str) -> RevocationLedgerEntry | None:
        return self._revoked_ids.get(key_id)

    def ledger_digest_sha384(self) -> str:
        if not self._entries:
            return self._GENESIS_DIGEST
        return self._entries[-1].entry_sha384

    def apply_revocation(
        self,
        ring: PqcKeyRing,
        proof: RevocationQuorumProof,
        *,
        now_utc: datetime | None = None,
    ) -> RevocationLedgerEntry:
        """Apply a verified :class:`RevocationQuorumProof` to *ring* and append to ledger."""
        if not proof.quorum_met:
            msg = (
                f"{proof.error_code or ERR_QUORUM_NOT_MET}: "
                f"{proof.detail or 'quorum revocation proof did not pass'}"
            )
            raise ValueError(msg)

        key_id = proof.statement.key_id
        ring.revoke(key_id, reason=proof.statement.reason, now_utc=now_utc)

        prev_digest = self.ledger_digest_sha384()
        chain_payload = {
            "epoch": proof.statement.epoch,
            "issued_utc": proof.statement.issued_utc,
            "key_id": key_id,
            "prev_entry_sha384": prev_digest,
            "reason": proof.statement.reason,
            "receipt_sha384": proof.receipt_sha384,
            "valid_acks": proof.valid_acks,
            "voter_count": proof.voter_count,
        }
        entry_sha384 = hash_bytes(_canonical_json_bytes(chain_payload), alg="sha384")
        entry = RevocationLedgerEntry(
            key_id=key_id,
            reason=proof.statement.reason,
            epoch=proof.statement.epoch,
            issued_utc=proof.statement.issued_utc,
            receipt_sha384=proof.receipt_sha384,
            valid_acks=proof.valid_acks,
            voter_count=proof.voter_count,
            prev_entry_sha384=prev_digest,
            entry_sha384=entry_sha384,
        )
        self._entries.append(entry)
        self._revoked_ids[key_id] = entry
        return entry


@dataclass(frozen=True, slots=True)
class OverlapVerificationResult:
    """Fail-closed verification result combining keyring overlap & revocation ledger."""

    ok: bool
    key_id: str
    key_state: str
    digest_alg: str
    receipt_sha384: str
    error_code: str | None = None
    detail: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "detail": self.detail,
            "digest_alg": self.digest_alg,
            "error_code": self.error_code,
            "key_id": self.key_id,
            "key_state": self.key_state,
            "metadata": self.metadata,
            "ok": self.ok,
            "receipt_sha384": self.receipt_sha384,
        }


def verify_overlap_with_revocation(
    ring: PqcKeyRing,
    ledger: PqcRevocationQuorumLedger,
    envelope: SignatureEnvelopeV2 | dict[str, Any] | str,
    payload: bytes | str,
    *,
    key_epoch_expires_utc: str | None = None,
    digest_alg: str = DEFAULT_DIGEST_ALG,
    pqc_strict: bool = True,
    now_utc: datetime | None = None,
) -> OverlapVerificationResult:
    """Verify *envelope* against *ring* and *ledger* with strict epoch & revocation checks."""
    now_dt = (now_utc or _utc_now()).astimezone(timezone.utc)
    checked_utc = _format_utc(now_dt)

    if isinstance(envelope, SignatureEnvelopeV2):
        key_id = envelope.key_id
    elif isinstance(envelope, dict):
        key_id = str(envelope.get("key_id", "unknown"))
    elif isinstance(envelope, str):
        try:
            key_id = SignatureEnvelopeV2.from_json(envelope).key_id
        except (TypeError, ValueError, json.JSONDecodeError):
            receipt = hash_bytes(
                _canonical_json_bytes({"error_code": ERR_MALFORMED_ENVELOPE, "checked_utc": checked_utc}),
                alg="sha384",
            )
            return OverlapVerificationResult(
                ok=False,
                key_id="unknown",
                key_state="UNKNOWN",
                digest_alg=str(digest_alg),
                receipt_sha384=receipt,
                error_code=ERR_MALFORMED_ENVELOPE,
                detail="Malformed JSON signature envelope",
            )
    else:
        receipt = hash_bytes(
            _canonical_json_bytes({"error_code": ERR_MALFORMED_ENVELOPE, "checked_utc": checked_utc}),
            alg="sha384",
        )
        return OverlapVerificationResult(
            ok=False,
            key_id="unknown",
            key_state="UNKNOWN",
            digest_alg=str(digest_alg),
            receipt_sha384=receipt,
            error_code=ERR_MALFORMED_ENVELOPE,
            detail="Invalid envelope type",
        )

    ledger_entry = ledger.get_entry(key_id)
    if ledger_entry is not None:
        receipt = hash_bytes(
            _canonical_json_bytes(
                {
                    "error_code": ERR_KEY_REVOKED_CODE,
                    "key_id": key_id,
                    "ledger_entry_sha384": ledger_entry.entry_sha384,
                }
            ),
            alg="sha384",
        )
        return OverlapVerificationResult(
            ok=False,
            key_id=key_id,
            key_state="REVOKED",
            digest_alg=str(digest_alg),
            receipt_sha384=receipt,
            error_code=ERR_KEY_REVOKED_CODE,
            detail=ledger_entry.reason or f"Key {key_id!r} revoked by quorum",
            metadata={"ledger_entry_sha384": ledger_entry.entry_sha384},
        )

    if key_epoch_expires_utc is not None:
        epoch_dt = _parse_utc(key_epoch_expires_utc)
        if now_dt > epoch_dt:
            receipt = hash_bytes(
                _canonical_json_bytes(
                    {
                        "checked_utc": checked_utc,
                        "error_code": ERR_KEY_EPOCH_EXPIRED,
                        "key_epoch_expires_utc": key_epoch_expires_utc,
                        "key_id": key_id,
                    }
                ),
                alg="sha384",
            )
            return OverlapVerificationResult(
                ok=False,
                key_id=key_id,
                key_state="EXPIRED",
                digest_alg=str(digest_alg),
                receipt_sha384=receipt,
                error_code=ERR_KEY_EPOCH_EXPIRED,
                detail=(
                    f"Key epoch expired at {key_epoch_expires_utc} (checked at {checked_utc})"
                ),
            )

    res = ring.verify(
        envelope,
        payload,
        digest_alg=digest_alg,
        pqc_strict=pqc_strict,
        now_utc=now_dt,
    )
    receipt = hash_bytes(
        _canonical_json_bytes(
            {
                "digest_alg": res.digest_alg,
                "error_code": res.error_code,
                "key_id": res.key_id,
                "key_state": res.key_state,
                "ok": res.ok,
                "payload_digest_hex": res.payload_digest_hex,
            }
        ),
        alg="sha384",
    )
    return OverlapVerificationResult(
        ok=res.ok,
        key_id=res.key_id,
        key_state=res.key_state,
        digest_alg=res.digest_alg,
        receipt_sha384=receipt,
        error_code=res.error_code,
        detail=res.detail,
        metadata={"payload_digest_hex": res.payload_digest_hex},
    )


__all__ = [
    "ALLOWED_QUORUM_DIGEST_ALGS",
    "ERR_KEY_EPOCH_EXPIRED",
    "ERR_QUORUM_EMPTY_VOTER_SET",
    "ERR_QUORUM_NOT_MET",
    "ERR_QUORUM_SIGNATURE_INVALID",
    "ERR_QUORUM_VOTER_DUPLICATE",
    "ERR_QUORUM_VOTER_UNKNOWN",
    "OverlapVerificationResult",
    "PqcRevocationQuorumLedger",
    "RevocationLedgerEntry",
    "RevocationQuorumProof",
    "RevocationStatement",
    "VoterSignature",
    "verify_overlap_with_revocation",
    "verify_revocation_quorum",
]
