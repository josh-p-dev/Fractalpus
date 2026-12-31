"""Behavioral tests for Capsule Airlock & GeniusCapsuleV1 integrity hardening (#6205)."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from fractalpus.capsules.airlock import (
    REDACTED_PATH_TOKEN,
    REDACTED_SECRET_TOKEN,
    CapsuleAirlockError,
    audit_capsule_airlock,
    enforce_capsule_airlock,
    redact_capsule_payload,
)
from fractalpus.capsules.genius_capsule_v1 import (
    CapsuleHygieneError,
    GeniusCapsuleV1,
    pack_genius_capsule,
    verify_capsule,
)
from fractalpus.smartscripts.dag import PLAN_SCHEMA_VERSION

_TEST_SIGNING_KEY = "unit-test-capsule-signing-key-6205"


def _make_portal() -> dict[str, Any]:
    return {
        "schema_version": PLAN_SCHEMA_VERSION,
        "plan_id": "plan-pc3-6205",
        "nodes": [
            {
                "id": "step_1",
                "kind": "det",
                "depends_on": [],
                "spec": {"command": ["pytest", "-q"]},
            }
        ],
    }


def _make_tablet(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    tablet: dict[str, Any] = {
        "summary": "Hardened capsule arrival tablet",
        "objective": "Verify airlock digest fail-closed semantics",
    }
    if extra:
        tablet.update(extra)
    return tablet


def _make_squad() -> dict[str, Any]:
    return {
        "squad_id": "airlock-squad",
        "roles": ["builder", "verifier"],
    }


def _make_verifier() -> dict[str, Any]:
    return {
        "verifier_id": "verify-pc3-6205",
        "command": ["pytest", "-q"],
        "expected_exit_code": 0,
    }


def _pack_valid() -> GeniusCapsuleV1:
    return pack_genius_capsule(
        arrival_tablet=_make_tablet(),
        portal=_make_portal(),
        squad_cartridge=_make_squad(),
        verifier_spec=_make_verifier(),
        title="PC-3 Hardened Capsule",
        domain_pack="security",
        publisher_id="fractalpus-test",
        scope="intra_repo",
        created_utc="2026-01-01T00:00:00Z",
        signing_key=_TEST_SIGNING_KEY,
        key_id="k1",
    )


def _synthetic_secret() -> str:
    return "s" + "k-live-" + "a1b2c3d4e5f6g7h8i9j0"


def _synthetic_windows_path() -> str:
    return "C:" + "\\" + "Us" + "ers" + "\\" + "alice_demo" + "\\" + "secrets.env"


def test_valid_genius_capsule_passes_airlock_digest_verification() -> None:
    capsule = _pack_valid()
    result = verify_capsule(capsule, signing_key=_TEST_SIGNING_KEY)
    assert result.valid is True
    assert result.status == "valid"
    assert result.hygiene_clean is True
    assert result.signature_valid is True
    assert result.reasons == ()
    assert len(capsule.hygiene_attestation["airlock_audit_sha256"]) == 64


@pytest.mark.parametrize(
    "mutation",
    ["missing", "none", "malformed", "mismatched"],
)
def test_airlock_audit_digest_fails_closed(mutation: str) -> None:
    data = _pack_valid().to_dict()
    if mutation == "missing":
        data["hygiene_attestation"].pop("airlock_audit_sha256", None)
    elif mutation == "none":
        data["hygiene_attestation"]["airlock_audit_sha256"] = None
    elif mutation == "malformed":
        data["hygiene_attestation"]["airlock_audit_sha256"] = "not-a-sha256"
    elif mutation == "mismatched":
        data["hygiene_attestation"]["airlock_audit_sha256"] = "0" * 64

    result = verify_capsule(data, signing_key=_TEST_SIGNING_KEY)
    assert result.valid is False
    assert any("airlock_audit_sha256" in reason for reason in result.reasons)


def test_tampered_payload_fails_digest_and_merkle_verification() -> None:
    data = copy.deepcopy(_pack_valid().to_dict())
    data["arrival_tablet"]["summary"] = "tampered content"
    result = verify_capsule(data, signing_key=_TEST_SIGNING_KEY)
    assert result.valid is False
    assert any("section_hashes" in reason or "capsule_id" in reason for reason in result.reasons)


def test_bucket_a_secret_and_local_path_rejected_fail_closed() -> None:
    payload = {
        "note": f"key={_synthetic_secret()} path={_synthetic_windows_path()}",
    }
    report = audit_capsule_airlock(payload)
    assert report.clean is False
    assert report.findings_count >= 2

    with pytest.raises(CapsuleAirlockError):
        enforce_capsule_airlock(payload, redact=False)

    with pytest.raises(CapsuleHygieneError):
        pack_genius_capsule(
            arrival_tablet=_make_tablet({"note": payload["note"]}),
            portal=_make_portal(),
            squad_cartridge=_make_squad(),
            verifier_spec=_make_verifier(),
            fail_on_unsanitized=True,
        )


def test_bucket_a_secret_and_local_path_redacted_cleanly() -> None:
    secret = _synthetic_secret()
    local_path = _synthetic_windows_path()
    payload = {"note": f"token={secret} file={local_path}"}

    redacted, initial = redact_capsule_payload(payload)
    assert initial.clean is False
    assert secret not in redacted["note"]
    assert local_path not in redacted["note"]
    assert REDACTED_SECRET_TOKEN in redacted["note"]
    assert REDACTED_PATH_TOKEN in redacted["note"]
    assert audit_capsule_airlock(redacted).clean is True
