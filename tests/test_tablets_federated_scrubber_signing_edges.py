"""Edge-case behavioral tests for federated tablet scrubber and signing fail-closed hardening."""

from __future__ import annotations

from dataclasses import replace

import pytest

from fractalpus.tablets_federated.schema import (
    DOMAIN_PACK_KINDS,
    DomainPackTablet,
    compute_capsule_id,
)
from fractalpus.tablets_federated.scrubber import (
    TabletHygieneError,
    assert_tablet_clean,
    scan_tablet_hygiene,
    scrub_tablet_payload,
)
from fractalpus.tablets_federated.signing import (
    TabletKeyring,
    TabletTrustPolicy,
    sign_tablet_capsule,
    verify_tablet_capsule,
)


def _make_sample_tablet() -> DomainPackTablet:
    return DomainPackTablet.create(
        domain_pack=DOMAIN_PACK_KINDS[0],
        title="Clean behavioral test tablet",
        publisher_id="publisher-alpha",
        invariants=("Prefer fail-closed validation on untrusted inputs.",),
        created_utc="2026-01-01T00:00:00Z",
        expiry_utc="2027-01-01T00:00:00Z",
    )


def _make_keyring_and_policy() -> tuple[TabletKeyring, TabletTrustPolicy]:
    keyring = TabletKeyring(hmac_keys={"k1": b"super-secret-test-key-bytes"})
    policy = TabletTrustPolicy(trusted_key_ids=("k1",))
    return keyring, policy


def _synthetic_win_path() -> str:
    return "C:" + "\\" + "Us" + "ers" + "\\" + "example_person" + "\\" + "notes.txt"


def _synthetic_github_token() -> str:
    return "gh" + "p_" + ("A" * 24)


def test_valid_sign_and_verify_round_trip() -> None:
    tablet = _make_sample_tablet()
    keyring, policy = _make_keyring_and_policy()
    capsule = sign_tablet_capsule(tablet, keyring, "k1")
    result = verify_tablet_capsule(
        capsule,
        policy,
        keyring=keyring,
        now_utc="2026-06-01T00:00:00Z",
    )
    assert result.valid is True
    assert result.status == "ACCEPTED"
    assert result.reason == "ok"
    assert result.signature_valid is True
    assert result.hygiene_clean is True


def test_keyring_verify_fails_closed_on_bad_types_and_hex() -> None:
    keyring, _ = _make_keyring_and_policy()
    payload = b"hello"
    valid_sig = keyring.sign("hmac-sha256", "k1", payload)
    assert keyring.verify("hmac-sha256", "k1", payload, valid_sig) is True

    assert keyring.verify("", "k1", payload, valid_sig) is False
    assert keyring.verify(None, "k1", payload, valid_sig) is False  # type: ignore[arg-type]
    assert keyring.verify("hmac-sha256", "", payload, valid_sig) is False
    assert keyring.verify("hmac-sha256", 123, payload, valid_sig) is False  # type: ignore[arg-type]
    assert keyring.verify("hmac-sha256", "k1", "not-bytes", valid_sig) is False  # type: ignore[arg-type]
    assert keyring.verify("hmac-sha256", "k1", payload, "") is False
    assert keyring.verify("hmac-sha256", "k1", payload, "abc") is False
    assert keyring.verify("hmac-sha256", "k1", payload, "zz" * 32) is False
    assert keyring.verify("hmac-sha256", "k1", payload, "0x" + valid_sig) is False


@pytest.mark.parametrize(
    "bad_envelope",
    [
        None,
        "not-a-dict",
        123,
        [],
        {},
        {"schema_version": 999},
    ],
)
def test_verify_rejects_corrupt_capsule_envelopes(bad_envelope: object) -> None:
    keyring, policy = _make_keyring_and_policy()
    result = verify_tablet_capsule(bad_envelope, policy, keyring=keyring)  # type: ignore[arg-type]
    assert result.valid is False
    assert result.status == "REJECTED"
    assert result.reason.startswith("malformed_capsule:")


@pytest.mark.parametrize(
    "bad_sig",
    [
        "not-a-mapping",
        [],
        42,
        {"algorithm": 123, "key_id": "k1", "sig_hex": "aa" * 32},
        {"algorithm": "hmac-sha256", "key_id": 123, "sig_hex": "aa" * 32},
        {"algorithm": "hmac-sha256", "key_id": "   ", "sig_hex": "aa" * 32},
        {"algorithm": "hmac-sha256", "key_id": "k1", "sig_hex": "abc"},
        {"algorithm": "hmac-sha256", "key_id": "k1", "sig_hex": "zz" * 32},
        {"algorithm": "hmac-sha256", "key_id": "k1", "sig_hex": "0x" + ("aa" * 32)},
        {"algorithm": "hmac-sha256", "key_id": "k1", "sig_hex": 12345},
    ],
)
def test_verify_rejects_malformed_signature_envelopes(bad_sig: object) -> None:
    tablet = _make_sample_tablet()
    keyring, policy = _make_keyring_and_policy()
    capsule = sign_tablet_capsule(tablet, keyring, "k1")
    tampered = replace(capsule, signature=bad_sig)  # type: ignore[arg-type]
    result = verify_tablet_capsule(
        tampered,
        policy,
        keyring=keyring,
        now_utc="2026-06-01T00:00:00Z",
    )
    assert result.valid is False
    assert result.status == "REJECTED"


