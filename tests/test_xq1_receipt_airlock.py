"""Behavioral tests for fail-closed airlock receipt verification and gate wiring."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.federation_consent.federation_gate import ConsentGatedFederation
from fractalpus.federation_consent.receipt_airlock import (
    AIRLOCK_SCHEMA_VERSION,
    DEFAULT_MAX_AGE_SECONDS,
    DEFAULT_MAX_FUTURE_SKEW_SECONDS,
    build_airlock_receipt,
    is_airlock_receipt,
    verify_airlock_receipt,
)

_BASE_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
_SOURCE_REPO = "org/source-repo"
_TARGET_REPO = "org/target-repo"
_SCOPE = "selected_peer_repos"
_TOKEN = "tok_test_airlock_nonce_001"


def _make_receipt(
    *,
    source_repo: str = _SOURCE_REPO,
    target_repo: str = _TARGET_REPO,
    scope: str = _SCOPE,
    consent_token: str = _TOKEN,
    issued_at: datetime | str | None = None,
    expires_at: datetime | str | None = None,
    ttl_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    payload: dict[str, Any] | None = None,
    declared_peers: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    return build_airlock_receipt(
        source_repo=source_repo,
        target_repo=target_repo,
        scope=scope,
        consent_token=consent_token,
        issued_at=_BASE_NOW if issued_at is None else issued_at,
        expires_at=expires_at,
        ttl_seconds=ttl_seconds,
        payload=payload if payload is not None else {"artifact": "summary"},
        declared_peers=declared_peers,
    )


def _write_global_consent(
    consent_path: Path,
    *,
    consent_state: str = "granted",
    enabled: bool = True,
    scope: str = "selected_peer_repos",
    allowed_peer_repos: list[str] | None = None,
) -> Path:
    consent_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "consent_state": consent_state,
        "enabled": enabled,
        "scope": scope,
        "allowed_peer_repos": (
            [_TARGET_REPO] if allowed_peer_repos is None else allowed_peer_repos
        ),
        "decided_utc": _BASE_NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "actor": "test",
        "source": "global_consent",
    }
    consent_path.write_text(json.dumps(record), encoding="utf-8")
    return consent_path


def test_valid_receipt_passes_verification() -> None:
    receipt = _make_receipt(declared_peers=[_TARGET_REPO, "org/other-peer"])

    assert is_airlock_receipt(receipt) is True

    verdict = verify_airlock_receipt(
        receipt,
        expected_source_repo=_SOURCE_REPO,
        expected_target_repo=_TARGET_REPO,
        expected_scope=_SCOPE,
        now=_BASE_NOW + timedelta(seconds=30),
    )

    assert verdict.allowed is True
    assert verdict.reason == "ok"
    assert verdict.violations == ()
    assert verdict.source_repo == _SOURCE_REPO
    assert verdict.target_repo == _TARGET_REPO
    assert verdict.scope == _SCOPE
    assert verdict.digest_sha256 == receipt["digest_sha256"]
    assert verdict.to_dict()["allowed"] is True


def test_redaction_rejects_secret_token_in_payload() -> None:
    synthetic_secret = "gh" + "p_" + ("A1b2" * 9)
    receipt = _make_receipt(payload={"note": synthetic_secret})

    verdict = verify_airlock_receipt(
        receipt,
        expected_source_repo=_SOURCE_REPO,
        expected_target_repo=_TARGET_REPO,
        expected_scope=_SCOPE,
        now=_BASE_NOW + timedelta(seconds=10),
    )

    assert verdict.allowed is False
    assert verdict.reason == "redaction_violation"
    assert len(verdict.violations) >= 1


def test_redaction_rejects_windows_and_posix_local_paths() -> None:
    win_path = "C" + ":" + "\\" + "Users" + "\\" + "example_user" + "\\" + "repo"
    posix_path = "/" + "home" + "/" + "example_user" + "/" + "repo"

    for bad_path in (win_path, posix_path):
        receipt = _make_receipt(payload={"path": bad_path})
        verdict = verify_airlock_receipt(
            receipt,
            expected_source_repo=_SOURCE_REPO,
            expected_target_repo=_TARGET_REPO,
            expected_scope=_SCOPE,
            now=_BASE_NOW + timedelta(seconds=10),
        )
        assert verdict.allowed is False
        assert verdict.reason == "redaction_violation"
        assert len(verdict.violations) >= 1


def test_scope_isolation_rejects_mismatches_and_undeclared_peers() -> None:
    receipt = _make_receipt(declared_peers=["org/authorized-peer"])

    # undeclared_peer_leakage when declared_peers does not include target_repo
    leak_verdict = verify_airlock_receipt(receipt, now=_BASE_NOW + timedelta(seconds=5))
    assert leak_verdict.allowed is False
    assert leak_verdict.reason == "undeclared_peer_leakage"

    valid = _make_receipt(declared_peers=[_TARGET_REPO])

    src_mismatch = verify_airlock_receipt(
        valid,
        expected_source_repo="org/different-source",
        now=_BASE_NOW + timedelta(seconds=5),
    )
    assert src_mismatch.allowed is False
    assert src_mismatch.reason == "source_repo_mismatch"

    tgt_mismatch = verify_airlock_receipt(
        valid,
        expected_target_repo="org/different-target",
        now=_BASE_NOW + timedelta(seconds=5),
    )
    assert tgt_mismatch.allowed is False
    assert tgt_mismatch.reason == "target_repo_mismatch"

    scope_mismatch = verify_airlock_receipt(
        valid,
        expected_scope="all_local_repos",
        now=_BASE_NOW + timedelta(seconds=5),
    )
    assert scope_mismatch.allowed is False
    assert scope_mismatch.reason == "scope_mismatch"

    empty_scope = dict(valid)
    empty_scope["scope"] = "   "
    empty_scope_verdict = verify_airlock_receipt(
        empty_scope,
        now=_BASE_NOW + timedelta(seconds=5),
    )
    assert empty_scope_verdict.allowed is False
    assert empty_scope_verdict.reason == "invalid_scope"


def test_consent_token_freshness_and_timestamp_validation() -> None:
    base = _make_receipt()

    # Missing / empty consent_token
    empty_tok = dict(base)
    empty_tok["consent_token"] = "   "
    assert verify_airlock_receipt(empty_tok, now=_BASE_NOW).reason == "missing_consent_token"

    # Expired token
    expired_verdict = verify_airlock_receipt(
        base,
        now=_BASE_NOW + timedelta(seconds=DEFAULT_MAX_AGE_SECONDS),
    )
    assert expired_verdict.allowed is False
    assert expired_verdict.reason == "token_expired"

    # Future-dated token beyond skew tolerance
    future_verdict = verify_airlock_receipt(
        base,
        now=_BASE_NOW - timedelta(seconds=DEFAULT_MAX_FUTURE_SKEW_SECONDS + 1),
    )
    assert future_verdict.allowed is False
    assert future_verdict.reason == "token_future_dated"

    # Older than max_age_seconds even if not yet expired
    old_verdict = verify_airlock_receipt(
        base,
        now=_BASE_NOW + timedelta(seconds=120),
        max_age_seconds=60.0,
    )
    assert old_verdict.allowed is False
    assert old_verdict.reason == "token_too_old"

    # Malformed issued_at / expires_at
    bad_issued = dict(base)
    bad_issued["issued_at"] = "not-a-timestamp"
    assert verify_airlock_receipt(bad_issued, now=_BASE_NOW).reason == "malformed_issued_at"

    bad_expires = dict(base)
    bad_expires["expires_at"] = "not-a-timestamp"
    assert verify_airlock_receipt(bad_expires, now=_BASE_NOW).reason == "malformed_expires_at"

    # Naive (non-UTC) timestamps
    naive_issued = dict(base)
    naive_issued["issued_at"] = "2027-01-01T12:00:00"
    assert verify_airlock_receipt(naive_issued, now=_BASE_NOW).reason == "malformed_issued_at"

    naive_expires = dict(base)
    naive_expires["expires_at"] = "2027-01-01T13:00:00"
    assert verify_airlock_receipt(naive_expires, now=_BASE_NOW).reason == "malformed_expires_at"

    # expires_at <= issued_at
    inverted = dict(base)
    inverted["expires_at"] = base["issued_at"]
    assert verify_airlock_receipt(inverted, now=_BASE_NOW).reason == "invalid_token_window"


def test_tampered_digest_and_payload_fail_closed() -> None:
    receipt = _make_receipt(payload={"artifact": "clean"})

    tampered_payload = dict(receipt)
    tampered_payload["payload"] = {"artifact": "modified"}
    v_payload = verify_airlock_receipt(
        tampered_payload,
        now=_BASE_NOW + timedelta(seconds=10),
    )
    assert v_payload.allowed is False
    assert v_payload.reason == "digest_mismatch"

    tampered_digest = dict(receipt)
    tampered_digest["digest_sha256"] = "0" * 64
    v_digest = verify_airlock_receipt(
        tampered_digest,
        now=_BASE_NOW + timedelta(seconds=10),
    )
    assert v_digest.allowed is False
    assert v_digest.reason == "digest_mismatch"


@pytest.mark.parametrize(
    "bad_input",
    [None, "string", 123, ["list"]],
)
def test_non_mapping_input_fails_closed(bad_input: Any) -> None:
    verdict = verify_airlock_receipt(bad_input)
    assert verdict.allowed is False
    assert verdict.reason == "invalid_receipt_type"


def test_missing_required_fields_and_invalid_schema_version() -> None:
    receipt = _make_receipt()

    missing = dict(receipt)
    del missing["digest_sha256"]
    del missing["scope"]
    v_missing = verify_airlock_receipt(missing, now=_BASE_NOW)
    assert v_missing.allowed is False
    assert v_missing.reason == "missing_fields:scope,digest_sha256"

    wrong_schema = dict(receipt)
    wrong_schema["schema_version"] = "airlock_receipt.v999"
    assert is_airlock_receipt(wrong_schema) is False
    v_schema = verify_airlock_receipt(wrong_schema, now=_BASE_NOW)
    assert v_schema.allowed is False
    assert v_schema.reason == "invalid_schema_version"
    assert receipt["schema_version"] == AIRLOCK_SCHEMA_VERSION


def test_federation_gate_integration_check_consent_boundary(tmp_path: Path) -> None:
    repo_root = tmp_path / "source-repo"
    repo_root.mkdir()
    global_consent_path = _write_global_consent(
        tmp_path / "consent.json",
        scope="selected_peer_repos",
        allowed_peer_repos=["source-repo", _TARGET_REPO],
    )
    gate = ConsentGatedFederation()
    now_utc = datetime.now(timezone.utc)

    valid_receipt = build_airlock_receipt(
        source_repo="source-repo",
        target_repo=_TARGET_REPO,
        scope="selected_peer_repos",
        consent_token=_TOKEN,
        issued_at=now_utc - timedelta(seconds=5),
        ttl_seconds=300.0,
        declared_peers=[_TARGET_REPO],
    )
    allowed_status = gate.check_consent_boundary(
        repo_root,
        global_consent_path=global_consent_path,
        peer_repo=_TARGET_REPO,
        consent_receipt=valid_receipt,
        source_repo_name="source-repo",
    )
    assert allowed_status.allowed is True
    assert allowed_status.reason == "ok"

    expired_receipt = build_airlock_receipt(
        source_repo="source-repo",
        target_repo=_TARGET_REPO,
        scope="selected_peer_repos",
        consent_token=_TOKEN,
        issued_at=now_utc - timedelta(seconds=600),
        expires_at=now_utc - timedelta(seconds=60),
        declared_peers=[_TARGET_REPO],
    )
    expired_status = gate.check_consent_boundary(
        repo_root,
        global_consent_path=global_consent_path,
        peer_repo=_TARGET_REPO,
        consent_receipt=expired_receipt,
        source_repo_name="source-repo",
    )
    assert expired_status.allowed is False
    assert expired_status.reason == "token_expired"

    tampered_receipt = dict(valid_receipt)
    tampered_receipt["payload"] = {"artifact": "tampered"}
    tampered_status = gate.check_consent_boundary(
        repo_root,
        global_consent_path=global_consent_path,
        peer_repo=_TARGET_REPO,
        consent_receipt=tampered_receipt,
        source_repo_name="source-repo",
    )
    assert tampered_status.allowed is False
    assert tampered_status.reason == "digest_mismatch"

    cross_scope_receipt = build_airlock_receipt(
        source_repo="other-source-repo",
        target_repo=_TARGET_REPO,
        scope="selected_peer_repos",
        consent_token=_TOKEN,
        issued_at=now_utc - timedelta(seconds=5),
        ttl_seconds=300.0,
        declared_peers=[_TARGET_REPO],
    )
    cross_scope_status = gate.check_consent_boundary(
        repo_root,
        global_consent_path=global_consent_path,
        peer_repo=_TARGET_REPO,
        consent_receipt=cross_scope_receipt,
        source_repo_name="source-repo",
    )
    assert cross_scope_status.allowed is False
    assert cross_scope_status.reason == "source_repo_mismatch"
