"""Triple-lock gate for offline sandbox verification, Bucket-A airlock, and Tier-B consent."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from fractalpus.metabolic.sandbox_solver import SandboxReceipt

REQUIRED_LOCKS: tuple[str, ...] = (
    "offline_tests_green",
    "bucket_a_airlock_clean",
    "tier_b_human_consent",
)

_PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {
        "todo",
        "placeholder",
        "none",
        "null",
        "tbd",
        "changeme",
        "example",
        "xxx",
    }
)

_AIRLOCK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret:api_key_sk",
        re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_\-]{8,}\b"),
    ),
    (
        "secret:github_token",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    ),
    (
        "secret:aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    (
        "secret:bearer_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"),
    ),
    (
        "path:windows_user_path",
        re.compile(r"\b[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"']+"),
    ),
    (
        "path:posix_user_path",
        re.compile(r"(?:/Users|/home)/[^/\s\"']+/"),
    ),
)


@dataclass(frozen=True)
class TierBConsentToken:
    """Human-issued Tier-B consent token required to unlock submission readiness."""

    token: str
    approver: str = ""
    checksum: str = ""

    def is_valid(self) -> bool:
        """Return True when the token is non-empty and not a placeholder."""
        normalized = self.token.strip().lower()
        if not normalized:
            return False
        return normalized not in _PLACEHOLDER_TOKENS


@dataclass(frozen=True)
class TripleLockVerdict:
    """Structured result of evaluating all three safety locks."""

    status: str
    ready_for_human_submit: bool
    locks: dict[str, bool]
    missing_locks: list[str]
    airlock_findings: list[str]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the verdict to a JSON-compatible dictionary."""
        return {
            "status": self.status,
            "ready_for_human_submit": self.ready_for_human_submit,
            "locks": dict(self.locks),
            "missing_locks": list(self.missing_locks),
            "airlock_findings": list(self.airlock_findings),
        }


def scan_bucket_a_airlock(content: str) -> list[str]:
    """Scan text for secrets and machine-local host paths.

    Returns redacted category descriptions only; never echoes matched values.
    """
    if not content:
        return []
    findings: list[str] = []
    for category, pattern in _AIRLOCK_PATTERNS:
        if pattern.search(content):
            findings.append(category)
    return findings


def validate_tier_b_consent(consent: TierBConsentToken | str | None) -> bool:
    """Validate a Tier-B consent token object or raw token string."""
    if consent is None:
        return False
    if isinstance(consent, TierBConsentToken):
        return consent.is_valid()
    if isinstance(consent, str):
        return TierBConsentToken(token=consent).is_valid()
    return False


def evaluate_triple_lock(
    *,
    receipt: SandboxReceipt | None,
    content: str = "",
    consent: TierBConsentToken | str | None = None,
) -> TripleLockVerdict:
    """Evaluate all three locks required before human submission."""
    airlock_findings = scan_bucket_a_airlock(content)

    offline_tests_green = (
        isinstance(receipt, SandboxReceipt)
        and receipt.exit_code == 0
        and receipt.passed is True
        and receipt.network_disabled is True
    )
    bucket_a_airlock_clean = len(airlock_findings) == 0
    tier_b_human_consent = validate_tier_b_consent(consent)

    locks: dict[str, bool] = {
        "offline_tests_green": offline_tests_green,
        "bucket_a_airlock_clean": bucket_a_airlock_clean,
        "tier_b_human_consent": tier_b_human_consent,
    }
    missing_locks = [lock for lock in REQUIRED_LOCKS if not locks[lock]]
    all_passed = len(missing_locks) == 0

    return TripleLockVerdict(
        status="ready_for_human_submit" if all_passed else "blocked",
        ready_for_human_submit=all_passed,
        locks=locks,
        missing_locks=missing_locks,
        airlock_findings=airlock_findings,
    )
