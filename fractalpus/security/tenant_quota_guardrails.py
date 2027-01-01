"""Enterprise multi-tenant billable USD quota and external-spend guardrails.

Pure Python 3.11+ standard library plus :mod:`fractalpus.fs_atomic` for
Windows-safe atomic ledger persistence. Enforces tenant-configured daily and
monthly billable USD spend ceilings and explicit approval gates fail-closed.

All denied/exceeded receipts are sanitized and never leak secrets, raw tokens,
or machine-local host paths.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_file_lock, atomic_write_json

__all__ = [
    "LEDGER_SCHEMA_VERSION",
    "TenantQuotaDecision",
    "TenantQuotaExceededError",
    "TenantQuotaGuardrails",
    "TenantQuotaPolicy",
    "validate_tenant_id",
    "validate_usd_amount",
]

LEDGER_SCHEMA_VERSION = "1.0"

_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\|/" + r"Users/|/" + r"home/)[^\s'\",;)]+"
)


def _sanitize_text(text: str) -> str:
    """Strip any accidental machine-local host path fragments from messages."""
    return _HOST_PATH_RE.sub("<redacted-path>", str(text or ""))


def _utc_now(now: datetime | None = None) -> datetime:
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _day_bucket(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d")


def _month_bucket(dt: datetime) -> str:
    return dt.strftime("%Y-%m")


def validate_tenant_id(tenant_id: str) -> str:
    """Validate and normalize a tenant identifier."""
    clean = str(tenant_id or "").strip()
    if not clean or not _TENANT_ID_RE.match(clean):
        raise ValueError("tenant_id must be a non-empty alphanumeric identifier")
    return clean


def validate_usd_amount(value: float, label: str = "usd_amount") -> float:
    """Validate that a USD amount or limit is a non-negative finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a finite non-negative number")
    amount = float(value)
    if not math.isfinite(amount) or amount < 0.0:
        raise ValueError(f"{label} must be a finite non-negative number")
    return amount


@dataclass(frozen=True)
class TenantQuotaPolicy:
    """Billable USD spend ceiling and approval gate policy for a single tenant."""

    tenant_id: str
    daily_usd_limit: float
    monthly_usd_limit: float
    approval_threshold_usd: float | None = None
    requires_explicit_approval: bool = False

    def __post_init__(self) -> None:
        clean_id = validate_tenant_id(self.tenant_id)
        daily = validate_usd_amount(self.daily_usd_limit, "daily_usd_limit")
        monthly = validate_usd_amount(self.monthly_usd_limit, "monthly_usd_limit")
        threshold: float | None = None
        if self.approval_threshold_usd is not None:
            threshold = validate_usd_amount(
                self.approval_threshold_usd, "approval_threshold_usd"
            )
        object.__setattr__(self, "tenant_id", clean_id)
        object.__setattr__(self, "daily_usd_limit", daily)
        object.__setattr__(self, "monthly_usd_limit", monthly)
        object.__setattr__(self, "approval_threshold_usd", threshold)


@dataclass(frozen=True)
class TenantQuotaDecision:
    """Structured authorization decision for a tenant billable USD projection."""

    allowed: bool
    error_code: str
    tenant_id: str
    projected_usd: float
    daily_spent_usd: float
    monthly_spent_usd: float
    daily_limit_usd: float
    monthly_limit_usd: float
    reason: str = ""
    remediation: str = ""

    def to_receipt(self) -> dict[str, Any]:
        """Return a sanitized receipt dict safe for logs and API responses."""
        return {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "allowed": bool(self.allowed),
            "error_code": str(self.error_code),
            "tenant_id": str(self.tenant_id),
            "projected_usd": round(self.projected_usd, 6),
            "daily_spent_usd": round(self.daily_spent_usd, 6),
            "monthly_spent_usd": round(self.monthly_spent_usd, 6),
            "daily_limit_usd": round(self.daily_limit_usd, 6),
            "monthly_limit_usd": round(self.monthly_limit_usd, 6),
            "reason": _sanitize_text(self.reason),
            "remediation": _sanitize_text(self.remediation),
        }


class TenantQuotaExceededError(Exception):
    """Raised fail-closed when a tenant spend projection violates policy."""

    def __init__(self, decision: TenantQuotaDecision) -> None:
        self.decision = decision
        self.error_code = decision.error_code
        self.tenant_id = decision.tenant_id
        self.receipt: dict[str, Any] = decision.to_receipt()
        super().__init__(self.receipt["reason"] or f"Quota denied: {self.error_code}")

    def to_receipt(self) -> dict[str, Any]:
        """Return a copy of the sanitized remediation receipt payload."""
        return dict(self.receipt)


