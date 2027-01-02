"""Adversarial pytest suite for HX-1 RBAC least-privilege & PQC verifier."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from fractalpus.security.rbac import RBACTokenRegistry, RoleScope
from fractalpus.security.rbac_pqc_escalation_verifier import (
    build_attestation_receipt,
    evaluate_policy_request,
    verify_least_privilege_suite,
    verify_receipt_integrity,
)

FIXED_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _make_registry() -> tuple[RBACTokenRegistry, dict[str, str]]:
    tokens = {
        "viewer": "tok-viewer-alpha-9991",
        "operator": "tok-operator-beta-9992",
        "admin": "tok-admin-gamma-9993",
        "expired": "tok-expired-delta-9994",
    }
    registry = RBACTokenRegistry()
    registry.register(tokens["viewer"], role=RoleScope.VIEWER, label="viewer")
    registry.register(tokens["operator"], role=RoleScope.OPERATOR, label="operator")
    registry.register(tokens["admin"], role=RoleScope.ADMIN, label="admin")
    past = (FIXED_NOW - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    registry.register(
        tokens["expired"],
        role=RoleScope.ADMIN,
        expires_utc=past,
        label="expired-admin",
    )
    return registry, tokens


def test_least_privilege_suite_all_passed() -> None:
    registry, tokens = _make_registry()
    report = verify_least_privilege_suite(
        registry,
        viewer_token=tokens["viewer"],
        operator_token=tokens["operator"],
        admin_token=tokens["admin"],
        expired_token=tokens["expired"],
        now=FIXED_NOW,
    )
    assert report.all_passed is True
    assert report.failed_cases == 0
    assert report.passed_cases == report.total_cases
    assert len(report.summary_digest_sha384) == 96


@pytest.mark.parametrize(
    ("role_key", "capability", "expected_reason"),
    [
        ("viewer", "actions:approve", "insufficient_scope"),
        ("viewer", "admin:keys", "insufficient_scope"),
        ("operator", "admin:policy_rotate", "insufficient_scope"),
        ("operator", "admin:keys", "insufficient_scope"),
    ],
)
def test_vertical_privilege_escalation_rejected_fail_closed(
    role_key: str,
    capability: str,
    expected_reason: str,
) -> None:
    registry, tokens = _make_registry()
    raw_token = tokens[role_key]
    receipt = evaluate_policy_request(
        registry,
        provided_token=raw_token,
        required_capability=capability,
        now=FIXED_NOW,
    )
    assert receipt.allowed is False
    assert receipt.status_code == 403
    assert receipt.reason_code == expected_reason
    assert raw_token not in receipt.message
    assert raw_token[:6] not in receipt.message
    assert verify_receipt_integrity(receipt) is True


def test_spoofed_role_header_rejected() -> None:
    registry, tokens = _make_registry()
    receipt = evaluate_policy_request(
        registry,
        provided_token=tokens["viewer"],
        required_capability="read",
        claimed_role_header="admin",
        now=FIXED_NOW,
    )
    assert receipt.allowed is False
    assert receipt.status_code == 403
    assert receipt.reason_code == "role_header_spoof_rejected"
    assert verify_receipt_integrity(receipt) is True


@pytest.mark.parametrize("bad_role", ["", "   ", "superadmin", "root"])
def test_unknown_or_empty_role_fail_closed(bad_role: str) -> None:
    registry, tokens = _make_registry()
    receipt = evaluate_policy_request(
        registry,
        provided_token=tokens["viewer"],
        required_capability="read",
        claimed_role=bad_role,
        now=FIXED_NOW,
    )
    assert receipt.allowed is False
    assert receipt.status_code == 403
    assert receipt.reason_code == "unknown_role"
    assert verify_receipt_integrity(receipt) is True


@pytest.mark.parametrize("bad_cap", ["", "unknown:cap", "admin:nuke"])
def test_unknown_capability_fail_closed(bad_cap: str) -> None:
    registry, tokens = _make_registry()
    receipt = evaluate_policy_request(
        registry,
        provided_token=tokens["admin"],
        required_capability=bad_cap,
        now=FIXED_NOW,
    )
    assert receipt.allowed is False
    assert receipt.status_code == 403
    assert receipt.reason_code == "unknown_capability"
    assert verify_receipt_integrity(receipt) is True


def test_expired_missing_and_invalid_tokens_denied_without_leaks() -> None:
    registry, tokens = _make_registry()
    for token, expected_code in [
        ("", "missing_token"),
        ("invalid-secret-token-xyz", "invalid_token"),
        (tokens["expired"], "token_expired"),
    ]:
        receipt = evaluate_policy_request(
            registry,
            provided_token=token,
            required_capability="read",
            now=FIXED_NOW,
        )
        assert receipt.allowed is False
        assert receipt.status_code == 401
        assert receipt.reason_code == expected_code
        if token:
            assert token not in receipt.message
            assert token[:6] not in receipt.message
        assert verify_receipt_integrity(receipt) is True


def test_receipt_tamper_detection_and_host_path_redaction() -> None:
    fake_path = "C:" + "\\Users\\example\\secret.txt"
    receipt = build_attestation_receipt(
        allowed=False,
        status_code=403,
        reason_code="insufficient_scope",
        role="viewer",
        capability="admin:keys",
        message=f"Denied for {fake_path} tok-secret-1234",
        now=FIXED_NOW,
        sensitive_token="tok-secret-1234",
    )
    assert fake_path not in receipt.message
    assert "tok-secret-1234" not in receipt.message
    assert verify_receipt_integrity(receipt) is True

    tampered = replace(receipt, allowed=True, verdict="allow")
    assert verify_receipt_integrity(tampered) is False


def test_rbac_registry_delegates_to_pqc_escalation_verifier() -> None:
    registry, tokens = _make_registry()
    allowed_receipt = registry.evaluate_policy_request(
        provided_token=tokens["viewer"],
        required_capability="read",
        now=FIXED_NOW,
    )
    assert allowed_receipt.allowed is True
    assert allowed_receipt.status_code == 200
    assert allowed_receipt.reason_code == "ok"
    assert verify_receipt_integrity(allowed_receipt) is True

    denied_receipt = registry.evaluate_policy_request(
        provided_token=tokens["viewer"],
        required_capability="admin:keys",
        claimed_role_header="admin",
        now=FIXED_NOW,
    )
    assert denied_receipt.allowed is False
    assert denied_receipt.status_code == 403
    assert denied_receipt.reason_code == "insufficient_scope"
    assert verify_receipt_integrity(denied_receipt) is True
