"""Role-Based Access Control (RBAC) scoped tokens for Mission Control API.

Pure Python 3.11+ standard library only. Constant-time token comparison via
``hmac.compare_digest``, explicit UTC expiry failing closed with
``token_expired`` (HTTP 401), and zero leakage of token prefixes, secrets,
or internal host paths in denied responses.
"""

from __future__ import annotations

import hmac
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from fractalpus.security.tenant_quota_guardrails import (
    TenantQuotaExceededError,
    TenantQuotaGuardrails,
    validate_tenant_id,
)

__all__ = [
    "ROLE_CAPABILITIES",
    "AuthDecision",
    "RBACTokenRegistry",
    "RoleScope",
    "ScopedToken",
    "role_has_capability",
]


class RoleScope(str, Enum):
    """Supported Mission Control RBAC role scopes."""

    VIEWER = "viewer"
    OPERATOR = "operator"
    ADMIN = "admin"


ROLE_CAPABILITIES: dict[RoleScope, frozenset[str]] = {
    RoleScope.VIEWER: frozenset({"read", "sse"}),
    RoleScope.OPERATOR: frozenset(
        {
            "read",
            "sse",
            "actions:approve",
            "actions:pause",
            "actions:rollback",
        }
    ),
    RoleScope.ADMIN: frozenset(
        {
            "read",
            "sse",
            "actions:approve",
            "actions:pause",
            "actions:rollback",
            "admin:policy_rotate",
            "admin:keys",
        }
    ),
}


@dataclass(frozen=True)
class ScopedToken:
    """Single registered bearer token bound to a role scope and capability set."""

    token: str
    role: RoleScope
    capabilities: frozenset[str]
    expires_utc: str | None = None
    label: str = ""
    tenant_id: str = ""


@dataclass(frozen=True)
class AuthDecision:
    """Authorization decision returned by ``RBACTokenRegistry.authorize``.

    Denied messages are guaranteed never to include token prefixes, raw tokens,
    secrets, or internal host paths.
    """

    allowed: bool
    status_code: int
    error_code: str
    role: RoleScope | None = None
    capability: str = ""
    message: str = ""


