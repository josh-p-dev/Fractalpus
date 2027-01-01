"""CNSA 2.0 Post-Quantum Algorithm-Agility Compliance Matrix Verifier (pure stdlib).

Evaluates approved CNSA 2.0 algorithms against deprecated/weak algorithms under
fail-closed ``pqc_strict`` policy and verifies real SHA-384/SHA-512 digest
agility via :mod:`fractalpus.security.cnsa2_digest`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.security import cnsa2_digest

SCHEMA_VERSION: str = "1.0"

APPROVED_CNSA2_ALGORITHMS: tuple[str, ...] = (
    "SLH-DSA-SHAKE-256f",
    "SLH-DSA-SHA2-256f",
    "ML-DSA-87",
    "SHA-384",
    "SHA-512",
)

DEPRECATED_ALGORITHMS: tuple[str, ...] = (
    "DSA",
    "DH-22",
    "ECDSA-P256",
    "P-256",
    "Ed25519",
    "SHA-1",
    "MD5",
)

_APPROVED_BY_KEY: dict[str, str] = {
    alg.strip().lower(): alg for alg in APPROVED_CNSA2_ALGORITHMS
}
_DEPRECATED_BY_KEY: dict[str, str] = {
    alg.strip().lower(): alg for alg in DEPRECATED_ALGORITHMS
}
_DIGEST_ALG_MAP: dict[str, str] = {
    "sha-384": "sha384",
    "sha384": "sha384",
    "sha-512": "sha512",
    "sha512": "sha512",
}


class AlgorithmPolicyError(ValueError):
    """Raised when a deprecated or unknown algorithm violates PQC policy."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_key(algorithm: str) -> str:
    if not isinstance(algorithm, str) or not algorithm.strip():
        raise AlgorithmPolicyError(
            f"Algorithm name must be a non-empty string, got {algorithm!r}"
        )
    return algorithm.strip().lower()


@dataclass(frozen=True)
class AlgorithmMatrixEntry:
    """Single algorithm evaluation entry in the CNSA 2.0 compliance matrix."""

    algorithm: str
    classification: str  # "approved" | "deprecated" | "unknown"
    allowed: bool
    blocked: bool
    pqc_strict: bool
    digest_verified: bool = False
    digest_alg: str = ""
    digest_hex: str = ""
    reason: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "algorithm": self.algorithm,
            "classification": self.classification,
            "allowed": self.allowed,
            "blocked": self.blocked,
            "pqc_strict": self.pqc_strict,
            "digest_verified": self.digest_verified,
            "digest_alg": self.digest_alg,
            "digest_hex": self.digest_hex,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AlgorithmAgilityMatrixReport:
    """Summary report for a full CNSA 2.0 algorithm-agility matrix check."""

    schema_version: str
    pqc_strict: bool
    checked_utc: str
    approved_results: tuple[AlgorithmMatrixEntry, ...]
    deprecated_results: tuple[AlgorithmMatrixEntry, ...]
    all_approved_passed: bool
    all_deprecated_blocked: bool
    bypasses: tuple[str, ...]
    digest_agility_verified: bool
    ok: bool

    def __bool__(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pqc_strict": self.pqc_strict,
            "checked_utc": self.checked_utc,
            "approved_results": [entry.to_dict() for entry in self.approved_results],
            "deprecated_results": [entry.to_dict() for entry in self.deprecated_results],
            "all_approved_passed": self.all_approved_passed,
            "all_deprecated_blocked": self.all_deprecated_blocked,
            "bypasses": list(self.bypasses),
            "digest_agility_verified": self.digest_agility_verified,
            "ok": self.ok,
        }


