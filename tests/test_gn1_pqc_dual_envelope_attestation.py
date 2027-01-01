"""Adversarial falsification tests for GN-1 (#9169) CNSA 2.0 dual-envelope chain attestation."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac

import pytest

from fractalpus.security.cnsa2_digest import genesis_hash_for_alg, is_valid_digest_hex
from fractalpus.security.pqc_crypto import (
    ML_DSA_87_ALG,
    MlDsa87Backend,
    unregister_ml_dsa_87_backend,
)
from fractalpus.security.pqc_dual_envelope_attestation import (
    ERR_BROKEN_PARENT_LINK,
    ERR_DIGEST_DOWNGRADE_REJECTED,
    ERR_EMPTY_CHAIN,
    ERR_MISSING_DUAL_SIGNATURE,
    ERR_ML_DSA_87_BACKEND_UNAVAILABLE,
    ERR_ML_DSA_87_SIGNATURE_INVALID,
    ERR_PAYLOAD_DIGEST_MISMATCH,
    ERR_REPLAY_NONCE_COLLISION,
    ERR_SLH_DSA_SIGNATURE_INVALID,
    ERR_SUITE_DOWNGRADE_REJECTED,
    DualEnvelopeLink,
    compute_link_digest_sha384,
    sign_dual_envelope_link,
    verify_dual_envelope_chain,
)
from fractalpus.security.pqc_slh_dsa import slh_keygen


def _make_deterministic_ml_dsa_backend() -> MlDsa87Backend:
    """Deterministic MlDsa87Backend test harness using keyed SHA-384 MAC."""

    def keygen() -> tuple[bytes, bytes]:
        sk = b"ml-dsa-87-test-secret-key-seed-0001"
        pk = hashlib.sha384(b"pk:" + sk).digest()
        return pk, sk

    def sign(msg: bytes, sk: bytes) -> bytes:
        pk = hashlib.sha384(b"pk:" + sk).digest()
        return hmac.new(pk, msg, hashlib.sha384).digest()

    def verify(msg: bytes, sig: bytes, pk: bytes) -> bool:
        expected = hmac.new(pk, msg, hashlib.sha384).digest()
        return hmac.compare_digest(expected, sig)

    return MlDsa87Backend(
        name="test-ml-dsa-87-harness",
        keygen=keygen,
        sign=sign,
        verify=verify,
    )


@pytest.fixture(scope="module")
def slh_shake_keys() -> tuple[bytes, bytes]:
    return slh_keygen(
        "slh-dsa-shake-256f",
        sk_seed=b"\x11" * 32,
        sk_prf=b"\x22" * 32,
        pk_seed=b"\x33" * 32,
    )


@pytest.fixture(scope="module")
def slh_sha2_keys() -> tuple[bytes, bytes]:
    return slh_keygen(
        "slh-dsa-sha2-256f",
        sk_seed=b"\x44" * 32,
        sk_prf=b"\x55" * 32,
        pk_seed=b"\x66" * 32,
    )


@pytest.fixture(scope="module")
def ml_backend_and_keys() -> tuple[MlDsa87Backend, bytes, bytes]:
    backend = _make_deterministic_ml_dsa_backend()
    pk, sk = backend.keygen()
    return backend, pk, sk


def _build_chain(
    payloads: list[bytes],
    *,
    slh_alg: str,
    slh_pk: bytes,
    slh_sk: bytes,
    ml_pk: bytes,
    ml_sk: bytes,
    ml_backend: MlDsa87Backend,
) -> list[DualEnvelopeLink]:
    links: list[DualEnvelopeLink] = []
    parent: str | None = genesis_hash_for_alg("sha384")
    for idx, payload in enumerate(payloads):
        link = sign_dual_envelope_link(
            payload,
            index=idx,
            parent_digest_sha384=parent,
            nonce=f"nonce-{slh_alg}-{idx:04d}",
            slh_public_key=slh_pk,
            slh_secret_key=slh_sk,
            ml_dsa_public_key=ml_pk,
            ml_dsa_secret_key=ml_sk,
            slh_dsa_alg=slh_alg,
            ml_dsa_alg=ML_DSA_87_ALG,
            ml_dsa_87_backend=ml_backend,
            created_utc=f"2027-01-01T00:00:0{idx}Z",
            deterministic=True,
        )
        links.append(link)
        parent = compute_link_digest_sha384(link)
    return links


@pytest.mark.parametrize(
    ("slh_alg", "keys_fixture"),
    [
        ("slh-dsa-shake-256f", "slh_shake_keys"),
        ("slh-dsa-sha2-256f", "slh_sha2_keys"),
    ],
)
def test_valid_multihop_chain_verifies(
    slh_alg: str,
    keys_fixture: str,
    request: pytest.FixtureRequest,
    ml_backend_and_keys: tuple[MlDsa87Backend, bytes, bytes],
) -> None:
    slh_pk, slh_sk = request.getfixturevalue(keys_fixture)
    ml_backend, ml_pk, ml_sk = ml_backend_and_keys
    payloads = [b"genesis-record", b"hop-1-attestation", b"hop-2-attestation"]

    links = _build_chain(
        payloads,
        slh_alg=slh_alg,
        slh_pk=slh_pk,
        slh_sk=slh_sk,
        ml_pk=ml_pk,
        ml_sk=ml_sk,
        ml_backend=ml_backend,
    )

    receipt = verify_dual_envelope_chain(
        links,
        payloads,
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert receipt.ok is True
    assert receipt.verified_links == len(payloads)
    assert receipt.rejected_reason == ""
    assert is_valid_digest_hex(receipt.chain_digest_sha384, "sha384")
    assert len(receipt.chain_digest_sha384) == 96
    assert len(receipt.link_records) == len(payloads)


@pytest.mark.parametrize("bad_digest", ["sha256", "sha-256", "md5", "sha1", "sha-1"])
def test_digest_downgrade_rejected(
    bad_digest: str,
    slh_shake_keys: tuple[bytes, bytes],
    ml_backend_and_keys: tuple[MlDsa87Backend, bytes, bytes],
) -> None:
    slh_pk, slh_sk = slh_shake_keys
    ml_backend, ml_pk, ml_sk = ml_backend_and_keys
    payloads = [b"genesis"]
    links = _build_chain(
        payloads,
        slh_alg="slh-dsa-shake-256f",
        slh_pk=slh_pk,
        slh_sk=slh_sk,
        ml_pk=ml_pk,
        ml_sk=ml_sk,
        ml_backend=ml_backend,
    )
    downgraded = [dataclasses.replace(links[0], digest_alg=bad_digest)]

    receipt = verify_dual_envelope_chain(
        downgraded,
        payloads,
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert receipt.ok is False
    assert receipt.chain_digest_sha384 == ""
    assert ERR_DIGEST_DOWNGRADE_REJECTED in receipt.rejected_reason


@pytest.mark.parametrize("bad_suite", ["rsa", "rsa-pss", "ecdsa", "ed25519", "dsa", "hmac"])
def test_suite_downgrade_rejected(
    bad_suite: str,
    slh_shake_keys: tuple[bytes, bytes],
    ml_backend_and_keys: tuple[MlDsa87Backend, bytes, bytes],
) -> None:
    slh_pk, slh_sk = slh_shake_keys
    ml_backend, ml_pk, ml_sk = ml_backend_and_keys
    payloads = [b"genesis"]
    links = _build_chain(
        payloads,
        slh_alg="slh-dsa-shake-256f",
        slh_pk=slh_pk,
        slh_sk=slh_sk,
        ml_pk=ml_pk,
        ml_sk=ml_sk,
        ml_backend=ml_backend,
    )
    downgraded_slh = [dataclasses.replace(links[0], slh_dsa_alg=bad_suite)]
    r1 = verify_dual_envelope_chain(
        downgraded_slh,
        payloads,
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert r1.ok is False
    assert ERR_SUITE_DOWNGRADE_REJECTED in r1.rejected_reason

    downgraded_ml = [dataclasses.replace(links[0], ml_dsa_alg=bad_suite)]
    r2 = verify_dual_envelope_chain(
        downgraded_ml,
        payloads,
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert r2.ok is False
    assert ERR_SUITE_DOWNGRADE_REJECTED in r2.rejected_reason


def test_missing_dual_signature_rejected(
    slh_shake_keys: tuple[bytes, bytes],
    ml_backend_and_keys: tuple[MlDsa87Backend, bytes, bytes],
) -> None:
    slh_pk, slh_sk = slh_shake_keys
    ml_backend, ml_pk, ml_sk = ml_backend_and_keys
    payloads = [b"genesis"]
    links = _build_chain(
        payloads,
        slh_alg="slh-dsa-shake-256f",
        slh_pk=slh_pk,
        slh_sk=slh_sk,
        ml_pk=ml_pk,
        ml_sk=ml_sk,
        ml_backend=ml_backend,
    )
    missing_slh = [dataclasses.replace(links[0], slh_dsa_sig_b64="")]
    r1 = verify_dual_envelope_chain(
        missing_slh,
        payloads,
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert r1.ok is False
    assert ERR_MISSING_DUAL_SIGNATURE in r1.rejected_reason

    missing_ml = [dataclasses.replace(links[0], ml_dsa_sig_b64="")]
    r2 = verify_dual_envelope_chain(
        missing_ml,
        payloads,
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert r2.ok is False
    assert ERR_MISSING_DUAL_SIGNATURE in r2.rejected_reason


def test_broken_parent_link_and_tampered_payload_rejected(
    slh_shake_keys: tuple[bytes, bytes],
    ml_backend_and_keys: tuple[MlDsa87Backend, bytes, bytes],
) -> None:
    slh_pk, slh_sk = slh_shake_keys
    ml_backend, ml_pk, ml_sk = ml_backend_and_keys
    payloads = [b"hop-0", b"hop-1"]
    links = _build_chain(
        payloads,
        slh_alg="slh-dsa-shake-256f",
        slh_pk=slh_pk,
        slh_sk=slh_sk,
        ml_pk=ml_pk,
        ml_sk=ml_sk,
        ml_backend=ml_backend,
    )

    bad_parent = [links[0], dataclasses.replace(links[1], parent_digest_sha384="a" * 96)]
    r_parent = verify_dual_envelope_chain(
        bad_parent,
        payloads,
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert r_parent.ok is False
    assert ERR_BROKEN_PARENT_LINK in r_parent.rejected_reason

    r_tamper = verify_dual_envelope_chain(
        links,
        [b"hop-0", b"hop-1-TAMPERED"],
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert r_tamper.ok is False
    assert ERR_PAYLOAD_DIGEST_MISMATCH in r_tamper.rejected_reason


def test_invalid_signatures_and_replay_nonce_rejected(
    slh_shake_keys: tuple[bytes, bytes],
    ml_backend_and_keys: tuple[MlDsa87Backend, bytes, bytes],
) -> None:
    slh_pk, slh_sk = slh_shake_keys
    ml_backend, ml_pk, ml_sk = ml_backend_and_keys
    payloads = [b"hop-0"]
    links = _build_chain(
        payloads,
        slh_alg="slh-dsa-shake-256f",
        slh_pk=slh_pk,
        slh_sk=slh_sk,
        ml_pk=ml_pk,
        ml_sk=ml_sk,
        ml_backend=ml_backend,
    )

    raw_slh = bytearray(base64.b64decode(links[0].slh_dsa_sig_b64))
    raw_slh[0] ^= 0xFF
    bad_slh = [dataclasses.replace(links[0], slh_dsa_sig_b64=base64.b64encode(bytes(raw_slh)).decode("ascii"))]
    r_slh = verify_dual_envelope_chain(
        bad_slh,
        payloads,
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert r_slh.ok is False
    assert ERR_SLH_DSA_SIGNATURE_INVALID in r_slh.rejected_reason

    raw_ml = bytearray(base64.b64decode(links[0].ml_dsa_sig_b64))
    raw_ml[0] ^= 0xFF
    bad_ml = [dataclasses.replace(links[0], ml_dsa_sig_b64=base64.b64encode(bytes(raw_ml)).decode("ascii"))]
    r_ml = verify_dual_envelope_chain(
        bad_ml,
        payloads,
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert r_ml.ok is False
    assert ERR_ML_DSA_87_SIGNATURE_INVALID in r_ml.rejected_reason

    # Replay-nonce collision across two hops
    dup_nonce = "reused-nonce-0001"
    hop0 = sign_dual_envelope_link(
        b"hop-0",
        index=0,
        parent_digest_sha384=genesis_hash_for_alg("sha384"),
        nonce=dup_nonce,
        slh_public_key=slh_pk,
        slh_secret_key=slh_sk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_secret_key=ml_sk,
        ml_dsa_87_backend=ml_backend,
        deterministic=True,
    )
    hop1 = sign_dual_envelope_link(
        b"hop-1",
        index=1,
        parent_digest_sha384=compute_link_digest_sha384(hop0),
        nonce=dup_nonce,
        slh_public_key=slh_pk,
        slh_secret_key=slh_sk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_secret_key=ml_sk,
        ml_dsa_87_backend=ml_backend,
        deterministic=True,
    )
    r_replay = verify_dual_envelope_chain(
        [hop0, hop1],
        [b"hop-0", b"hop-1"],
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert r_replay.ok is False
    assert ERR_REPLAY_NONCE_COLLISION in r_replay.rejected_reason


def test_empty_chain_and_missing_ml_dsa_backend_rejected(
    slh_shake_keys: tuple[bytes, bytes],
    ml_backend_and_keys: tuple[MlDsa87Backend, bytes, bytes],
) -> None:
    slh_pk, slh_sk = slh_shake_keys
    ml_backend, ml_pk, ml_sk = ml_backend_and_keys

    r_empty = verify_dual_envelope_chain(
        [],
        [],
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=ml_backend,
    )
    assert r_empty.ok is False
    assert ERR_EMPTY_CHAIN in r_empty.rejected_reason

    unregister_ml_dsa_87_backend()
    links = _build_chain(
        [b"genesis"],
        slh_alg="slh-dsa-shake-256f",
        slh_pk=slh_pk,
        slh_sk=slh_sk,
        ml_pk=ml_pk,
        ml_sk=ml_sk,
        ml_backend=ml_backend,
    )
    r_no_backend = verify_dual_envelope_chain(
        links,
        [b"genesis"],
        slh_public_key=slh_pk,
        ml_dsa_public_key=ml_pk,
        ml_dsa_87_backend=None,
    )
    assert r_no_backend.ok is False
    assert ERR_ML_DSA_87_BACKEND_UNAVAILABLE in r_no_backend.rejected_reason
