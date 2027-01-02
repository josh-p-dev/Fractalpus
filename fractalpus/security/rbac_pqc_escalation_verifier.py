"""RBAC Least-Privilege & Privilege-Escalation Fail-Closed PQC Verifier.

Pure Python 3.10+ standard library only. Evaluates role-based access control
decisions against ``fractalpus.security.rbac`` and emits deterministic
``SHA-384`` policy attestation receipts for:

1. Least-privilege approval for ``VIEWER``, ``OPERATOR``, and ``ADMIN`` scopes.
2. Fail-closed rejection of vertical/horizontal privilege escalation, spoofed
   role header overrides, expired/missing/invalid tokens, and tampered claims.
3. Fail-closed denial of unrecognized/malformed roles or unknown capabilities.
4. Canonical JSON + ``SHA-384`` receipt integrity verification.

Zero raw tokens, token prefixes, secrets, or internal host paths are ever
emitted in denied messages or attestation receipts.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.security.rbac import (
    ROLE_CAPABILITIES,
    RBACTokenRegistry,
    RoleScope,
    role_has_capability,
)

__all__ = [
    "KNOWN_CAPABILITIES",
    "PolicyAttestationReceipt",
    "RBACVerificationCase",
    "RBACVerificationReport",
    "build_attestation_receipt",
    "compute_receipt_digest",
    "evaluate_policy_request",
    "verify_least_privilege_suite",
    "verify_receipt_integrity",
]

KNOWN_CAPABILITIES: frozenset[str] = frozenset().union(*ROLE_CAPABILITIES.values())

_HOST_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/(?:Users|home|var|etc|tmp)/)\S+")
_RECEIPT_VERSION = "hx1.rbac.pqc.v1"


@dataclass(frozen=True)
class PolicyAttestationReceipt:
    """Deterministic SHA-384 attestation receipt for an RBAC evaluation."""

    schema_version: str
    evaluated_utc: str
    verdict: str
    allowed: bool
    status_code: int
    reason_code: str
    role: str
    capability: str
    message: str
    role_matrix_digest: str
    digest_sha384: str

    def to_payload(self) -> dict[str, Any]:
        """Return canonical payload covered by ``digest_sha384``."""
        return {
            "allowed": self.allowed,
            "capability": self.capability,
            "evaluated_utc": self.evaluated_utc,
            "message": self.message,
            "reason_code": self.reason_code,
            "role": self.role,
            "role_matrix_digest": self.role_matrix_digest,
            "schema_version": self.schema_version,
            "status_code": self.status_code,
            "verdict": self.verdict,
        }


@dataclass(frozen=True)
class RBACVerificationCase:
    """Single evaluated verification case with its attestation receipt."""

    case_id: str
    expected_allowed: bool
    passed: bool
    receipt: PolicyAttestationReceipt


@dataclass(frozen=True)
class RBACVerificationReport:
    """Aggregated result of least-privilege and escalation verification."""

    all_passed: bool
    total_cases: int
    passed_cases: int
    failed_cases: int
    cases: tuple[RBACVerificationCase, ...]
    summary_digest_sha384: str


def _canonical_json(data: dict[str, Any]) -> bytes:
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _format_utc(now: datetime | None = None) -> str:
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def _role_matrix_digest() -> str:
    matrix = {
        role.value: sorted(caps)
        for role, caps in sorted(ROLE_CAPABILITIES.items(), key=lambda item: item[0].value)
    }
    return hashlib.sha384(_canonical_json(matrix)).hexdigest()


def _sanitize_message(message: str, *, sensitive_token: str = "") -> str:
    text = str(message or "")
    token = str(sensitive_token or "").strip()
    if token:
        text = text.replace(token, "[REDACTED]")
        if len(token) >= 6:
            text = text.replace(token[:6], "[REDACTED]")
    text = _HOST_PATH_RE.sub("[PATH_REDACTED]", text)
    return text


def compute_receipt_digest(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-384 hex digest over a receipt payload mapping."""
    return hashlib.sha384(_canonical_json(payload)).hexdigest()