def evaluate_algorithm_policy(
    algorithm: str,
    *,
    pqc_strict: bool = True,
    probe_payload: bytes = b"cnsa2-pqc-agility-probe",
) -> AlgorithmMatrixEntry:
    """Evaluate a single algorithm against CNSA 2.0 PQC policy.

    When ``pqc_strict=True``, deprecated or unknown algorithms raise
    :class:`AlgorithmPolicyError` fail-closed.
    """
    key = _normalize_key(algorithm)

    if key in _APPROVED_BY_KEY:
        canonical = _APPROVED_BY_KEY[key]
        digest_alg = _DIGEST_ALG_MAP.get(key, "")
        if digest_alg:
            digest_hex = cnsa2_digest.hash_bytes(probe_payload, alg=digest_alg)
            verify_res = cnsa2_digest.verify_digest(
                probe_payload, digest_hex, alg=digest_alg
            )
            return AlgorithmMatrixEntry(
                algorithm=canonical,
                classification="approved",
                allowed=verify_res.ok,
                blocked=not verify_res.ok,
                pqc_strict=pqc_strict,
                digest_verified=verify_res.ok,
                digest_alg=digest_alg,
                digest_hex=digest_hex,
                reason=verify_res.reason,
            )
        return AlgorithmMatrixEntry(
            algorithm=canonical,
            classification="approved",
            allowed=True,
            blocked=False,
            pqc_strict=pqc_strict,
            digest_verified=False,
            reason="approved CNSA 2.0 algorithm",
        )

    if key in _DEPRECATED_BY_KEY:
        canonical = _DEPRECATED_BY_KEY[key]
        if pqc_strict:
            raise AlgorithmPolicyError(
                f"Rejected deprecated algorithm under pqc_strict=True: {algorithm!r}"
            )
        return AlgorithmMatrixEntry(
            algorithm=canonical,
            classification="deprecated",
            allowed=True,
            blocked=False,
            pqc_strict=False,
            reason="deprecated algorithm allowed only because pqc_strict=False",
        )

    if pqc_strict:
        raise AlgorithmPolicyError(
            f"Rejected unknown algorithm under pqc_strict=True: {algorithm!r}"
        )
    return AlgorithmMatrixEntry(
        algorithm=algorithm.strip(),
        classification="unknown",
        allowed=True,
        blocked=False,
        pqc_strict=False,
        reason="unknown algorithm allowed only because pqc_strict=False",
    )


def run_pqc_algorithm_agility_matrix(
    *,
    pqc_strict: bool = True,
    approved_algorithms: Iterable[str] | None = None,
    deprecated_algorithms: Iterable[str] | None = None,
    probe_payload: bytes = b"cnsa2-pqc-agility-probe",
) -> AlgorithmAgilityMatrixReport:
    """Run the full CNSA 2.0 algorithm-agility compliance matrix."""
    approved_list = (
        tuple(approved_algorithms)
        if approved_algorithms is not None
        else APPROVED_CNSA2_ALGORITHMS
    )
    deprecated_list = (
        tuple(deprecated_algorithms)
        if deprecated_algorithms is not None
        else DEPRECATED_ALGORITHMS
    )

    approved_results: list[AlgorithmMatrixEntry] = []
    for alg in approved_list:
        try:
            entry = evaluate_algorithm_policy(
                alg, pqc_strict=pqc_strict, probe_payload=probe_payload
            )
        except AlgorithmPolicyError as exc:
            entry = AlgorithmMatrixEntry(
                algorithm=str(alg),
                classification="approved",
                allowed=False,
                blocked=True,
                pqc_strict=pqc_strict,
                reason=str(exc),
            )
        approved_results.append(entry)

    deprecated_results: list[AlgorithmMatrixEntry] = []
    bypasses: list[str] = []
    for alg in deprecated_list:
        try:
            entry = evaluate_algorithm_policy(
                alg, pqc_strict=pqc_strict, probe_payload=probe_payload
            )
        except AlgorithmPolicyError as exc:
            entry = AlgorithmMatrixEntry(
                algorithm=str(alg),
                classification="deprecated",
                allowed=False,
                blocked=True,
                pqc_strict=pqc_strict,
                reason=str(exc),
            )
        else:
            if entry.allowed:
                bypasses.append(entry.algorithm)
        deprecated_results.append(entry)

    all_approved_passed = bool(approved_results) and all(
        entry.allowed and entry.classification == "approved"
        for entry in approved_results
    )
    all_deprecated_blocked = all(entry.blocked for entry in deprecated_results)
    digest_entries = [
        entry
        for entry in approved_results
        if _normalize_key(entry.algorithm) in _DIGEST_ALG_MAP
    ]
    digest_agility_verified = bool(digest_entries) and all(
        entry.digest_verified for entry in digest_entries
    )
    ok = (
        all_approved_passed
        and all_deprecated_blocked
        and not bypasses
        and digest_agility_verified
    )

    return AlgorithmAgilityMatrixReport(
        schema_version=SCHEMA_VERSION,
        pqc_strict=pqc_strict,
        checked_utc=_utc_now_iso(),
        approved_results=tuple(approved_results),
        deprecated_results=tuple(deprecated_results),
        all_approved_passed=all_approved_passed,
        all_deprecated_blocked=all_deprecated_blocked,
        bypasses=tuple(bypasses),
        digest_agility_verified=digest_agility_verified,
        ok=ok,
    )