class TenantQuotaGuardrails:
    """Atomic per-tenant billable USD spend ledger and fail-closed enforcer."""

    def __init__(
        self,
        ledger_path: Path | str | None = None,
        policies: Iterable[TenantQuotaPolicy] = (),
    ) -> None:
        self._ledger_path: Path | None = (
            Path(ledger_path) if ledger_path is not None else None
        )
        self._policies: dict[str, TenantQuotaPolicy] = {}
        for policy in policies:
            self._policies[policy.tenant_id] = policy
        self._ledger: dict[str, Any] = {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "tenants": {},
        }
        if self._ledger_path is not None and self._ledger_path.is_file():
            self._load_ledger_unlocked()

    def _load_ledger_unlocked(self) -> None:
        if self._ledger_path is None or not self._ledger_path.is_file():
            return
        raw = self._ledger_path.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("tenants"), dict):
            raise TypeError("Tenant quota ledger has invalid schema")
        self._ledger = {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "tenants": dict(data["tenants"]),
        }

    def _persist_ledger_unlocked(self) -> None:
        if self._ledger_path is None:
            return
        atomic_write_json(self._ledger_path, self._ledger)

    def _tenant_totals(self, tenant_id: str, dt: datetime) -> tuple[float, float]:
        tenants = self._ledger.get("tenants", {})
        entry = tenants.get(tenant_id, {})
        daily_map = entry.get("daily", {}) if isinstance(entry, dict) else {}
        monthly_map = entry.get("monthly", {}) if isinstance(entry, dict) else {}
        daily_spent = float(daily_map.get(_day_bucket(dt), 0.0))
        monthly_spent = float(monthly_map.get(_month_bucket(dt), 0.0))
        return daily_spent, monthly_spent

    def set_policy(self, policy: TenantQuotaPolicy) -> None:
        """Register or update a tenant quota policy."""
        self._policies[policy.tenant_id] = policy

    def get_policy(self, tenant_id: str) -> TenantQuotaPolicy | None:
        """Return the configured policy for *tenant_id*, or None if missing."""
        clean = str(tenant_id or "").strip()
        return self._policies.get(clean)

    def get_spend(
        self,
        tenant_id: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, float]:
        """Return current daily and monthly recorded billable USD for *tenant_id*."""
        clean_id = validate_tenant_id(tenant_id)
        dt = _utc_now(now)
        if self._ledger_path is not None and self._ledger_path.is_file():
            with atomic_file_lock(self._ledger_path):
                self._load_ledger_unlocked()
        daily_spent, monthly_spent = self._tenant_totals(clean_id, dt)
        return {"daily_usd": daily_spent, "monthly_usd": monthly_spent}

    def _evaluate(
        self,
        tenant_id: str,
        projected_usd: float,
        *,
        approved: bool = False,
        now: datetime | None = None,
    ) -> TenantQuotaDecision:
        try:
            clean_id = validate_tenant_id(tenant_id)
        except ValueError:
            return TenantQuotaDecision(
                allowed=False,
                error_code="invalid_tenant",
                tenant_id="",
                projected_usd=0.0,
                daily_spent_usd=0.0,
                monthly_spent_usd=0.0,
                daily_limit_usd=0.0,
                monthly_limit_usd=0.0,
                reason="Invalid or empty tenant identifier",
                remediation="Provide a valid tenant_id matching an active quota policy.",
            )

        try:
            amount = validate_usd_amount(projected_usd, "projected_usd")
        except (ValueError, TypeError):
            policy = self._policies.get(clean_id)
            daily_limit = policy.daily_usd_limit if policy else 0.0
            monthly_limit = policy.monthly_usd_limit if policy else 0.0
            return TenantQuotaDecision(
                allowed=False,
                error_code="invalid_amount",
                tenant_id=clean_id,
                projected_usd=0.0,
                daily_spent_usd=0.0,
                monthly_spent_usd=0.0,
                daily_limit_usd=daily_limit,
                monthly_limit_usd=monthly_limit,
                reason="Spend delta must be a finite non-negative USD amount",
                remediation="Submit a finite non-negative projected_usd value.",
            )

        policy = self._policies.get(clean_id)
        if policy is None:
            return TenantQuotaDecision(
                allowed=False,
                error_code="unknown_tenant",
                tenant_id=clean_id,
                projected_usd=amount,
                daily_spent_usd=0.0,
                monthly_spent_usd=0.0,
                daily_limit_usd=0.0,
                monthly_limit_usd=0.0,
                reason="No quota policy configured for tenant",
                remediation="Register a TenantQuotaPolicy before authorizing billable spend.",
            )

        dt = _utc_now(now)
        daily_spent, monthly_spent = self._tenant_totals(clean_id, dt)

        needs_approval = policy.requires_explicit_approval or (
            policy.approval_threshold_usd is not None
            and amount > policy.approval_threshold_usd
        )
        if needs_approval and not approved:
            return TenantQuotaDecision(
                allowed=False,
                error_code="approval_required",
                tenant_id=clean_id,
                projected_usd=amount,
                daily_spent_usd=daily_spent,
                monthly_spent_usd=monthly_spent,
                daily_limit_usd=policy.daily_usd_limit,
                monthly_limit_usd=policy.monthly_usd_limit,
                reason="Explicit approval is required for this billable spend projection",
                remediation="Obtain explicit operator approval and retry with approved=True.",
            )

        if daily_spent + amount > policy.daily_usd_limit:
            return TenantQuotaDecision(
                allowed=False,
                error_code="daily_quota_exceeded",
                tenant_id=clean_id,
                projected_usd=amount,
                daily_spent_usd=daily_spent,
                monthly_spent_usd=monthly_spent,
                daily_limit_usd=policy.daily_usd_limit,
                monthly_limit_usd=policy.monthly_usd_limit,
                reason="Projected spend exceeds tenant daily USD ceiling",
                remediation="Wait for the daily UTC window reset or raise daily_usd_limit.",
            )

        if monthly_spent + amount > policy.monthly_usd_limit:
            return TenantQuotaDecision(
                allowed=False,
                error_code="monthly_quota_exceeded",
                tenant_id=clean_id,
                projected_usd=amount,
                daily_spent_usd=daily_spent,
                monthly_spent_usd=monthly_spent,
                daily_limit_usd=policy.daily_usd_limit,
                monthly_limit_usd=policy.monthly_usd_limit,
                reason="Projected spend exceeds tenant monthly USD ceiling",
                remediation="Wait for the monthly UTC window reset or raise monthly_usd_limit.",
            )

        return TenantQuotaDecision(
            allowed=True,
            error_code="ok",
            tenant_id=clean_id,
            projected_usd=amount,
            daily_spent_usd=daily_spent + amount,
            monthly_spent_usd=monthly_spent + amount,
            daily_limit_usd=policy.daily_usd_limit,
            monthly_limit_usd=policy.monthly_usd_limit,
            reason="ok",
            remediation="",
        )

    def check_spend(
        self,
        tenant_id: str,
        projected_usd: float,
        *,
        approved: bool = False,
        now: datetime | None = None,
    ) -> TenantQuotaDecision:
        """Evaluate a spend projection without recording any spend."""
        if self._ledger_path is not None and self._ledger_path.is_file():
            with atomic_file_lock(self._ledger_path):
                self._load_ledger_unlocked()
                return self._evaluate(
                    tenant_id, projected_usd, approved=approved, now=now
                )
        return self._evaluate(tenant_id, projected_usd, approved=approved, now=now)

    def _record_unlocked(
        self,
        tenant_id: str,
        usd_delta: float,
        *,
        approved: bool = False,
        now: datetime | None = None,
    ) -> TenantQuotaDecision:
        decision = self._evaluate(
            tenant_id, usd_delta, approved=approved, now=now
        )
        if not decision.allowed:
            raise TenantQuotaExceededError(decision)

        dt = _utc_now(now)
        day_key = _day_bucket(dt)
        month_key = _month_bucket(dt)
        tenants = self._ledger.setdefault("tenants", {})
        entry = tenants.setdefault(decision.tenant_id, {"daily": {}, "monthly": {}})
        daily_map = entry.setdefault("daily", {})
        monthly_map = entry.setdefault("monthly", {})
        daily_map[day_key] = round(
            float(daily_map.get(day_key, 0.0)) + decision.projected_usd, 6
        )
        monthly_map[month_key] = round(
            float(monthly_map.get(month_key, 0.0)) + decision.projected_usd, 6
        )
        self._persist_ledger_unlocked()
        return decision

    def record_spend(
        self,
        tenant_id: str,
        usd_delta: float,
        *,
        approved: bool = False,
        now: datetime | None = None,
    ) -> TenantQuotaDecision:
        """Atomically enforce quota policy and record *usd_delta* if allowed.

        Raises :class:`TenantQuotaExceededError` fail-closed with zero spend
        recorded on any policy violation or invalid input.
        """
        if self._ledger_path is not None:
            with atomic_file_lock(self._ledger_path):
                if self._ledger_path.is_file():
                    self._load_ledger_unlocked()
                return self._record_unlocked(
                    tenant_id, usd_delta, approved=approved, now=now
                )
        return self._record_unlocked(
            tenant_id, usd_delta, approved=approved, now=now
        )

    def verify_pqc_isolation(
        self,
        *,
        noisy_tenant_id: str,
        sibling_tenant_ids: Iterable[str],
        probe_noisy_usd: float,
        probe_sibling_usd: float,
        approved: bool = False,
        now: datetime | None = None,
    ) -> Any:
        """Delegate cross-tenant isolation verification to the CNSA 2.0 SHA-384 verifier."""
        from fractalpus.security.tenant_quota_pqc_verifier import (
            verify_tenant_isolation,
        )

        return verify_tenant_isolation(
            self,
            noisy_tenant_id=noisy_tenant_id,
            sibling_tenant_ids=sibling_tenant_ids,
            probe_noisy_usd=probe_noisy_usd,
            probe_sibling_usd=probe_sibling_usd,
            approved=approved,
            now=now,
        )