def test_verify_rejects_keyring_exception_as_invalid_signature() -> None:
    tablet = _make_sample_tablet()
    keyring, policy = _make_keyring_and_policy()
    capsule = sign_tablet_capsule(tablet, keyring, "k1")

    class _ExplodingKeyring(TabletKeyring):
        def verify(self, scheme: str, key_id: str, payload: bytes, sig_hex: str) -> bool:
            raise RuntimeError("boom")

    result = verify_tablet_capsule(
        capsule,
        policy,
        keyring=_ExplodingKeyring(),
        now_utc="2026-06-01T00:00:00Z",
    )
    assert result.valid is False
    assert result.reason == "invalid_signature"


@pytest.mark.parametrize(
    "bad_digest",
    [
        "",
        "abcd",
        "z" * 64,
        "0x" + ("a" * 64),
        "sha256:" + ("a" * 64),
        12345,
        None,
    ],
)
def test_verify_rejects_malformed_leakage_and_cert_digests(bad_digest: object) -> None:
    tablet = _make_sample_tablet()
    keyring, policy = _make_keyring_and_policy()
    capsule = sign_tablet_capsule(tablet, keyring, "k1")

    bad_leak_draft = replace(capsule, leakage_attestation_digest=bad_digest, signature=None)  # type: ignore[arg-type]
    bad_leak_id = compute_capsule_id(bad_leak_draft.canonical_body())
    bad_leak_unsigned = replace(bad_leak_draft, capsule_id=bad_leak_id)
    bad_leak_sig = keyring.sign("hmac-sha256", "k1", bad_leak_unsigned.signing_bytes())
    bad_leak_cap = replace(
        bad_leak_unsigned,
        signature={"algorithm": "hmac-sha256", "key_id": "k1", "sig_hex": bad_leak_sig},
    )
    leak_res = verify_tablet_capsule(
        bad_leak_cap,
        policy,
        keyring=keyring,
        now_utc="2026-06-01T00:00:00Z",
    )
    assert leak_res.valid is False
    assert leak_res.reason == "malformed_leakage_digest"

    bad_cert = dict(capsule.proof_certificate)
    bad_cert["tablet_sha256"] = bad_digest
    bad_cert_draft = replace(capsule, proof_certificate=bad_cert, signature=None)
    bad_cert_id = compute_capsule_id(bad_cert_draft.canonical_body())
    bad_cert_unsigned = replace(bad_cert_draft, capsule_id=bad_cert_id)
    bad_cert_sig = keyring.sign("hmac-sha256", "k1", bad_cert_unsigned.signing_bytes())
    bad_cert_cap = replace(
        bad_cert_unsigned,
        signature={"algorithm": "hmac-sha256", "key_id": "k1", "sig_hex": bad_cert_sig},
    )
    cert_res = verify_tablet_capsule(
        bad_cert_cap,
        policy,
        keyring=keyring,
        now_utc="2026-06-01T00:00:00Z",
    )
    assert cert_res.valid is False
    assert cert_res.reason == "malformed_proof_certificate_digest"


def test_scrubber_handles_none_empty_non_str_keys_and_nested_sets() -> None:
    assert scan_tablet_hygiene(None).clean is True
    assert scan_tablet_hygiene({}).clean is True
    assert scan_tablet_hygiene([]).clean is True
    assert assert_tablet_clean({1: "ok", 2: (None, 42, frozenset({"clean"}))}).clean is True

    dirty_payload = {
        1: [_synthetic_win_path()],
        "nested_set": {_synthetic_github_token()},
        "nested_frozenset": frozenset({_synthetic_win_path()}),
        "api_key": "not-a-real-secret-value",
        "secret": {"inner": _synthetic_github_token()},
        "empty": "",
        "none_val": None,
    }
    report = scan_tablet_hygiene(dirty_payload)
    assert report.clean is False

    with pytest.raises(TabletHygieneError):
        scrub_tablet_payload(dirty_payload, fail_closed=True)

    scrubbed, report2 = scrub_tablet_payload(dirty_payload, fail_closed=False)
    assert report2.clean is False
    assert "[REDACTED:" in scrubbed[1][0]
    assert all("[REDACTED:" in item for item in scrubbed["nested_set"])
    assert all("[REDACTED:" in item for item in scrubbed["nested_frozenset"])
    assert scrubbed["api_key"] == ""
    assert "[REDACTED:" in scrubbed["secret"]["inner"]
    assert scrubbed["empty"] == ""
    assert scrubbed["none_val"] is None
