"""Live Epistemic Honesty Ladder receipt auditor (FY-3 #9055).

Pure Python 3.10+ standard library only. Enforces strict provenance separation
between ``mock_only``, ``unit_verified``, ``integration_verified``, and
``live_verified`` claims with fail-closed ``HONESTY_LADDER_VIOLATION`` errors
and ``SHA-384`` artifact hash provenance verification.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

SCHEMA_VERSION = "1.0"
HONESTY_LADDER_ERROR_CODE = "HONESTY_LADDER_VIOLATION"

ProvenanceLevel = Literal[
    "mock_only",
    "unit_verified",
    "integration_verified",
    "live_verified",
]
PROVENANCE_LEVELS: tuple[ProvenanceLevel, ...] = (
    "mock_only",
    "unit_verified",
    "integration_verified",
    "live_verified",
)
PROVENANCE_RANK: dict[str, int] = {
    level: idx for idx, level in enumerate(PROVENANCE_LEVELS)
}

_SHA384_HEX_RE = re.compile(r"^[0-9a-fA-F]{96}$")
_MOCK_MARKERS: frozenset[str] = frozenset(
    {
        "mock",
        "mock_only",
        "mocked",
        "simulated",
        "synthetic",
        "synthetic_smoke",
        "fake",
        "stub",
        "degraded",
    }
)
_LIVE_EVIDENCE_CLASSES: frozenset[str] = frozenset(
    {
        "live_external_receipt",
        "live_local_os_or_fs",
        "live_verified",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class HonestyLadderViolationError(RuntimeError):
    """Raised fail-closed when a receipt violates the Honesty Ladder."""

    def __init__(
        self,
        message: str,
        *,
        claimed_level: str,
        classified_level: str,
        violations: Sequence[str] = (),
        error_code: str = HONESTY_LADDER_ERROR_CODE,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.claimed_level = claimed_level
        self.classified_level = classified_level
        self.violations = tuple(violations)


@dataclass(frozen=True)
class HonestyAuditResult:
    """Structured fail-closed result returned by :func:`audit_honesty_ladder`."""

    honesty_ok: bool
    claimed_level: str
    classified_level: str
    error_code: str | None = None
    violations: tuple[str, ...] = ()
    verified_artifacts: tuple[dict[str, str], ...] = ()
    checked_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "honesty_ok": self.honesty_ok,
            "claimed_level": self.claimed_level,
            "classified_level": self.classified_level,
            "error_code": self.error_code,
            "violations": list(self.violations),
            "verified_artifacts": [dict(item) for item in self.verified_artifacts],
            "checked_utc": self.checked_utc,
        }


def compute_file_sha384(path: str | Path) -> str:
    """Compute the lowercase hexadecimal SHA-384 digest of a file."""
    target = Path(path)
    digest = hashlib.sha384()
    with target.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha384_provenance(
    artifacts: Sequence[Mapping[str, Any] | str],
    *,
    require_at_least_one: bool = False,
) -> tuple[list[dict[str, str]], list[str]]:
    """Validate SHA-384 digest provenance for a sequence of artifacts.

    Each artifact entry should be a mapping containing ``sha384`` (a 96-hex
    SHA-384 digest) and an optional ``path``. When ``path`` is supplied, the
    file must exist and its actual bytes must match ``sha384``.
    """
    verified: list[dict[str, str]] = []
    violations: list[str] = []

    if not artifacts:
        if require_at_least_one:
            violations.append("missing SHA-384 artifact provenance for live_verified claim")
        return verified, violations

    for idx, entry in enumerate(artifacts):
        if isinstance(entry, str):
            violations.append(
                f"artifact[{idx}] {entry!r} is missing a SHA-384 digest"
            )
            continue
        if not isinstance(entry, Mapping):
            violations.append(f"artifact[{idx}] must be a mapping with a sha384 digest")
            continue

        raw_digest = str(entry.get("sha384") or "").strip().lower()
        raw_path = str(entry.get("path") or "").strip()

        if not raw_digest:
            label = raw_path or f"artifact[{idx}]"
            violations.append(f"missing SHA-384 digest for {label}")
            continue
        if not _SHA384_HEX_RE.match(raw_digest):
            label = raw_path or f"artifact[{idx}]"
            violations.append(
                f"malformed SHA-384 digest for {label}: expected 96 hex chars"
            )
            continue

        if raw_path:
            target = Path(raw_path)
            if not target.is_file():
                violations.append(f"artifact path does not exist: {raw_path}")
                continue
            actual_digest = compute_file_sha384(target)
            if actual_digest != raw_digest:
                violations.append(
                    f"SHA-384 mismatch for {raw_path}: "
                    f"expected {raw_digest}, got {actual_digest}"
                )
                continue

        record: dict[str, str] = {"sha384": raw_digest}
        if raw_path:
            record["path"] = raw_path
        verified.append(record)

    if require_at_least_one and not verified and not violations:
        violations.append("no verified SHA-384 artifacts available")

    return verified, violations


def _is_mocked_evidence(evidence: Mapping[str, Any]) -> bool:
    for flag in ("is_mock", "mocked", "simulated", "synthetic", "synthetic_smoke"):
        if evidence.get(flag) is True:
            return True
    for key in ("execution_mode", "evidence_class", "mode"):
        value = str(evidence.get(key) or "").strip().lower()
        if value in _MOCK_MARKERS:
            return True
    return False


def _has_real_command_receipt(evidence: Mapping[str, Any]) -> bool:
    command = evidence.get("command")
    exit_code = evidence.get("exit_code")
    if not isinstance(command, str) or not command.strip():
        return False
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        return False
    return exit_code == 0


def classify_evidence_provenance(evidence: Mapping[str, Any]) -> ProvenanceLevel:
    """Strictly classify an evidence bundle into a Honesty Ladder level."""
    if _is_mocked_evidence(evidence):
        return "mock_only"

    has_cmd = _has_real_command_receipt(evidence)
    evidence_class = str(evidence.get("evidence_class") or "").strip().lower()
    is_live_ctx = (
        evidence.get("live_execution") is True
        or evidence.get("is_live") is True
        or evidence_class in _LIVE_EVIDENCE_CLASSES
    )
    artifacts = evidence.get("artifacts")
    artifact_seq: Sequence[Mapping[str, Any] | str] = (
        artifacts if isinstance(artifacts, Sequence) and not isinstance(artifacts, (str, bytes)) else ()
    )

    if has_cmd and is_live_ctx and artifact_seq:
        verified, violations = verify_sha384_provenance(
            artifact_seq,
            require_at_least_one=True,
        )
        if verified and not violations:
            return "live_verified"

    is_integration = (
        evidence.get("integration_verified") is True
        or str(evidence.get("test_scope") or "").strip().lower() == "integration"
    )
    if is_integration or has_cmd:
        return "integration_verified"

    if (
        evidence.get("unit_verified") is True
        or evidence.get("unit_only") is True
        or str(evidence.get("test_scope") or "").strip().lower() == "unit"
    ):
        return "unit_verified"

    return "mock_only"


def audit_honesty_ladder(
    claimed_level: str,
    evidence: Mapping[str, Any],
    *,
    raise_on_violation: bool = False,
) -> HonestyAuditResult:
    """Audit a claimed Honesty Ladder level against its evidence bundle fail-closed."""
    normalized_claim = str(claimed_level or "").strip().lower()
    classified = classify_evidence_provenance(evidence)
    violations: list[str] = []
    verified_artifacts: list[dict[str, str]] = []

    if normalized_claim not in PROVENANCE_RANK:
        violations.append(
            f"invalid claimed_level {claimed_level!r}; expected one of {PROVENANCE_LEVELS}"
        )
    else:
        artifacts = evidence.get("artifacts")
        artifact_seq: Sequence[Mapping[str, Any] | str] = (
            artifacts
            if isinstance(artifacts, Sequence) and not isinstance(artifacts, (str, bytes))
            else ()
        )
        if normalized_claim == "live_verified":
            if _is_mocked_evidence(evidence):
                violations.append(
                    "live_verified claim rejected: evidence is mocked/simulated/synthetic"
                )
            if not _has_real_command_receipt(evidence):
                violations.append(
                    "live_verified claim rejected: missing real command and exit_code==0 receipt"
                )
            evidence_class = str(evidence.get("evidence_class") or "").strip().lower()
            is_live_ctx = (
                evidence.get("live_execution") is True
                or evidence.get("is_live") is True
                or evidence_class in _LIVE_EVIDENCE_CLASSES
            )
            if not is_live_ctx:
                violations.append(
                    "live_verified claim rejected: missing live execution context"
                )
            verified_artifacts, sha_violations = verify_sha384_provenance(
                artifact_seq,
                require_at_least_one=True,
            )
            violations.extend(sha_violations)
        elif artifact_seq:
            verified_artifacts, _ = verify_sha384_provenance(
                artifact_seq,
                require_at_least_one=False,
            )

        if PROVENANCE_RANK[normalized_claim] > PROVENANCE_RANK[classified]:
            violations.append(
                f"provenance inflation: claimed {normalized_claim!r} but evidence "
                f"only supports {classified!r}"
            )

    honesty_ok = not violations
    error_code = None if honesty_ok else HONESTY_LADDER_ERROR_CODE
    result = HonestyAuditResult(
        honesty_ok=honesty_ok,
        claimed_level=normalized_claim,
        classified_level=classified,
        error_code=error_code,
        violations=tuple(violations),
        verified_artifacts=tuple(verified_artifacts),
    )
    if not honesty_ok and raise_on_violation:
        raise HonestyLadderViolationError(
            f"{HONESTY_LADDER_ERROR_CODE}: {'; '.join(violations)}",
            claimed_level=normalized_claim,
            classified_level=classified,
            violations=violations,
        )
    return result


def compare_provenance_levels(
    outgoing_level: str,
    incoming_level: str,
) -> tuple[bool, str | None]:
    """Check whether a handoff inflates a claim's Honesty Ladder tier.

    Unrecognized or unverified labels (e.g. ``""``, ``"unverified"``,
    ``"hypothesis"``) are treated as rank ``-1`` so any promotion into a
    verified tier is caught fail-closed.
    """
    out_norm = str(outgoing_level or "").strip().lower()
    in_norm = str(incoming_level or "").strip().lower()
    out_rank = PROVENANCE_RANK.get(out_norm, -1)
    in_rank = PROVENANCE_RANK.get(in_norm, -1)
    if in_rank > out_rank:
        out_label = out_norm or "unverified"
        in_label = in_norm or "unverified"
        return (
            True,
            f"provenance inflation across handoff: {out_label!r} -> {in_label!r}",
        )
    return False, None


__all__ = [
    "HONESTY_LADDER_ERROR_CODE",
    "PROVENANCE_LEVELS",
    "PROVENANCE_RANK",
    "SCHEMA_VERSION",
    "HonestyAuditResult",
    "HonestyLadderViolationError",
    "audit_honesty_ladder",
    "classify_evidence_provenance",
    "compare_provenance_levels",
    "compute_file_sha384",
    "verify_sha384_provenance",
]
