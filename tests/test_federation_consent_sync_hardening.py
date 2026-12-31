"""Behavioral unit tests for FC-1 (#6262) SmartScript consent lock & federation sync hardening."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from fractalpus.security.smartscript_share_consent import (
    build_required_consent_phrase,
    detect_bucket_a_leaks,
    verify_verbatim_smartscript_share_consent,
)
from fractalpus.smartscripts.cross_project_compounding import (
    SMARTSCRIPT_V2_SCHEMA,
    compute_sha256_digest,
)
from fractalpus.smartscripts.federation_sync import (
    FEDERATION_BUNDLE_SCHEMA,
    FederationConsentError,
    _compute_bundle_payload_sha256,
    _fallback_require_verbatim_smartscript_share_consent,
    verify_federation_bundle,
)

SRC = "source-repo"
DST = "example-org/smartscript-hub"
PACK_SHA = hashlib.sha256(b"fc1-6262-clean-pack").hexdigest()


def _valid_receipt(**overrides: Any) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "typed_phrase": build_required_consent_phrase(SRC, DST),
        "source_repo_name": SRC,
        "target_repo": DST,
        "pack_sha256": PACK_SHA,
        "preview_shown": True,
        "bucket_a_redacted": True,
    }
    receipt.update(overrides)
    return receipt


def _make_clean_bundle(packs: list[dict[str, Any]]) -> dict[str, Any]:
    bundle: dict[str, Any] = {
        "schema_version": FEDERATION_BUNDLE_SCHEMA,
        "source_repo_id": SRC,
        "exported_utc": datetime.now(timezone.utc).isoformat(),
        "pack_count": len(packs),
        "packs": packs,
    }
    bundle["bundle_sha256"] = _compute_bundle_payload_sha256(bundle)
    return bundle


def _make_pack_entry(pack_id: str) -> dict[str, Any]:
    pack_obj = {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "pack_id": pack_id,
        "skill_id": pack_id,
        "version": "1.0.0",
        "command": ["python", "-m", "pytest"],
    }
    return {
        "pack_id": pack_id,
        "skill_id": pack_id,
        "version": "1.0.0",
        "relative_path": f"{pack_id}.json",
        "pack_sha256": compute_sha256_digest(pack_obj),
        "pack": pack_obj,
    }


@pytest.mark.parametrize(
    "bypass_key",
    ["yes", "force", "auto_approve", "bypass", "skip_consent", "no_consent"],
)
def test_receipt_bypass_fields_rejected(bypass_key: str) -> None:
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(**{bypass_key: True}),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=PACK_SHA,
    )
    assert ok is False
    assert reason == f"bypass_field_rejected:{bypass_key}"


def test_receipt_expiry_enforced() -> None:
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(expires_utc=expired),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=PACK_SHA,
    )
    assert ok is False
    assert reason == "consent_receipt_expired"

    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(expires_at="not-a-timestamp"),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=PACK_SHA,
    )
    assert ok is False
    assert reason == "invalid_consent_expiry"

    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(expires_utc=future),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=PACK_SHA,
    )
    assert ok is True
    assert reason == "ok"


def test_fallback_verifier_rejects_expired_and_no_consent() -> None:
    expired = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    with pytest.raises(FederationConsentError, match="expired"):
        _fallback_require_verbatim_smartscript_share_consent(
            consent_receipt=_valid_receipt(expires_utc=expired),
            source_repo_name=SRC,
            target_repo=DST,
            pack_sha256=PACK_SHA,
        )
    with pytest.raises(FederationConsentError, match="no_consent"):
        _fallback_require_verbatim_smartscript_share_consent(
            consent_receipt=_valid_receipt(no_consent=True),
            source_repo_name=SRC,
            target_repo=DST,
            pack_sha256=PACK_SHA,
        )


def test_pack_sha256_case_insensitive_and_strict_hex() -> None:
    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(pack_sha256=PACK_SHA.upper()),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=PACK_SHA.lower(),
    )
    assert ok is True
    assert reason == "ok"

    ok, reason = verify_verbatim_smartscript_share_consent(
        _valid_receipt(pack_sha256="zz" * 32),
        source_repo_name=SRC,
        target_repo=DST,
        pack_sha256=PACK_SHA,
    )
    assert ok is False
    assert reason == "pack_sha256_mismatch"


def test_detect_bucket_a_leaks_handles_cyclic_payload() -> None:
    fake_tok = "ghp_" + ("Z" * 24)
    cyclic: dict[str, Any] = {"token": fake_tok}
    cyclic["self"] = cyclic
    leaks = detect_bucket_a_leaks(cyclic)
    assert "github_token" in leaks


def test_verify_federation_bundle_rejects_corrupt_signature_envelope() -> None:
    bundle = _make_clean_bundle([_make_pack_entry("alpha")])
    bundle["signature"] = "not-a-mapping"
    receipt = verify_federation_bundle(bundle, require_signature=False)
    assert receipt.ok is False
    assert "invalid_signature_envelope" in receipt.errors


def test_verify_federation_bundle_rejects_duplicate_pack_ids() -> None:
    bundle = _make_clean_bundle([_make_pack_entry("dup"), _make_pack_entry("dup")])
    receipt = verify_federation_bundle(bundle, require_signature=False)
    assert receipt.ok is False
    assert any(err.startswith("duplicate_pack_id:dup") for err in receipt.errors)


def test_verify_federation_bundle_rejects_non_string_metadata() -> None:
    bundle = _make_clean_bundle([_make_pack_entry("alpha")])
    bundle["source_repo_id"] = ["not", "a", "string"]
    bundle["exported_utc"] = 12345
    bundle["bundle_sha256"] = _compute_bundle_payload_sha256(bundle)
    receipt = verify_federation_bundle(bundle, require_signature=False)
    assert receipt.ok is False
    assert "missing_source_repo_id" in receipt.errors
    assert "missing_exported_utc" in receipt.errors
