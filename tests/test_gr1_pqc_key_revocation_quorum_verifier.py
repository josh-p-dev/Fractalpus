"""Behavioral and adversarial falsification tests for PQC key-rotation overlap
and quorum-backed revocation verification (GR1).

Pure Python 3.10+ stdlib ONLY. Real SLH-DSA keys via ``pqc_crypto``.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

import pytest

from fractalpus.security.cnsa2_digest import hash_bytes
from fractalpus.security.pqc_crypto import (
    SignatureEnvelopeV2,
    generate_keypair,
    sign_envelope,
)
from fractalpus.security.pqc_key_revocation_quorum_verifier import (
    ERR_KEY_EPOCH_EXPIRED,
    ERR_QUORUM_EMPTY_VOTER_SET,
    ERR_QUORUM_NOT_MET,
    ERR_QUORUM_SIGNATURE_INVALID,
    ERR_QUORUM_VOTER_DUPLICATE,
    ERR_QUORUM_VOTER_UNKNOWN,
    PqcRevocationQuorumLedger,
    RevocationStatement,
    VoterSignature,
    verify_overlap_with_revocation,
    verify_revocation_quorum,
)
from fractalpus.security.pqc_key_rotation_verifier import (
    ERR_GRACE_WINDOW_EXPIRED,
    ERR_KEY_REVOKED,
    KEY_STATE_ACTIVE,
    KEY_STATE_GRACE,
    KEY_STATE_REVOKED,
    PqcKeyRing,
)

BASE_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
BASE_NOW_STR = "2027-01-01T12:00:00Z"
PAYLOAD = b'{"event":"gr1_overlap_quorum_test","cnsa2":true}'


@pytest.fixture(scope="module")
def key_v1():
    return generate_keypair()


@pytest.fixture(scope="module")
def key_v2():
    return generate_keypair()


@pytest.fixture(scope="module")
def voter_keys():
    return {
        "voter-a": generate_keypair(),
        "voter-b": generate_keypair(),
        "voter-c": generate_keypair(),
    }


@pytest.fixture(scope="module")
def outsider_key():
    return generate_keypair()


@pytest.fixture(scope="module")
def env_v1(key_v1):
    return sign_envelope(PAYLOAD, key_v1, alg=key_v1.alg, pqc_strict=True)


@pytest.fixture(scope="module")
def env_v2(key_v2):
    return sign_envelope(PAYLOAD, key_v2, alg=key_v2.alg, pqc_strict=True)


def _voter_keyring(voter_keys) -> dict[str, bytes]:
    return {vid: kp.public_key for vid, kp in voter_keys.items()}


def _sign_statement(statement: RevocationStatement, voter_id: str, keypair) -> VoterSignature:
    env = sign_envelope(statement.canonical_bytes(), keypair, alg=keypair.alg, pqc_strict=True)
    return VoterSignature(voter_id=voter_id, envelope=env)


def _make_overlap_ring(key_v1, key_v2, grace_seconds: float = 3600.0) -> PqcKeyRing:
    ring = PqcKeyRing()
    ring.add_key(key_v1, state=KEY_STATE_ACTIVE, created_utc=BASE_NOW_STR)
    ring.rotate_to(key_v2, grace_seconds=grace_seconds, now_utc=BASE_NOW)
    return ring


def _flip_first_sig_bit(env: SignatureEnvelopeV2) -> SignatureEnvelopeV2:
    raw_sig = bytearray(base64.b64decode(env.signature_b64.encode("ascii"), validate=True))
    raw_sig[0] ^= 0x01
    return SignatureEnvelopeV2(
        version=env.version,
        alg=env.alg,
        key_id=env.key_id,
        payload_sha256=env.payload_sha256,
        signature_b64=base64.b64encode(bytes(raw_sig)).decode("ascii"),
        created_utc=env.created_utc,
    )


def test_valid_overlap_window_accepts_grace_and_active_keys(key_v1, key_v2, env_v1, env_v2):
    ring = _make_overlap_ring(key_v1, key_v2, grace_seconds=3600.0)
    ledger = PqcRevocationQuorumLedger()
    epoch_expires = "2027-01-01T14:00:00Z"

    # At midpoint and exact grace boundary, both GRACE and ACTIVE verify cleanly.
    at_midpoint = BASE_NOW + timedelta(seconds=1800)
    at_boundary = BASE_NOW + timedelta(seconds=3600)

    res_v1_mid = verify_overlap_with_revocation(
        ring, ledger, env_v1, PAYLOAD, key_epoch_expires_utc=epoch_expires, now_utc=at_midpoint
    )
    res_v2_mid = verify_overlap_with_revocation(
        ring, ledger, env_v2, PAYLOAD, key_epoch_expires_utc=epoch_expires, now_utc=at_midpoint
    )
    res_v1_end = verify_overlap_with_revocation(
        ring, ledger, env_v1, PAYLOAD, key_epoch_expires_utc=epoch_expires, now_utc=at_boundary
    )

    assert res_v1_mid.ok and bool(res_v1_mid)
    assert res_v1_mid.key_state == KEY_STATE_GRACE
    assert res_v1_mid.error_code is None
    assert bytes.fromhex(res_v1_mid.receipt_sha384).hex() == res_v1_mid.receipt_sha384
    assert len(res_v1_mid.receipt_sha384) == len(hash_bytes(b"", alg="sha384"))

    assert res_v2_mid.ok and bool(res_v2_mid)
    assert res_v2_mid.key_state == KEY_STATE_ACTIVE
    assert res_v2_mid.error_code is None
    assert bytes.fromhex(res_v2_mid.receipt_sha384).hex() == res_v2_mid.receipt_sha384
    assert len(res_v2_mid.receipt_sha384) == len(hash_bytes(b"", alg="sha384"))
    assert res_v1_mid.receipt_sha384 != res_v2_mid.receipt_sha384

    assert res_v1_end.ok and res_v1_end.key_state == KEY_STATE_GRACE


def test_quorum_revocation_rejects_key_immediately_even_inside_overlap(
    key_v1, key_v2, voter_keys, env_v1, env_v2
):
    ring = _make_overlap_ring(key_v1, key_v2, grace_seconds=3600.0)
    ledger = PqcRevocationQuorumLedger()
    stmt = RevocationStatement(
        key_id=key_v1.key_id,
        reason="emergency_compromise",
        epoch=1,
        issued_utc=BASE_NOW_STR,
    )
    # 2 of 3 voters -> strict majority (2 * 2 = 4 > 3).
    votes = [
        _sign_statement(stmt, "voter-a", voter_keys["voter-a"]),
        _sign_statement(stmt, "voter-c", voter_keys["voter-c"]),
    ]
    proof = verify_revocation_quorum(stmt, votes, _voter_keyring(voter_keys), pqc_strict=True)
    assert proof.quorum_met and bool(proof)
    assert proof.valid_acks == 2
    assert proof.voter_count == 3
    assert proof.verified_voter_ids == ("voter-a", "voter-c")
    assert proof.error_code is None

    entry = ring.revoke_with_quorum(proof, ledger=ledger, now_utc=BASE_NOW)
    assert entry.state == KEY_STATE_REVOKED
    assert ledger.is_revoked(key_v1.key_id)

    # Even immediately inside the overlap window, key_v1 must fail closed.
    res_v1 = verify_overlap_with_revocation(
        ring,
        ledger,
        env_v1,
        PAYLOAD,
        key_epoch_expires_utc="2027-01-01T14:00:00Z",
        now_utc=BASE_NOW + timedelta(seconds=10),
    )
    assert not res_v1.ok and not bool(res_v1)
    assert res_v1.key_state == KEY_STATE_REVOKED
    assert res_v1.error_code == ERR_KEY_REVOKED
    assert res_v1.metadata["ledger_entry_sha384"] == ledger.get_entry(key_v1.key_id).entry_sha384

    # Incoming ACTIVE key_v2 continues to verify cleanly.
    res_v2 = verify_overlap_with_revocation(
        ring,
        ledger,
        env_v2,
        PAYLOAD,
        key_epoch_expires_utc="2027-01-01T14:00:00Z",
        now_utc=BASE_NOW + timedelta(seconds=10),
    )
    assert res_v2.ok and res_v2.key_state == KEY_STATE_ACTIVE


def test_expired_key_epoch_and_expired_grace_boundary_fail_closed(key_v1, key_v2, env_v1, env_v2):
    ring = _make_overlap_ring(key_v1, key_v2, grace_seconds=600.0)
    ledger = PqcRevocationQuorumLedger()

    # Grace expires at +600s, epoch expires at +1200s -> GRACE_WINDOW_EXPIRED at +601s.
    res_grace_expired = verify_overlap_with_revocation(
        ring,
        ledger,
        env_v1,
        PAYLOAD,
        key_epoch_expires_utc="2027-01-01T12:20:00Z",
        now_utc=BASE_NOW + timedelta(seconds=601),
    )
    assert not res_grace_expired.ok
    assert res_grace_expired.error_code == ERR_GRACE_WINDOW_EXPIRED
    assert res_grace_expired.key_state == KEY_STATE_GRACE

    # Epoch expires before check time -> KEY_EPOCH_EXPIRED even for ACTIVE key_v2.
    res_epoch_expired = verify_overlap_with_revocation(
        ring,
        ledger,
        env_v2,
        PAYLOAD,
        key_epoch_expires_utc="2027-01-01T12:05:00Z",
        now_utc=BASE_NOW + timedelta(seconds=301),
    )
    assert not res_epoch_expired.ok
    assert res_epoch_expired.error_code == ERR_KEY_EPOCH_EXPIRED
    assert res_epoch_expired.key_state == "EXPIRED"


def test_sub_quorum_revocation_rejected(key_v1, voter_keys):
    stmt = RevocationStatement(
        key_id=key_v1.key_id, reason="sub_quorum", epoch=1, issued_utc=BASE_NOW_STR
    )
    # 1 of 3 voters -> 1 * 2 = 2 <= 3 (strict majority not met).
    votes = [_sign_statement(stmt, "voter-a", voter_keys["voter-a"])]
    proof = verify_revocation_quorum(stmt, votes, _voter_keyring(voter_keys))

    assert not proof.quorum_met
    assert proof.valid_acks == 1
    assert proof.voter_count == 3
    assert proof.error_code == ERR_QUORUM_NOT_MET

    ring = PqcKeyRing()
    ring.add_key(key_v1, state=KEY_STATE_ACTIVE, created_utc=BASE_NOW_STR)
    ledger = PqcRevocationQuorumLedger()
    with pytest.raises(ValueError, match=ERR_QUORUM_NOT_MET):
        ledger.apply_revocation(ring, proof, now_utc=BASE_NOW)
    assert not ledger.is_revoked(key_v1.key_id)


def test_duplicate_voter_stuffing_rejected(key_v1, voter_keys):
    stmt = RevocationStatement(
        key_id=key_v1.key_id, reason="dup_stuffing", epoch=1, issued_utc=BASE_NOW_STR
    )
    vote_a = _sign_statement(stmt, "voter-a", voter_keys["voter-a"])
    proof = verify_revocation_quorum(stmt, [vote_a, vote_a], _voter_keyring(voter_keys))

    assert not proof.quorum_met
    assert proof.error_code == ERR_QUORUM_VOTER_DUPLICATE


def test_unknown_voter_rejected(key_v1, voter_keys, outsider_key):
    stmt = RevocationStatement(
        key_id=key_v1.key_id, reason="unknown_voter", epoch=1, issued_utc=BASE_NOW_STR
    )
    votes = [
        _sign_statement(stmt, "voter-a", voter_keys["voter-a"]),
        _sign_statement(stmt, "intruder", outsider_key),
    ]
    proof = verify_revocation_quorum(stmt, votes, _voter_keyring(voter_keys))

    assert not proof.quorum_met
    assert proof.error_code == ERR_QUORUM_VOTER_UNKNOWN


def test_empty_voter_set_rejected(key_v1):
    stmt = RevocationStatement(
        key_id=key_v1.key_id, reason="empty_set", epoch=1, issued_utc=BASE_NOW_STR
    )
    proof = verify_revocation_quorum(stmt, [], {})

    assert not proof.quorum_met
    assert proof.voter_count == 0
    assert proof.error_code == ERR_QUORUM_EMPTY_VOTER_SET


def test_one_bit_tampered_revocation_signature_rejected(key_v1, voter_keys):
    stmt = RevocationStatement(
        key_id=key_v1.key_id, reason="tampered_sig", epoch=1, issued_utc=BASE_NOW_STR
    )
    good_vote = _sign_statement(stmt, "voter-a", voter_keys["voter-a"])
    bad_vote = VoterSignature(
        voter_id="voter-b",
        envelope=_flip_first_sig_bit(_sign_statement(stmt, "voter-b", voter_keys["voter-b"]).envelope),
    )
    proof = verify_revocation_quorum(stmt, [good_vote, bad_vote], _voter_keyring(voter_keys))

    assert not proof.quorum_met
    assert proof.error_code == ERR_QUORUM_SIGNATURE_INVALID


def test_deterministic_sha384_receipt_and_hash_chained_ledger_integrity(
    key_v1, key_v2, voter_keys
):
    stmt1 = RevocationStatement(
        key_id=key_v1.key_id, reason="rotate_1", epoch=1, issued_utc=BASE_NOW_STR
    )
    votes1_a = [
        _sign_statement(stmt1, "voter-a", voter_keys["voter-a"]),
        _sign_statement(stmt1, "voter-b", voter_keys["voter-b"]),
    ]
    votes1_b = [votes1_a[1], votes1_a[0]]  # Reversed order must yield identical receipt.

    proof1_a = verify_revocation_quorum(stmt1, votes1_a, _voter_keyring(voter_keys))
    proof1_b = verify_revocation_quorum(stmt1, votes1_b, _voter_keyring(voter_keys))

    assert proof1_a.quorum_met and proof1_b.quorum_met
    assert bytes.fromhex(proof1_a.receipt_sha384).hex() == proof1_a.receipt_sha384
    assert len(proof1_a.receipt_sha384) == len(hash_bytes(b"", alg="sha384"))
    assert proof1_a.receipt_sha384 == proof1_b.receipt_sha384
    assert proof1_a.verified_voter_ids == ("voter-a", "voter-b")

    # Apply two sequential revocations and verify hash-chain linkage from genesis.
    ring = PqcKeyRing()
    ring.add_key(key_v1, state=KEY_STATE_ACTIVE, created_utc=BASE_NOW_STR)
    ring.add_key(key_v2, state=KEY_STATE_ACTIVE, created_utc=BASE_NOW_STR)
    ledger = PqcRevocationQuorumLedger()
    genesis = "0" * len(hash_bytes(b"", alg="sha384"))
    assert ledger.ledger_digest_sha384() == genesis

    entry1 = ledger.apply_revocation(ring, proof1_a, now_utc=BASE_NOW)
    assert entry1.prev_entry_sha384 == genesis
    assert bytes.fromhex(entry1.entry_sha384).hex() == entry1.entry_sha384
    assert len(entry1.entry_sha384) == len(hash_bytes(b"", alg="sha384"))
    assert ledger.ledger_digest_sha384() == entry1.entry_sha384

    stmt2 = RevocationStatement(
        key_id=key_v2.key_id, reason="rotate_2", epoch=2, issued_utc=BASE_NOW_STR
    )
    votes2 = [
        _sign_statement(stmt2, "voter-b", voter_keys["voter-b"]),
        _sign_statement(stmt2, "voter-c", voter_keys["voter-c"]),
    ]
    proof2 = verify_revocation_quorum(stmt2, votes2, _voter_keyring(voter_keys))
    entry2 = ledger.apply_revocation(ring, proof2, now_utc=BASE_NOW)

    assert entry2.prev_entry_sha384 == entry1.entry_sha384
    assert entry2.entry_sha384 != entry1.entry_sha384
    assert ledger.ledger_digest_sha384() == entry2.entry_sha384
    assert [e.key_id for e in ledger.entries()] == [key_v1.key_id, key_v2.key_id]
    assert len(stmt1.digest_hex()) == len(hash_bytes(stmt1.canonical_bytes(), alg="sha384"))
