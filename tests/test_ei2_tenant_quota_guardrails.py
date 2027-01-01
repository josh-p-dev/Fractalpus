"""Adversarial falsification tests for multi-tenant quota and spend guardrails."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.security.rbac import RBACTokenRegistry, RoleScope
from fractalpus.security.tenant_quota_guardrails import (
    TenantQuotaExceededError,
    TenantQuotaGuardrails,
    TenantQuotaPolicy,
)

FIXED_NOW = datetime(2027, 1, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_within_budget_records_atomically_and_survives_reload(tmp_path: Path) -> None:
    ledger = tmp_path / "quota_ledger.json"
    policy = TenantQuotaPolicy(
        tenant_id="acme-prod",
        daily_usd_limit=25.0,
        monthly_usd_limit=200.0,
    )
    guard = TenantQuotaGuardrails(ledger_path=ledger, policies=[policy])

    first = guard.record_spend("acme-prod", 7.25, now=FIXED_NOW)
    second = guard.record_spend("acme-prod", 2.75, now=FIXED_NOW)

    assert first.allowed is True
    assert second.allowed is True
    assert second.daily_spent_usd == pytest.approx(10.0)
    assert second.monthly_spent_usd == pytest.approx(10.0)
    assert ledger.is_file()

    persisted = json.loads(ledger.read_text(encoding="utf-8"))
    assert persisted["tenants"]["acme-prod"]["daily"]["2027-01-15"] == pytest.approx(10.0)
    assert persisted["tenants"]["acme-prod"]["monthly"]["2027-01"] == pytest.approx(10.0)

    reloaded = TenantQuotaGuardrails(ledger_path=ledger, policies=[policy])
    spend = reloaded.get_spend("acme-prod", now=FIXED_NOW)
    assert spend["daily_usd"] == pytest.approx(10.0)
    assert spend["monthly_usd"] == pytest.approx(10.0)


def test_daily_and_monthly_limit_exceeded_fail_closed_with_zero_spend(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "quota_ledger.json"
    daily_policy = TenantQuotaPolicy(
        tenant_id="daily-cap",
        daily_usd_limit=10.0,
        monthly_usd_limit=100.0,
    )
    monthly_policy = TenantQuotaPolicy(
        tenant_id="monthly-cap",
        daily_usd_limit=50.0,
        monthly_usd_limit=20.0,
    )
    guard = TenantQuotaGuardrails(
        ledger_path=ledger, policies=[daily_policy, monthly_policy]
    )

    guard.record_spend("daily-cap", 8.0, now=FIXED_NOW)
    with pytest.raises(TenantQuotaExceededError) as daily_exc:
        guard.record_spend("daily-cap", 2.5, now=FIXED_NOW)
    assert daily_exc.value.error_code == "daily_quota_exceeded"
    assert guard.get_spend("daily-cap", now=FIXED_NOW)["daily_usd"] == pytest.approx(8.0)

    guard.record_spend("monthly-cap", 15.0, now=FIXED_NOW)
    with pytest.raises(TenantQuotaExceededError) as monthly_exc:
        guard.record_spend("monthly-cap", 6.0, now=FIXED_NOW)
    assert monthly_exc.value.error_code == "monthly_quota_exceeded"
    assert guard.get_spend("monthly-cap", now=FIXED_NOW)["monthly_usd"] == pytest.approx(
        15.0
    )

    persisted = json.loads(ledger.read_text(encoding="utf-8"))
    assert persisted["tenants"]["daily-cap"]["daily"]["2027-01-15"] == pytest.approx(8.0)
    assert persisted["tenants"]["monthly-cap"]["monthly"]["2027-01"] == pytest.approx(
        15.0
    )


def test_explicit_approval_gate_fails_closed_then_allows_when_approved(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "quota_ledger.json"
    policy = TenantQuotaPolicy(
        tenant_id="gated-tenant",
        daily_usd_limit=100.0,
        monthly_usd_limit=500.0,
        approval_threshold_usd=10.0,
    )
    guard = TenantQuotaGuardrails(ledger_path=ledger, policies=[policy])

    # Below threshold passes without explicit approval.
    guard.record_spend("gated-tenant", 5.0, now=FIXED_NOW)

    # Above threshold fails closed with zero additional spend recorded.
    with pytest.raises(TenantQuotaExceededError) as exc_info:
        guard.record_spend("gated-tenant", 15.0, approved=False, now=FIXED_NOW)
    assert exc_info.value.error_code == "approval_required"
    assert guard.get_spend("gated-tenant", now=FIXED_NOW)["daily_usd"] == pytest.approx(
        5.0
    )

    # Same projection succeeds when explicitly approved.
    decision = guard.record_spend("gated-tenant", 15.0, approved=True, now=FIXED_NOW)
    assert decision.allowed is True
    assert guard.get_spend("gated-tenant", now=FIXED_NOW)["daily_usd"] == pytest.approx(
        20.0
    )


def test_sibling_tenants_are_strictly_isolated(tmp_path: Path) -> None:
    ledger = tmp_path / "quota_ledger.json"
    guard = TenantQuotaGuardrails(
        ledger_path=ledger,
        policies=[
            TenantQuotaPolicy("tenant-a", daily_usd_limit=5.0, monthly_usd_limit=50.0),
            TenantQuotaPolicy("tenant-b", daily_usd_limit=50.0, monthly_usd_limit=500.0),
        ],
    )

    guard.record_spend("tenant-a", 5.0, now=FIXED_NOW)
    with pytest.raises(TenantQuotaExceededError):
        guard.record_spend("tenant-a", 0.01, now=FIXED_NOW)

    decision_b = guard.record_spend("tenant-b", 25.0, now=FIXED_NOW)
    assert decision_b.allowed is True
    assert guard.get_spend("tenant-a", now=FIXED_NOW)["daily_usd"] == pytest.approx(5.0)
    assert guard.get_spend("tenant-b", now=FIXED_NOW)["daily_usd"] == pytest.approx(25.0)


@pytest.mark.parametrize(
    "bad_amount",
    [-0.01, -100.0, math.nan, math.inf, -math.inf],
)
def test_negative_and_non_finite_spend_deltas_fail_closed(
    tmp_path: Path, bad_amount: float
) -> None:
    ledger = tmp_path / "quota_ledger.json"
    guard = TenantQuotaGuardrails(
        ledger_path=ledger,
        policies=[
            TenantQuotaPolicy("safe-t", daily_usd_limit=10.0, monthly_usd_limit=100.0)
        ],
    )

    with pytest.raises(TenantQuotaExceededError) as exc_info:
        guard.record_spend("safe-t", bad_amount, now=FIXED_NOW)
    assert exc_info.value.error_code == "invalid_amount"
    assert guard.get_spend("safe-t", now=FIXED_NOW)["daily_usd"] == 0.0


def test_invalid_policy_limits_and_tenant_ids_rejected() -> None:
    with pytest.raises(ValueError):
        TenantQuotaPolicy("bad tenant", daily_usd_limit=10.0, monthly_usd_limit=100.0)
    with pytest.raises(ValueError):
        TenantQuotaPolicy("valid-t", daily_usd_limit=-1.0, monthly_usd_limit=100.0)
    with pytest.raises(ValueError):
        TenantQuotaPolicy("valid-t", daily_usd_limit=math.nan, monthly_usd_limit=100.0)
    with pytest.raises(ValueError):
        TenantQuotaPolicy("valid-t", daily_usd_limit=10.0, monthly_usd_limit=math.inf)


def test_receipts_and_rbac_decisions_leak_no_secrets_or_host_paths(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "quota_ledger.json"
    secret_token = "tok_super_secret_987654321"
    guard = TenantQuotaGuardrails(
        ledger_path=ledger,
        policies=[
            TenantQuotaPolicy("leak-t", daily_usd_limit=5.0, monthly_usd_limit=50.0)
        ],
    )
    registry = RBACTokenRegistry(quota_guard=guard)
    registry.register(
        secret_token,
        role=RoleScope.OPERATOR,
        tenant_id="leak-t",
    )

    denied = registry.authorize(
        secret_token,
        "actions:approve",
        now=FIXED_NOW,
        projected_usd=10.0,
    )
    assert denied.allowed is False
    assert denied.status_code == 429
    assert denied.error_code == "daily_quota_exceeded"
    assert secret_token not in denied.message
    assert "tok_super" not in denied.message
    assert str(tmp_path) not in denied.message
    assert "C:\\" not in denied.message

    with pytest.raises(TenantQuotaExceededError) as exc_info:
        guard.record_spend("leak-t", 10.0, now=FIXED_NOW)
    receipt_text = json.dumps(exc_info.value.to_receipt())
    assert secret_token not in receipt_text
    assert str(tmp_path) not in receipt_text


def test_rbac_backward_compatibility_and_quota_integration(tmp_path: Path) -> None:
    # Existing callers without quota_guard or tenant_id continue to work identically.
    legacy = RBACTokenRegistry.create_default("legacy-admin-token")
    assert legacy.authorize("legacy-admin-token", "read").allowed is True
    assert legacy.authorize("legacy-admin-token", "admin:keys").allowed is True

    # Quota-enabled RBAC registry allows within-budget spend and records it.
    ledger = tmp_path / "rbac_ledger.json"
    guard = TenantQuotaGuardrails(
        ledger_path=ledger,
        policies=[
            TenantQuotaPolicy(
                "org-1",
                daily_usd_limit=10.0,
                monthly_usd_limit=50.0,
                requires_explicit_approval=True,
            )
        ],
    )
    registry = RBACTokenRegistry(quota_guard=guard)
    registry.register("op-tok", role=RoleScope.OPERATOR, tenant_id="org-1")

    unapproved = registry.authorize(
        "op-tok",
        "actions:approve",
        now=FIXED_NOW,
        projected_usd=3.0,
        approved=False,
    )
    assert unapproved.allowed is False
    assert unapproved.status_code == 403
    assert unapproved.error_code == "approval_required"
    assert guard.get_spend("org-1", now=FIXED_NOW)["daily_usd"] == 0.0

    approved = registry.authorize(
        "op-tok",
        "actions:approve",
        now=FIXED_NOW,
        projected_usd=3.0,
        approved=True,
    )
    assert approved.allowed is True
    assert approved.status_code == 200
    assert guard.get_spend("org-1", now=FIXED_NOW)["daily_usd"] == pytest.approx(3.0)