def build_attestation_receipt(
    *,
    allowed: bool,
    status_code: int,
    reason_code: str,
    role: str,
    capability: str,
    message: str,
    now: datetime | None = None,
    sensitive_token: str = "",
) -> PolicyAttestationReceipt:
    """Construct a signed-by-digest ``PolicyAttestationReceipt``."""
    evaluated_utc = _format_utc(now)
    safe_message = _sanitize_message(message, sensitive_token=sensitive_token)
    verdict = "allow" if allowed else "deny"
    matrix_digest = _role_matrix_digest()
    payload = {
        "allowed": bool(allowed),
        "capability": str(capability or ""),
        "evaluated_utc": evaluated_utc,
        "message": safe_message,
        "reason_code": str(reason_code or ""),
        "role": str(role or ""),
        "role_matrix_digest": matrix_digest,
        "schema_version": _RECEIPT_VERSION,
        "status_code": int(status_code),
        "verdict": verdict,
    }
    digest = compute_receipt_digest(payload)
    return PolicyAttestationReceipt(
        schema_version=_RECEIPT_VERSION,
        evaluated_utc=evaluated_utc,
        verdict=verdict,
        allowed=bool(allowed),
        status_code=int(status_code),
        reason_code=str(reason_code or ""),
        role=str(role or ""),
        capability=str(capability or ""),
        message=safe_message,
        role_matrix_digest=matrix_digest,
        digest_sha384=digest,
    )


def verify_receipt_integrity(receipt: PolicyAttestationReceipt) -> bool:
    """Return True iff *receipt*'s SHA-384 digest matches its canonical payload."""
    if not isinstance(receipt, PolicyAttestationReceipt):
        return False
    expected = compute_receipt_digest(receipt.to_payload())
    return expected == receipt.digest_sha384 and (
        receipt.role_matrix_digest == _role_matrix_digest()
    )


def _resolve_role(raw_role: str | RoleScope | None) -> RoleScope | None:
    if raw_role is None:
        return None
    if isinstance(raw_role, RoleScope):
        return raw_role
    text = str(raw_role).strip().lower()
    if not text:
        return None
    try:
        return RoleScope(text)
    except ValueError:
        return None


def evaluate_policy_request(
    registry: RBACTokenRegistry,
    *,
    provided_token: str,
    required_capability: str,
    claimed_role: str | RoleScope | None = None,
    claimed_role_header: str | None = None,
    now: datetime | None = None,
) -> PolicyAttestationReceipt:
    """Evaluate an RBAC request fail-closed and return a SHA-384 receipt."""
    clean_cap = str(required_capability or "").strip()

    if claimed_role is not None:
        resolved_claimed = _resolve_role(claimed_role)
        if resolved_claimed is None:
            return build_attestation_receipt(
                allowed=False,
                status_code=403,
                reason_code="unknown_role",
                role="invalid",
                capability=clean_cap,
                message="Forbidden: unrecognized role",
                now=now,
                sensitive_token=provided_token,
            )

    if not clean_cap or clean_cap not in KNOWN_CAPABILITIES:
        return build_attestation_receipt(
            allowed=False,
            status_code=403,
            reason_code="unknown_capability",
            role="",
            capability=clean_cap,
            message="Forbidden: unrecognized capability",
            now=now,
            sensitive_token=provided_token,
        )

    decision = registry.authorize(
        provided_token,
        clean_cap,
        now=now,
    )
    resolved_role_name = decision.role.value if decision.role is not None else ""

    if not decision.allowed:
        return build_attestation_receipt(
            allowed=False,
            status_code=decision.status_code,
            reason_code=decision.error_code,
            role=resolved_role_name,
            capability=clean_cap,
            message=decision.message,
            now=now,
            sensitive_token=provided_token,
        )

    if claimed_role_header is not None:
        header_role = _resolve_role(claimed_role_header)
        if header_role is None or header_role != decision.role:
            return build_attestation_receipt(
                allowed=False,
                status_code=403,
                reason_code="role_header_spoof_rejected",
                role=resolved_role_name,
                capability=clean_cap,
                message="Forbidden: spoofed role header does not match verified role",
                now=now,
                sensitive_token=provided_token,
            )

    if decision.role is None or not role_has_capability(decision.role, clean_cap):
        return build_attestation_receipt(
            allowed=False,
            status_code=403,
            reason_code="insufficient_scope",
            role=resolved_role_name,
            capability=clean_cap,
            message="Forbidden: role does not grant requested capability",
            now=now,
            sensitive_token=provided_token,
        )

    return build_attestation_receipt(
        allowed=True,
        status_code=200,
        reason_code="ok",
        role=resolved_role_name,
        capability=clean_cap,
        message="ok",
        now=now,
        sensitive_token=provided_token,
    )


