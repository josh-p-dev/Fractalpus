"""Fail-closed consent receipt auditor backed by SHA-384 Merkle inclusion proofs.

Pure Python 3.10+ stdlib only. Enforces:
- Non-empty string identity fields (repo, action, actor, standing_authority_scope).
- Cryptographic artifact digest binding via 64-char lowercase SHA-256
  (``pack_sha256``) and/or 96-char lowercase SHA-384 (``sha384``) with
  constant-time ``hmac.compare_digest`` verification.
- Strict ISO-8601 UTC timestamp validation (Python 3.10 compatible ``Z``
  normalization), rejecting naive timestamps, inverted windows, and expired
  receipts.
- Strict boolean ``revoked`` field, rejecting revoked or non-boolean values.
- O(log N) RFC 6962 / RFC 9162 Merkle inclusion proof verification against the
  ledger root hash.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.merkle_provenance.merkle_audit_ledger import (
    AuditInclusionProof,
    verify_inclusion_proof,
)

CONSENT_AUDIT_FAILED = "CONSENT_AUDIT_FAILED"

_SHA256_HEX_LEN = 64
_SHA384_HEX_LEN = 96
_HEX_CHARS = frozenset("0123456789abcdef")


def _is_valid_hex_digest(value: Any, expected_len: int) -> bool:
    """Return True iff *value* is a lowercase hex string of *expected_len*."""
    return (
        isinstance(value, str)
        and len(value) == expected_len
        and all(ch in _HEX_CHARS for ch in value)
    )


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp with explicit timezone offset into UTC.

    Returns ``None`` for non-strings, unparseable values, or naive timestamps.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = f"{raw[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone(timezone.utc)


def _resolve_now_utc(now_utc: datetime | str | None) -> datetime | None:
    """Normalize *now_utc* to an aware UTC ``datetime`` or return ``None``."""
    if now_utc is None:
        return datetime.now(timezone.utc)
    if isinstance(now_utc, datetime):
        if now_utc.tzinfo is None or now_utc.utcoffset() is None:
            return None
        return now_utc.astimezone(timezone.utc)
    return _parse_utc_timestamp(now_utc)


def _fail_result(
    reason: str,
    *,
    repo: str | None = None,
    merkle_root: str | None = None,
    pack_sha256: str | None = None,
    sha384: str | None = None,
) -> ConsentAuditResult:
    return ConsentAuditResult(
        verified=False,
        repo=repo,
        error_code=CONSENT_AUDIT_FAILED,
        reason=reason,
        merkle_root=merkle_root,
        pack_sha256=pack_sha256,
        sha384=sha384,
    )


@dataclass(frozen=True)
class ConsentReceipt:
    """Immutable consent receipt bound to an artifact digest and time window."""

    repo: str
    action: str
    actor: str
    standing_authority_scope: str
    issued_at: str
    expires_at: str
    revoked: bool = False
    pack_sha256: str | None = None
    sha384: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "repo": self.repo,
            "action": self.action,
            "actor": self.actor,
            "standing_authority_scope": self.standing_authority_scope,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "revoked": self.revoked,
        }
        if self.pack_sha256 is not None:
            payload["pack_sha256"] = self.pack_sha256
        if self.sha384 is not None:
            payload["sha384"] = self.sha384
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConsentReceipt:
        if not isinstance(data, Mapping):
            raise TypeError("consent receipt must be a mapping")
        return cls(
            repo=data["repo"],
            action=data["action"],
            actor=data["actor"],
            standing_authority_scope=data["standing_authority_scope"],
            issued_at=data["issued_at"],
            expires_at=data["expires_at"],
            revoked=data.get("revoked", False),
            pack_sha256=data.get("pack_sha256"),
            sha384=data.get("sha384"),
        )


@dataclass(frozen=True)
class ConsentAuditResult:
    """Result of auditing a single consent receipt against a Merkle ledger root."""

    verified: bool
    repo: str | None
    error_code: str | None
    reason: str | None
    merkle_root: str | None
    pack_sha256: str | None = None
    sha384: str | None = None


@dataclass(frozen=True)
class MultiRepoConsentAuditReport:
    """Aggregated result of auditing consent receipts across one or more repos."""

    verified: bool
    error_code: str | None
    total_count: int
    verified_count: int
    failed_count: int
    repos: tuple[str, ...]
    results: tuple[ConsentAuditResult, ...]


class ConsentReceiptAuditor:
    """Fail-closed auditor verifying consent receipts and Merkle inclusion proofs."""

    def audit_receipt(
        self,
        receipt: ConsentReceipt | Mapping[str, Any] | Any,
        proof: AuditInclusionProof | Mapping[str, Any],
        root_hash: str,
        *,
        expected_pack_sha256: str | None = None,
        expected_sha384: str | None = None,
        now_utc: datetime | str | None = None,
    ) -> ConsentAuditResult:
        """Audit a single consent receipt against *proof* and *root_hash*."""
        root = root_hash if isinstance(root_hash, str) else None

        if isinstance(receipt, ConsentReceipt):
            receipt_obj = receipt
            event_payload: dict[str, Any] = receipt.to_dict()
        elif isinstance(receipt, Mapping):
            event_payload = dict(receipt)
            try:
                receipt_obj = ConsentReceipt.from_dict(event_payload)
            except (KeyError, TypeError, ValueError) as exc:
                raw_repo = receipt.get("repo")
                repo_hint = raw_repo if isinstance(raw_repo, str) else None
                return _fail_result(
                    f"malformed consent receipt: {exc}",
                    repo=repo_hint,
                    merkle_root=root,
                )
        else:
            return _fail_result(
                "consent receipt must be a ConsentReceipt or mapping",
                merkle_root=root,
            )

        repo_name = receipt_obj.repo if isinstance(receipt_obj.repo, str) else None
        pack_digest = (
            receipt_obj.pack_sha256 if isinstance(receipt_obj.pack_sha256, str) else None
        )
        sha384_digest = receipt_obj.sha384 if isinstance(receipt_obj.sha384, str) else None

        for field_name in ("repo", "action", "actor", "standing_authority_scope"):
            value = getattr(receipt_obj, field_name)
            if not _is_non_empty_str(value):
                return _fail_result(
                    f"missing or empty required field: {field_name}",
                    repo=repo_name,
                    merkle_root=root,
                    pack_sha256=pack_digest,
                    sha384=sha384_digest,
                )

        if not isinstance(receipt_obj.revoked, bool):
            return _fail_result(
                "revoked field must be a boolean",
                repo=repo_name,
                merkle_root=root,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )
        if receipt_obj.revoked is True:
            return _fail_result(
                "consent receipt is revoked",
                repo=repo_name,
                merkle_root=root,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )

        has_pack_sha256 = receipt_obj.pack_sha256 is not None
        has_sha384 = receipt_obj.sha384 is not None

        if has_pack_sha256 and not _is_valid_hex_digest(
            receipt_obj.pack_sha256, _SHA256_HEX_LEN
        ):
            return _fail_result(
                "pack_sha256 must be a 64-char lowercase hex digest",
                repo=repo_name,
                merkle_root=root,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )
        if has_sha384 and not _is_valid_hex_digest(receipt_obj.sha384, _SHA384_HEX_LEN):
            return _fail_result(
                "sha384 must be a 96-char lowercase hex digest",
                repo=repo_name,
                merkle_root=root,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )
        if not has_pack_sha256 and not has_sha384:
            return _fail_result(
                "consent receipt requires at least one valid digest binding (pack_sha256 or sha384)",
                repo=repo_name,
                merkle_root=root,
            )

        if expected_pack_sha256 is not None:
            if not _is_valid_hex_digest(expected_pack_sha256, _SHA256_HEX_LEN):
                return _fail_result(
                    "expected_pack_sha256 must be a 64-char lowercase hex digest",
                    repo=repo_name,
                    merkle_root=root,
                    pack_sha256=pack_digest,
                    sha384=sha384_digest,
                )
            if not has_pack_sha256 or not hmac.compare_digest(
                receipt_obj.pack_sha256, expected_pack_sha256
            ):
                return _fail_result(
                    "pack_sha256 digest mismatch",
                    repo=repo_name,
                    merkle_root=root,
                    pack_sha256=pack_digest,
                    sha384=sha384_digest,
                )

        if expected_sha384 is not None:
            if not _is_valid_hex_digest(expected_sha384, _SHA384_HEX_LEN):
                return _fail_result(
                    "expected_sha384 must be a 96-char lowercase hex digest",
                    repo=repo_name,
                    merkle_root=root,
                    pack_sha256=pack_digest,
                    sha384=sha384_digest,
                )
            if not has_sha384 or not hmac.compare_digest(
                receipt_obj.sha384, expected_sha384
            ):
                return _fail_result(
                    "sha384 digest mismatch",
                    repo=repo_name,
                    merkle_root=root,
                    pack_sha256=pack_digest,
                    sha384=sha384_digest,
                )

        issued_dt = _parse_utc_timestamp(receipt_obj.issued_at)
        if issued_dt is None:
            return _fail_result(
                "issued_at must be a timezone-aware ISO-8601 UTC timestamp",
                repo=repo_name,
                merkle_root=root,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )
        expires_dt = _parse_utc_timestamp(receipt_obj.expires_at)
        if expires_dt is None:
            return _fail_result(
                "expires_at must be a timezone-aware ISO-8601 UTC timestamp",
                repo=repo_name,
                merkle_root=root,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )
        if expires_dt <= issued_dt:
            return _fail_result(
                "expires_at must be strictly later than issued_at",
                repo=repo_name,
                merkle_root=root,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )

        current_utc = _resolve_now_utc(now_utc)
        if current_utc is None:
            return _fail_result(
                "now_utc must be a timezone-aware ISO-8601 UTC timestamp",
                repo=repo_name,
                merkle_root=root,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )
        if current_utc >= expires_dt:
            return _fail_result(
                "consent receipt has expired",
                repo=repo_name,
                merkle_root=root,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )

        if not isinstance(root_hash, str) or not _is_valid_hex_digest(
            root_hash, _SHA384_HEX_LEN
        ):
            return _fail_result(
                "root_hash must be a 96-char lowercase SHA-384 hex digest",
                repo=repo_name,
                merkle_root=root,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )

        if not verify_inclusion_proof(event_payload, proof, root_hash):
            return _fail_result(
                "merkle inclusion proof verification failed",
                repo=repo_name,
                merkle_root=root_hash,
                pack_sha256=pack_digest,
                sha384=sha384_digest,
            )

        return ConsentAuditResult(
            verified=True,
            repo=receipt_obj.repo,
            error_code=None,
            reason=None,
            merkle_root=root_hash,
            pack_sha256=receipt_obj.pack_sha256,
            sha384=receipt_obj.sha384,
        )

    def audit_multi_repo_receipts(
        self,
        items: Sequence[Any],
        *,
        root_hash: str | None = None,
        ledger_roots: Mapping[str, str] | None = None,
        now_utc: datetime | str | None = None,
    ) -> MultiRepoConsentAuditReport:
        """Audit a sequence of consent receipts across one or more repositories."""
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)) or not items:
            return MultiRepoConsentAuditReport(
                verified=False,
                error_code=CONSENT_AUDIT_FAILED,
                total_count=0,
                verified_count=0,
                failed_count=0,
                repos=(),
                results=(),
            )

        results: list[ConsentAuditResult] = []
        repos: list[str] = []
        verified_count = 0
        failed_count = 0

        for item in items:
            item_root: str | None = root_hash
            expected_pack_sha256: str | None = None
            expected_sha384: str | None = None
            receipt_obj: Any
            proof_obj: Any

            if isinstance(item, Mapping):
                if "receipt" not in item or "proof" not in item:
                    res = _fail_result(
                        "multi-repo audit item mapping must contain 'receipt' and 'proof'"
                    )
                    results.append(res)
                    failed_count += 1
                    continue
                receipt_obj = item["receipt"]
                proof_obj = item["proof"]
                if "root_hash" in item and item["root_hash"] is not None:
                    item_root = item["root_hash"]
                expected_pack_sha256 = item.get("expected_pack_sha256")
                expected_sha384 = item.get("expected_sha384")
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                receipt_obj, proof_obj = item
            else:
                res = _fail_result(
                    "multi-repo audit item must be a (receipt, proof) pair or mapping"
                )
                results.append(res)
                failed_count += 1
                continue

            repo_hint: str | None = None
            if isinstance(receipt_obj, ConsentReceipt):
                repo_hint = receipt_obj.repo
            elif isinstance(receipt_obj, Mapping):
                raw_repo = receipt_obj.get("repo")
                if isinstance(raw_repo, str):
                    repo_hint = raw_repo

            if item_root is None and ledger_roots is not None and repo_hint is not None:
                item_root = ledger_roots.get(repo_hint)

            res = self.audit_receipt(
                receipt_obj,
                proof_obj,
                item_root if item_root is not None else "",
                expected_pack_sha256=expected_pack_sha256,
                expected_sha384=expected_sha384,
                now_utc=now_utc,
            )
            results.append(res)
            if res.repo is not None and res.repo not in repos:
                repos.append(res.repo)
            if res.verified:
                verified_count += 1
            else:
                failed_count += 1

        all_verified = failed_count == 0 and verified_count == len(results)
        return MultiRepoConsentAuditReport(
            verified=all_verified,
            error_code=None if all_verified else CONSENT_AUDIT_FAILED,
            total_count=len(results),
            verified_count=verified_count,
            failed_count=failed_count,
            repos=tuple(repos),
            results=tuple(results),
        )


def audit_consent_receipt(
    receipt: ConsentReceipt | Mapping[str, Any] | Any,
    proof: AuditInclusionProof | Mapping[str, Any],
    root_hash: str,
    *,
    expected_pack_sha256: str | None = None,
    expected_sha384: str | None = None,
    now_utc: datetime | str | None = None,
) -> ConsentAuditResult:
    """Audit a single consent receipt using the default ``ConsentReceiptAuditor``."""
    return ConsentReceiptAuditor().audit_receipt(
        receipt,
        proof,
        root_hash,
        expected_pack_sha256=expected_pack_sha256,
        expected_sha384=expected_sha384,
        now_utc=now_utc,
    )


def audit_multi_repo_receipts(
    items: Sequence[Any],
    *,
    root_hash: str | None = None,
    ledger_roots: Mapping[str, str] | None = None,
    now_utc: datetime | str | None = None,
) -> MultiRepoConsentAuditReport:
    """Audit multiple consent receipts using the default ``ConsentReceiptAuditor``."""
    return ConsentReceiptAuditor().audit_multi_repo_receipts(
        items,
        root_hash=root_hash,
        ledger_roots=ledger_roots,
        now_utc=now_utc,
    )


__all__ = [
    "CONSENT_AUDIT_FAILED",
    "ConsentAuditResult",
    "ConsentReceipt",
    "ConsentReceiptAuditor",
    "MultiRepoConsentAuditReport",
    "audit_consent_receipt",
    "audit_multi_repo_receipts",
]
