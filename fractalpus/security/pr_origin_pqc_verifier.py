"""PR-Origin Provenance & Fork-Boundary SHA-384 Attestation Verifier (HP-1 #9346).

S0 deterministic, fail-closed verifier layered over
:mod:`fractalpus.security.pr_origin_gate`:
- Rejects unverified fork / cross-repository origins and missing origin metadata.
- Rejects spoofed branch prefixes (protected-branch claims from forks, control or
  null characters, and ``..`` path traversal segments).
- Rejects invalid commit SHAs, unsigned commit chains, broken parent-chain
  digests, and SHA mismatches after founder approval.
- Emits canonical ``SHA-384`` attestation receipts verifiable in constant time
  via :func:`verify_pr_origin_pqc_receipt`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.security.pr_origin_gate import (
    DEFAULT_BASE_REPO_FULL_NAME,
    REASON_BLOCKED_SHA_MISMATCH,
    SOLE_FOUNDER_ASSOCIATION,
    SOLE_FOUNDER_LOGIN,
    PROriginGateDecision,
    evaluate_pr_origin_gate,
)

ATTESTATION_SCHEMA_VERSION = "1.0"
ATTESTATION_ALGORITHM = "SHA-384"
ATTESTATION_DOMAIN_SEPARATOR = "fractalpus.pr_origin_pqc.v1"

REASON_PROVENANCE_VERIFIED = "pr_origin_pqc_provenance_verified"
REASON_INVALID_INPUT = "pr_origin_pqc_invalid_input"
REASON_UNVERIFIED_FORK_ORIGIN = "pr_origin_pqc_unverified_fork_origin"
REASON_MISSING_ORIGIN_METADATA = "pr_origin_pqc_missing_origin_metadata"
REASON_SPOOFED_BRANCH_PREFIX = "pr_origin_pqc_spoofed_branch_prefix"
REASON_INVALID_COMMIT_SHA = "pr_origin_pqc_invalid_commit_sha"
REASON_UNSIGNED_COMMIT_CHAIN = "pr_origin_pqc_unsigned_commit_chain"
REASON_BROKEN_PARENT_CHAIN = "pr_origin_pqc_broken_parent_chain"
REASON_SHA_MISMATCH_AFTER_APPROVAL = "pr_origin_pqc_sha_mismatch_after_approval"
REASON_ORIGIN_GATE_BLOCKED = "pr_origin_pqc_origin_gate_blocked"

PROTECTED_BRANCH_PREFIXES: tuple[str, ...] = (
    "refs/heads/main",
    "refs/heads/master",
    "refs/heads/release/",
    "main",
    "master",
    "release/",
)

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_HEX_SHA384_RE = re.compile(r"^[0-9a-f]{96}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _has_control_or_null(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _is_valid_commit_sha(value: Any) -> bool:
    return type(value) is str and bool(value and _HEX_SHA_RE.fullmatch(value))


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def compute_parent_chain_digest(parent_shas: tuple[str, ...]) -> str:
    """Compute a deterministic SHA-384 digest over an ordered tuple of parent commit SHAs."""
    hasher = hashlib.sha384()
    hasher.update(f"{ATTESTATION_DOMAIN_SEPARATOR}:parent_chain\n".encode())
    for sha in parent_shas:
        hasher.update(f"{sha.strip().lower()}\n".encode())
    return hasher.hexdigest()


def compute_attestation_digest(fields: Mapping[str, Any]) -> str:
    """Compute the canonical domain-separated SHA-384 attestation digest."""
    hasher = hashlib.sha384()
    hasher.update(f"{ATTESTATION_DOMAIN_SEPARATOR}\n".encode())
    hasher.update(_canonical_json_bytes(fields))
    return hasher.hexdigest()


@dataclass(frozen=True)
class PROriginProvenanceInput:
    """Structured provenance input for :func:`verify_pr_origin_provenance`."""

    pr_number: int
    head_sha: str
    head_ref: str
    base_ref: str = "refs/heads/main"
    author_login: str = SOLE_FOUNDER_LOGIN
    author_association: str = SOLE_FOUNDER_ASSOCIATION
    is_cross_repository: bool | None = False
    head_repo_full_name: str = DEFAULT_BASE_REPO_FULL_NAME
    base_repo_full_name: str = DEFAULT_BASE_REPO_FULL_NAME
    commit_chain_verified: bool = True
    commit_signature_verified: bool = True
    parent_shas: tuple[str, ...] = ()
    expected_parent_chain_digest: str | None = None
    approved_head_sha: str | None = None
    reviews: tuple[Mapping[str, Any], ...] = ()
    verified_at_utc: str = field(default_factory=_utc_now_iso)

    def to_pr_mapping(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "headRefName": self.head_ref,
            "baseRefName": self.base_ref,
            "author_login": self.author_login,
            "author_association": self.author_association,
            "is_cross_repository": self.is_cross_repository,
            "head_repo_full_name": self.head_repo_full_name,
            "base_repo_full_name": self.base_repo_full_name,
        }
        if self.reviews:
            payload["reviews"] = list(self.reviews)
        return payload

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "head_ref": self.head_ref,
            "base_ref": self.base_ref,
            "author_login": self.author_login,
            "author_association": self.author_association,
            "is_cross_repository": self.is_cross_repository,
            "head_repo_full_name": self.head_repo_full_name,
            "base_repo_full_name": self.base_repo_full_name,
            "commit_chain_verified": self.commit_chain_verified,
            "commit_signature_verified": self.commit_signature_verified,
            "parent_shas": list(self.parent_shas),
            "expected_parent_chain_digest": self.expected_parent_chain_digest,
            "approved_head_sha": self.approved_head_sha,
            "verified_at_utc": self.verified_at_utc,
        }


@dataclass(frozen=True)
class PROriginPQCReceipt:
    """Immutable SHA-384 attestation receipt emitted by the provenance verifier."""

    allowed: bool
    reason: str
    pr_number: int
    head_sha: str
    head_ref: str
    base_ref: str
    author_login: str
    author_association: str
    is_cross_repository: bool | None
    head_repo_full_name: str
    base_repo_full_name: str
    parent_chain_digest: str
    origin_gate_allowed: bool
    origin_gate_reason: str
    attestation_algorithm: str
    attestation_digest: str
    schema_version: str = ATTESTATION_SCHEMA_VERSION
    verified_at_utc: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def canonical_payload(self) -> dict[str, Any]:
        """Return the exact canonical field mapping bound by ``attestation_digest``."""
        return {
            "schema_version": self.schema_version,
            "attestation_algorithm": self.attestation_algorithm,
            "allowed": self.allowed,
            "reason": self.reason,
            "pr_number": self.pr_number,
            "head_sha": self.head_sha,
            "head_ref": self.head_ref,
            "base_ref": self.base_ref,
            "author_login": self.author_login,
            "author_association": self.author_association,
            "is_cross_repository": self.is_cross_repository,
            "head_repo_full_name": self.head_repo_full_name,
            "base_repo_full_name": self.base_repo_full_name,
            "parent_chain_digest": self.parent_chain_digest,
            "origin_gate_allowed": self.origin_gate_allowed,
            "origin_gate_reason": self.origin_gate_reason,
            "verified_at_utc": self.verified_at_utc,
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.canonical_payload()
        data["attestation_digest"] = self.attestation_digest
        data["details"] = dict(self.details)
        return data


def _is_spoofed_branch_ref(head_ref: str, *, is_cross_repo: bool | None, same_repo: bool) -> bool:
    if not head_ref or _has_control_or_null(head_ref):
        return True
    if ".." in head_ref or "\\" in head_ref:
        return True
    normalized = head_ref.strip().lower()
    if normalized.startswith("/") or "//" in normalized:
        return True
    is_protected_claim = any(
        normalized == prefix or normalized.startswith(prefix)
        for prefix in PROTECTED_BRANCH_PREFIXES
    )
    return bool(is_protected_claim and (is_cross_repo is not False or not same_repo))


def _build_receipt(
    provenance: PROriginProvenanceInput,
    *,
    allowed: bool,
    reason: str,
    parent_chain_digest: str,
    origin_gate_decision: PROriginGateDecision | None = None,
    details: dict[str, Any] | None = None,
) -> PROriginPQCReceipt:
    gate_allowed = bool(origin_gate_decision.allowed) if origin_gate_decision else False
    gate_reason = origin_gate_decision.reason if origin_gate_decision else ""
    verified_at = provenance.verified_at_utc or _utc_now_iso()
    fields: dict[str, Any] = {
        "schema_version": ATTESTATION_SCHEMA_VERSION,
        "attestation_algorithm": ATTESTATION_ALGORITHM,
        "allowed": bool(allowed),
        "reason": reason,
        "pr_number": provenance.pr_number,
        "head_sha": provenance.head_sha,
        "head_ref": provenance.head_ref,
        "base_ref": provenance.base_ref,
        "author_login": provenance.author_login,
        "author_association": provenance.author_association,
        "is_cross_repository": provenance.is_cross_repository,
        "head_repo_full_name": provenance.head_repo_full_name,
        "base_repo_full_name": provenance.base_repo_full_name,
        "parent_chain_digest": parent_chain_digest,
        "origin_gate_allowed": gate_allowed,
        "origin_gate_reason": gate_reason,
        "verified_at_utc": verified_at,
    }
    digest = compute_attestation_digest(fields)
    return PROriginPQCReceipt(
        allowed=bool(allowed),
        reason=reason,
        pr_number=provenance.pr_number,
        head_sha=provenance.head_sha,
        head_ref=provenance.head_ref,
        base_ref=provenance.base_ref,
        author_login=provenance.author_login,
        author_association=provenance.author_association,
        is_cross_repository=provenance.is_cross_repository,
        head_repo_full_name=provenance.head_repo_full_name,
        base_repo_full_name=provenance.base_repo_full_name,
        parent_chain_digest=parent_chain_digest,
        origin_gate_allowed=gate_allowed,
        origin_gate_reason=gate_reason,
        attestation_algorithm=ATTESTATION_ALGORITHM,
        attestation_digest=digest,
        schema_version=ATTESTATION_SCHEMA_VERSION,
        verified_at_utc=verified_at,
        details=dict(details or {}),
    )


def verify_pr_origin_provenance(
    provenance: PROriginProvenanceInput,
    *,
    repo_dir: str | None = None,
    approval_receipt: Mapping[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> PROriginPQCReceipt:
    """Fail-closed PR-origin provenance and fork-boundary SHA-384 verifier."""
    if not isinstance(provenance, PROriginProvenanceInput):
        empty = PROriginProvenanceInput(pr_number=0, head_sha="", head_ref="")
        return _build_receipt(
            empty,
            allowed=False,
            reason=REASON_INVALID_INPUT,
            parent_chain_digest=compute_parent_chain_digest(()),
            details={"error": "provenance_must_be_PR_origin_provenance_input"},
        )

    parent_chain_digest = compute_parent_chain_digest(provenance.parent_shas)

    head_repo = (provenance.head_repo_full_name or "").strip()
    base_repo = (provenance.base_repo_full_name or "").strip()
    if (
        provenance.pr_number <= 0
        or provenance.is_cross_repository is None
        or not head_repo
        or not base_repo
        or _has_control_or_null(head_repo)
        or _has_control_or_null(base_repo)
    ):
        return _build_receipt(
            provenance,
            allowed=False,
            reason=REASON_MISSING_ORIGIN_METADATA,
            parent_chain_digest=parent_chain_digest,
        )

    same_repo = head_repo.lower() == base_repo.lower()
    if provenance.is_cross_repository is not False or not same_repo:
        return _build_receipt(
            provenance,
            allowed=False,
            reason=REASON_UNVERIFIED_FORK_ORIGIN,
            parent_chain_digest=parent_chain_digest,
            details={
                "is_cross_repository": provenance.is_cross_repository,
                "head_repo_full_name": head_repo,
                "base_repo_full_name": base_repo,
            },
        )

    if _is_spoofed_branch_ref(
        provenance.head_ref,
        is_cross_repo=provenance.is_cross_repository,
        same_repo=same_repo,
    ):
        return _build_receipt(
            provenance,
            allowed=False,
            reason=REASON_SPOOFED_BRANCH_PREFIX,
            parent_chain_digest=parent_chain_digest,
            details={"head_ref": provenance.head_ref},
        )

    if not _is_valid_commit_sha(provenance.head_sha):
        return _build_receipt(
            provenance,
            allowed=False,
            reason=REASON_INVALID_COMMIT_SHA,
            parent_chain_digest=parent_chain_digest,
        )

    if not provenance.commit_chain_verified or not provenance.commit_signature_verified:
        return _build_receipt(
            provenance,
            allowed=False,
            reason=REASON_UNSIGNED_COMMIT_CHAIN,
            parent_chain_digest=parent_chain_digest,
            details={
                "commit_chain_verified": provenance.commit_chain_verified,
                "commit_signature_verified": provenance.commit_signature_verified,
            },
        )

    if provenance.expected_parent_chain_digest is not None:
        expected = str(provenance.expected_parent_chain_digest).strip().lower()
        if not hmac.compare_digest(parent_chain_digest, expected):
            return _build_receipt(
                provenance,
                allowed=False,
                reason=REASON_BROKEN_PARENT_CHAIN,
                parent_chain_digest=parent_chain_digest,
                details={"expected_parent_chain_digest": expected},
            )

    if provenance.approved_head_sha is not None:
        approved_sha = str(provenance.approved_head_sha).strip().lower()
        if not _is_valid_commit_sha(approved_sha) or not hmac.compare_digest(
            provenance.head_sha.strip().lower(), approved_sha
        ):
            return _build_receipt(
                provenance,
                allowed=False,
                reason=REASON_SHA_MISMATCH_AFTER_APPROVAL,
                parent_chain_digest=parent_chain_digest,
                details={"approved_head_sha": approved_sha, "head_sha": provenance.head_sha},
            )

    gate_decision = evaluate_pr_origin_gate(
        provenance.to_pr_mapping(),
        repo_dir=repo_dir,
        base_repo_full_name=base_repo,
        approval_receipt=approval_receipt,
        now_utc=now_utc,
    )
    if not gate_decision.allowed:
        reason = (
            REASON_SHA_MISMATCH_AFTER_APPROVAL
            if gate_decision.reason == REASON_BLOCKED_SHA_MISMATCH
            else REASON_ORIGIN_GATE_BLOCKED
        )
        return _build_receipt(
            provenance,
            allowed=False,
            reason=reason,
            parent_chain_digest=parent_chain_digest,
            origin_gate_decision=gate_decision,
            details={"origin_gate_reason": gate_decision.reason},
        )

    return _build_receipt(
        provenance,
        allowed=True,
        reason=REASON_PROVENANCE_VERIFIED,
        parent_chain_digest=parent_chain_digest,
        origin_gate_decision=gate_decision,
    )


def verify_pr_origin_pqc_receipt(
    receipt: PROriginPQCReceipt | Mapping[str, Any],
    *,
    expected_digest: str | None = None,
) -> bool:
    """Independently verify a ``SHA-384`` provenance receipt in constant time."""
    if isinstance(receipt, PROriginPQCReceipt):
        payload = receipt.canonical_payload()
        actual_digest = receipt.attestation_digest
        algorithm = receipt.attestation_algorithm
    elif isinstance(receipt, Mapping):
        algorithm = str(receipt.get("attestation_algorithm", ""))
        actual_digest = str(receipt.get("attestation_digest", ""))
        payload = {
            "schema_version": receipt.get("schema_version"),
            "attestation_algorithm": receipt.get("attestation_algorithm"),
            "allowed": receipt.get("allowed"),
            "reason": receipt.get("reason"),
            "pr_number": receipt.get("pr_number"),
            "head_sha": receipt.get("head_sha"),
            "head_ref": receipt.get("head_ref"),
            "base_ref": receipt.get("base_ref"),
            "author_login": receipt.get("author_login"),
            "author_association": receipt.get("author_association"),
            "is_cross_repository": receipt.get("is_cross_repository"),
            "head_repo_full_name": receipt.get("head_repo_full_name"),
            "base_repo_full_name": receipt.get("base_repo_full_name"),
            "parent_chain_digest": receipt.get("parent_chain_digest"),
            "origin_gate_allowed": receipt.get("origin_gate_allowed"),
            "origin_gate_reason": receipt.get("origin_gate_reason"),
            "verified_at_utc": receipt.get("verified_at_utc"),
        }
    else:
        return False

    if algorithm != ATTESTATION_ALGORITHM:
        return False
    if not _HEX_SHA384_RE.fullmatch(actual_digest):
        return False

    recomputed = compute_attestation_digest(payload)
    if not hmac.compare_digest(recomputed, actual_digest):
        return False
    if expected_digest is not None:
        return hmac.compare_digest(recomputed, str(expected_digest).strip().lower())
    return True


__all__ = [
    "ATTESTATION_ALGORITHM",
    "ATTESTATION_DOMAIN_SEPARATOR",
    "ATTESTATION_SCHEMA_VERSION",
    "PROTECTED_BRANCH_PREFIXES",
    "REASON_BROKEN_PARENT_CHAIN",
    "REASON_INVALID_COMMIT_SHA",
    "REASON_INVALID_INPUT",
    "REASON_MISSING_ORIGIN_METADATA",
    "REASON_ORIGIN_GATE_BLOCKED",
    "REASON_PROVENANCE_VERIFIED",
    "REASON_SHA_MISMATCH_AFTER_APPROVAL",
    "REASON_SPOOFED_BRANCH_PREFIX",
    "REASON_UNSIGNED_COMMIT_CHAIN",
    "REASON_UNVERIFIED_FORK_ORIGIN",
    "PROriginPQCReceipt",
    "PROriginProvenanceInput",
    "compute_attestation_digest",
    "compute_parent_chain_digest",
    "verify_pr_origin_pqc_receipt",
    "verify_pr_origin_provenance",
]