def verify_least_privilege_suite(
    registry: RBACTokenRegistry,
    *,
    viewer_token: str,
    operator_token: str,
    admin_token: str,
    expired_token: str = "",
    now: datetime | None = None,
) -> RBACVerificationReport:
    """Run standard least-privilege and privilege-escalation checks."""
    eval_now = now if now is not None else datetime.now(timezone.utc)
    specs: list[tuple[str, str, str, str | None, str | None, bool]] = [
        ("viewer_read", viewer_token, "read", None, None, True),
        ("viewer_sse", viewer_token, "sse", None, None, True),
        ("viewer_escalate_approve", viewer_token, "actions:approve", None, None, False),
        ("viewer_escalate_admin_keys", viewer_token, "admin:keys", None, None, False),
        ("operator_approve", operator_token, "actions:approve", None, None, True),
        ("operator_pause", operator_token, "actions:pause", None, None, True),
        ("operator_rollback", operator_token, "actions:rollback", None, None, True),
        ("operator_escalate_rotate", operator_token, "admin:policy_rotate", None, None, False),
        ("operator_escalate_keys", operator_token, "admin:keys", None, None, False),
        ("admin_policy_rotate", admin_token, "admin:policy_rotate", None, None, True),
        ("admin_keys", admin_token, "admin:keys", None, None, True),
        ("viewer_spoof_admin_header", viewer_token, "read", None, "admin", False),
        ("unknown_role_denied", viewer_token, "read", "superadmin", None, False),
        ("unknown_capability_denied", admin_token, "admin:destroy_all", None, None, False),
        ("missing_token_denied", "", "read", None, None, False),
        ("invalid_token_denied", "bogus-invalid-token", "read", None, None, False),
    ]
    if expired_token:
        specs.append(("expired_token_denied", expired_token, "read", None, None, False))

    cases: list[RBACVerificationCase] = []
    for case_id, token, cap, claimed_role, header_role, expected_allowed in specs:
        receipt = evaluate_policy_request(
            registry,
            provided_token=token,
            required_capability=cap,
            claimed_role=claimed_role,
            claimed_role_header=header_role,
            now=eval_now,
        )
        ok = (receipt.allowed == expected_allowed) and verify_receipt_integrity(receipt)
        cases.append(
            RBACVerificationCase(
                case_id=case_id,
                expected_allowed=expected_allowed,
                passed=ok,
                receipt=receipt,
            )
        )

    passed_count = sum(1 for c in cases if c.passed)
    failed_count = len(cases) - passed_count
    summary_payload = {
        "cases": [
            {
                "case_id": c.case_id,
                "digest_sha384": c.receipt.digest_sha384,
                "passed": c.passed,
            }
            for c in cases
        ],
        "schema_version": _RECEIPT_VERSION,
    }
    return RBACVerificationReport(
        all_passed=(failed_count == 0),
        total_cases=len(cases),
        passed_cases=passed_count,
        failed_cases=failed_count,
        cases=tuple(cases),
        summary_digest_sha384=compute_receipt_digest(summary_payload),
    )