def _parse_utc_iso(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def role_has_capability(role: RoleScope, capability: str) -> bool:
    """Return True if *role* grants *capability* by default."""
    return capability in ROLE_CAPABILITIES.get(role, frozenset())


class RBACTokenRegistry:
    """In-memory registry enforcing constant-time scoped token verification.

    Role and capability derivation always comes from verified registry entries,
    never from unsigned request headers such as ``X-Role``.
    """

    def __init__(
        self,
        tokens: Iterable[ScopedToken] = (),
        *,
        quota_guard: TenantQuotaGuardrails | None = None,
    ) -> None:
        self._tokens: list[ScopedToken] = list(tokens)
        self._quota_guard: TenantQuotaGuardrails | None = quota_guard

    @classmethod
    def create_default(cls, admin_token: str) -> RBACTokenRegistry:
        """Create a backward-compatible registry with a single ``admin`` session token."""
        registry = cls()
        if admin_token:
            registry.register(admin_token, role=RoleScope.ADMIN, label="default-session")
        return registry

    def register(
        self,
        token: str,
        *,
        role: RoleScope = RoleScope.VIEWER,
        expires_utc: str | None = None,
        ttl_seconds: float | None = None,
        capabilities: Iterable[str] | None = None,
        label: str = "",
        tenant_id: str = "",
    ) -> ScopedToken:
        """Register a scoped token in the registry and return its record."""
        clean_token = str(token or "").strip()
        if not clean_token:
            raise ValueError("Token must be a non-empty string")
        resolved_role = role if isinstance(role, RoleScope) else RoleScope(str(role))
        resolved_caps = (
            frozenset(capabilities)
            if capabilities is not None
            else ROLE_CAPABILITIES[resolved_role]
        )
        resolved_expires = expires_utc
        if resolved_expires is None and ttl_seconds is not None:
            resolved_expires = (
                (datetime.now(timezone.utc) + timedelta(seconds=float(ttl_seconds)))
                .isoformat()
                .replace("+00:00", "Z")
            )
        clean_tenant = str(tenant_id or "").strip()
        if clean_tenant:
            clean_tenant = validate_tenant_id(clean_tenant)
        entry = ScopedToken(
            token=clean_token,
            role=resolved_role,
            capabilities=resolved_caps,
            expires_utc=resolved_expires,
            label=label,
            tenant_id=clean_tenant,
        )
        self._tokens.append(entry)
        return entry

    def authorize(
        self,
        provided_token: str,
        required_capability: str,
        *,
        now: datetime | None = None,
        projected_usd: float | None = None,
        approved: bool = False,
    ) -> AuthDecision:
        """Verify *provided_token* against *required_capability* in constant time."""
        candidate = str(provided_token or "").strip()
        if not candidate:
            return AuthDecision(
                allowed=False,
                status_code=401,
                error_code="missing_token",
                capability=required_capability,
                message="Unauthorized: missing or invalid session token",
            )

        candidate_bytes = candidate.encode("utf-8")
        matched: ScopedToken | None = None
        for entry in self._tokens:
            if hmac.compare_digest(candidate_bytes, entry.token.encode("utf-8")):
                matched = entry

        if matched is None:
            return AuthDecision(
                allowed=False,
                status_code=401,
                error_code="invalid_token",
                capability=required_capability,
                message="Unauthorized: missing or invalid session token",
            )

        if matched.expires_utc is not None:
            expires_dt = _parse_utc_iso(matched.expires_utc)
            now_dt = now if now is not None else datetime.now(timezone.utc)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
            if expires_dt is None or expires_dt <= now_dt:
                return AuthDecision(
                    allowed=False,
                    status_code=401,
                    error_code="token_expired",
                    capability=required_capability,
                    message="Unauthorized: token has expired",
                )

        if required_capability not in matched.capabilities:
            return AuthDecision(
                allowed=False,
                status_code=403,
                error_code="insufficient_scope",
                role=matched.role,
                capability=required_capability,
                message=f"Forbidden: role does not grant capability {required_capability}",
            )

        if projected_usd is not None and self._quota_guard is not None:
            try:
                quota_decision = self._quota_guard.record_spend(
                    matched.tenant_id,
                    projected_usd,
                    approved=approved,
                    now=now,
                )
            except TenantQuotaExceededError as exc:
                status = 403 if exc.error_code == "approval_required" else 429
                return AuthDecision(
                    allowed=False,
                    status_code=status,
                    error_code=exc.error_code,
                    role=matched.role,
                    capability=required_capability,
                    message=str(exc),
                )
            if not quota_decision.allowed:
                status = 403 if quota_decision.error_code == "approval_required" else 429
                return AuthDecision(
                    allowed=False,
                    status_code=status,
                    error_code=quota_decision.error_code,
                    role=matched.role,
                    capability=required_capability,
                    message=quota_decision.reason,
                )

        return AuthDecision(
            allowed=True,
            status_code=200,
            error_code="ok",
            role=matched.role,
            capability=required_capability,
            message="ok",
        )

    def evaluate_policy_request(
        self,
        *,
        provided_token: str,
        required_capability: str,
        claimed_role: str | RoleScope | None = None,
        claimed_role_header: str | None = None,
        now: datetime | None = None,
    ) -> object:
        """Delegate fail-closed PQC attestation evaluation to the HX-1 verifier."""
        from fractalpus.security.rbac_pqc_escalation_verifier import (
            evaluate_policy_request as _evaluate_policy_request,
        )

        return _evaluate_policy_request(
            self,
            provided_token=provided_token,
            required_capability=required_capability,
            claimed_role=claimed_role,
            claimed_role_header=claimed_role_header,
            now=now,
        )
