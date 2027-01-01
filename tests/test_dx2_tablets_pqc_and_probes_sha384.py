"""Tests for DX-2 (#8685): tablets_federated PQC quorum signing and organ_probes SHA-384."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from fractalpus.organ_probes import _load_custom_module, discover_organ_probes
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    ERR_DEPRECATED_ALG_BLOCKED,
    generate_keypair,
)
from fractalpus.tablets_federated.schema import DomainPackTablet
from fractalpus.tablets_federated.signing import (
    TabletKeyring,
    TabletSigningError,
    TabletTrustPolicy,
    sign_tablet_capsule,
    verify_tablet_capsule,
)


def _make_pqc_keyring(
    names: tuple[str, ...] = ("node-a", "node-b", "node-c"),
) -> tuple[TabletKeyring, dict[str, bytes]]:
    signers = {}
    verifiers = {}
    for name in names:
        kp = generate_keypair(DEFAULT_PQC_ALG)
        signers[name] = kp
        verifiers[name] = kp.public_key
    keyring = TabletKeyring(pqc_signers=signers, pqc_verifiers=verifiers)
    return keyring, verifiers


def _make_tablet() -> DomainPackTablet:
    return DomainPackTablet.create(
        domain_pack="general",
        title="DX-2 PQC Quorum Tablet",
        publisher_id="pub-dx2",
        invariants=("Always fail closed on invalid PQC quorum.",),
        created_utc="2027-01-01T00:00:00Z",
        expiry_utc="2028-01-01T00:00:00Z",
    )


def test_pqc_2_of_3_quorum_sign_and_verify() -> None:
    keyring, _ = _make_pqc_keyring()
    payload = b"canonical-tablet-payload-v2"

    env = keyring.sign_quorum(
        payload,
        ("node-a", "node-b"),
        scheme=DEFAULT_PQC_ALG,
        pqc_strict=True,
    )
    assert env["scheme"] == DEFAULT_PQC_ALG
    assert env["digest_sha384"] == hashlib.sha384(payload).hexdigest()
    assert len(env["signatures"]) == 2

    ok, reason = keyring.verify_quorum(
        payload,
        env,
        threshold=2,
        trusted_key_ids=("node-a", "node-b", "node-c"),
        pqc_strict=True,
    )
    assert ok is True
    assert reason == "ok"


def test_pqc_quorum_rejects_tampered_payload() -> None:
    keyring, _ = _make_pqc_keyring()
    payload = b"canonical-tablet-payload-v2"
    env = keyring.sign_quorum(payload, ("node-a", "node-b"), scheme=DEFAULT_PQC_ALG)

    ok, reason = keyring.verify_quorum(
        b"tampered-tablet-payload-v2",
        env,
        threshold=2,
        pqc_strict=True,
    )
    assert ok is False
    assert reason == "digest_sha384_mismatch"


def test_pqc_quorum_rejects_forged_signature() -> None:
    keyring, _ = _make_pqc_keyring()
    payload = b"canonical-tablet-payload-v2"
    env = keyring.sign_quorum(payload, ("node-a", "node-b"), scheme=DEFAULT_PQC_ALG)
    forged = {
        "scheme": env["scheme"],
        "digest_sha384": env["digest_sha384"],
        "signatures": [
            env["signatures"][0],
            {
                "key_id": "node-b",
                "alg": DEFAULT_PQC_ALG,
                "sig_hex": b"not-a-valid-pqc-envelope".hex(),
            },
        ],
    }

    ok, reason = keyring.verify_quorum(payload, forged, threshold=2, pqc_strict=True)
    assert ok is False
    assert reason == "insufficient_quorum"


def test_pqc_quorum_rejects_duplicate_signer_ids() -> None:
    keyring, _ = _make_pqc_keyring()
    payload = b"canonical-tablet-payload-v2"

    with pytest.raises(TabletSigningError, match="duplicate signer key_id"):
        keyring.sign_quorum(payload, ("node-a", "node-a"), scheme=DEFAULT_PQC_ALG)

    env = keyring.sign_quorum(payload, ("node-a",), scheme=DEFAULT_PQC_ALG)
    dup_env = {
        "scheme": env["scheme"],
        "digest_sha384": env["digest_sha384"],
        "signatures": [env["signatures"][0], dict(env["signatures"][0])],
    }
    ok, reason = keyring.verify_quorum(payload, dup_env, threshold=2, pqc_strict=True)
    assert ok is False
    assert reason == "duplicate_signer_id"


def test_pqc_quorum_rejects_insufficient_quorum() -> None:
    keyring, _ = _make_pqc_keyring()
    payload = b"canonical-tablet-payload-v2"
    env = keyring.sign_quorum(payload, ("node-a",), scheme=DEFAULT_PQC_ALG)

    ok, reason = keyring.verify_quorum(payload, env, threshold=2, pqc_strict=True)
    assert ok is False
    assert reason == "insufficient_quorum"


@pytest.mark.parametrize("legacy_alg", ("hmac-sha256", "ed25519-envelope"))
def test_pqc_strict_blocks_legacy_algorithms(legacy_alg: str) -> None:
    keyring = TabletKeyring(
        hmac_keys={"k1": b"secret-key-bytes"},
        ed25519_signers={"k1": lambda data: hashlib.sha256(data).digest()},
        ed25519_verifiers={"k1": lambda data, sig: sig == hashlib.sha256(data).digest()},
    )
    payload = b"legacy-payload"

    with pytest.raises(TabletSigningError, match=ERR_DEPRECATED_ALG_BLOCKED):
        keyring.sign(legacy_alg, "k1", payload, pqc_strict=True)

    with pytest.raises(TabletSigningError, match=ERR_DEPRECATED_ALG_BLOCKED):
        keyring.sign_quorum(payload, ("k1",), scheme=legacy_alg, pqc_strict=True)

    assert keyring.verify(legacy_alg, "k1", payload, "aa" * 32, pqc_strict=True) is False

    tablet = _make_tablet()
    cap = sign_tablet_capsule(tablet, keyring, "k1", signature_scheme=legacy_alg)
    strict_policy = TabletTrustPolicy(trusted_key_ids=("k1",), pqc_strict=True)
    res = verify_tablet_capsule(
        cap,
        strict_policy,
        keyring=keyring,
        now_utc="2027-06-01T00:00:00Z",
    )
    assert res.valid is False
    assert res.reason == f"{ERR_DEPRECATED_ALG_BLOCKED}:{legacy_alg}"


def test_organ_probes_uses_sha384_and_zero_sha1(tmp_path: Path) -> None:
    probe_init = Path(__file__).resolve().parent.parent / "fractalpus" / "organ_probes" / "__init__.py"
    source = probe_init.read_text(encoding="utf-8")
    assert "sha1" not in source.lower()
    assert "hashlib.sha384(" in source

    custom_probe = tmp_path / "dx2_sample_probe.py"
    custom_probe.write_text(
        "ORGAN_PROBE_SPEC = {\n"
        '    "id": "dx2_sample",\n'
        '    "name": "DX-2 Sample Probe",\n'
        '    "audit_fn": lambda ctx: {"status": "ok"},\n'
        "}\n",
        encoding="utf-8",
    )
    mod = _load_custom_module(custom_probe, tmp_path)
    expected_digest = hashlib.sha384(f"{tmp_path}:{custom_probe}".encode()).hexdigest()[:12]
    assert expected_digest in mod.__name__

    records = discover_organ_probes(package_dir=tmp_path)
    assert len(records) == 1
    assert records[0]["id"] == "dx2_sample"
