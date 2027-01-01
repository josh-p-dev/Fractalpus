"""Behavioral tests for DI-1 #8548 pure-stdlib FIPS 205 SLH-DSA & PQC Envelope v2."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.pqc_cmd import COMMAND_SPEC, cmd_pqc, register_parser
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    ERR_BACKEND_UNAVAILABLE,
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_MALFORMED_ENVELOPE,
    ERR_SIGNATURE_INVALID,
    KeyPair,
    SignatureEnvelopeV2,
    generate_keypair,
    get_pqc_status,
    register_ml_dsa_87_backend,
    sign_envelope,
    unregister_ml_dsa_87_backend,
    verify_envelope,
)
from fractalpus.security.pqc_slh_dsa import SLH_DSA_SHA2_256F, SLH_DSA_SHAKE_256F


def _flip_bit(data: bytes, idx: int = 0) -> bytes:
    buf = bytearray(data)
    buf[idx] ^= 0x01
    return bytes(buf)


def test_slh_dsa_shake_256f_default_envelope_roundtrip() -> None:
    kp = generate_keypair()
    assert kp.alg == DEFAULT_PQC_ALG == "slh-dsa-shake-256f"
    assert len(kp.public_key) == SLH_DSA_SHAKE_256F.pk_bytes
    assert len(kp.secret_key) == SLH_DSA_SHAKE_256F.sk_bytes

    payload = b"fractalpus-pqc-shake-256f-attestation"
    env = sign_envelope(payload, kp, deterministic=True)
    assert env.alg == "slh-dsa-shake-256f"
    assert env.version == "2"

    sig = base64.b64decode(env.signature_b64)
    assert len(sig) == SLH_DSA_SHAKE_256F.sig_bytes

    res = verify_envelope(env.to_json(), kp.public_key, payload=payload)
    assert res.ok is True
    assert res.alg == "slh-dsa-shake-256f"
    assert res.error_code is None


def test_slh_dsa_sha2_256f_roundtrip() -> None:
    kp = generate_keypair("slh-dsa-sha2-256f")
    assert len(kp.public_key) == SLH_DSA_SHA2_256F.pk_bytes
    assert len(kp.secret_key) == SLH_DSA_SHA2_256F.sk_bytes

    payload = b"fractalpus-pqc-sha2-256f-attestation"
    env = sign_envelope(payload, kp, deterministic=True)
    assert env.alg == "slh-dsa-sha2-256f"

    sig = base64.b64decode(env.signature_b64)
    assert len(sig) == SLH_DSA_SHA2_256F.sig_bytes

    res = verify_envelope(env, kp.public_key, payload=payload)
    assert res.ok is True
    assert res.alg == "slh-dsa-sha2-256f"


def test_tampered_signature_payload_and_pubkey_fail_closed() -> None:
    kp = generate_keypair("slh-dsa-shake-256f")
    payload = b"authentic-manifest-v2"
    env = sign_envelope(payload, kp, deterministic=True)

    # 1-bit flip in signature
    bad_sig = _flip_bit(base64.b64decode(env.signature_b64), 10)
    bad_sig_env = SignatureEnvelopeV2(
        version=env.version,
        alg=env.alg,
        key_id=env.key_id,
        payload_sha256=env.payload_sha256,
        signature_b64=base64.b64encode(bad_sig).decode("ascii"),
        created_utc=env.created_utc,
    )
    res_sig = verify_envelope(bad_sig_env, kp.public_key, payload=payload)
    assert res_sig.ok is False
    assert res_sig.error_code == ERR_SIGNATURE_INVALID

    # 1-bit flip in payload
    res_payload = verify_envelope(env, kp.public_key, payload=_flip_bit(payload, 0))
    assert res_payload.ok is False
    assert res_payload.error_code == ERR_SIGNATURE_INVALID

    # 1-bit flip in public key
    res_pk = verify_envelope(env, _flip_bit(kp.public_key, 0), payload=payload)
    assert res_pk.ok is False
    assert res_pk.error_code == ERR_SIGNATURE_INVALID


def test_malformed_envelope_fails_closed() -> None:
    kp = generate_keypair("slh-dsa-shake-256f")
    res = verify_envelope("{not-json", kp.public_key)
    assert res.ok is False
    assert res.error_code == ERR_MALFORMED_ENVELOPE


def test_deprecated_ed25519_blocked_under_pqc_strict() -> None:
    legacy_kp = KeyPair(
        alg="ed25519",
        key_id="deadbeef",
        public_key=b"\x01" * 32,
        secret_key=b"\x02" * 32,
    )
    with pytest.raises(ValueError, match=ERR_DEPRECATED_ALG_BLOCKED):
        sign_envelope(b"msg", legacy_kp, alg="ed25519", pqc_strict=True)

    legacy_env = SignatureEnvelopeV2(
        version="2",
        alg="ed25519",
        key_id="deadbeef",
        payload_sha256=hashlib.sha256(b"msg").hexdigest(),
        signature_b64=base64.b64encode(b"\x00" * 64).decode("ascii"),
        created_utc="2027-01-01T00:00:00Z",
    )
    res = verify_envelope(legacy_env, b"\x01" * 32, pqc_strict=True)
    assert res.ok is False
    assert res.error_code == ERR_DEPRECATED_ALG_BLOCKED


def test_ml_dsa_87_backend_hook_fail_closed_and_registered() -> None:
    unregister_ml_dsa_87_backend()
    with pytest.raises(RuntimeError, match=ERR_BACKEND_UNAVAILABLE):
        generate_keypair("ml-dsa-87")

    # Verify fail-closed on verify too when unregistered
    orphan_env = SignatureEnvelopeV2(
        version="2",
        alg="ml-dsa-87",
        key_id=hashlib.sha256(b"pk-bytes").hexdigest()[:24],
        payload_sha256=hashlib.sha256(b"hello").hexdigest(),
        signature_b64=base64.b64encode(b"sig").decode("ascii"),
        created_utc="2027-01-01T00:00:00Z",
    )
    res_unavail = verify_envelope(orphan_env, b"pk-bytes", payload=b"hello")
    assert res_unavail.ok is False
    assert res_unavail.error_code == ERR_BACKEND_UNAVAILABLE

    try:
        register_ml_dsa_87_backend(
            name="test-stub-ml-dsa-87",
            keygen=lambda: (b"test-pk-87", b"test-sk-87"),
            sign=lambda msg, sk: hmac.new(sk, msg, hashlib.sha256).digest(),
            verify=lambda msg, sig, pk: hmac.compare_digest(
                sig,
                hmac.new(b"test-sk-87", msg, hashlib.sha256).digest(),
            ),
        )
        kp = generate_keypair("ml-dsa-87")
        env = sign_envelope(b"hello", kp)
        res = verify_envelope(env, kp.public_key, payload=b"hello")
        assert res.ok is True
        assert res.alg == "ml-dsa-87"
        assert get_pqc_status()["ml_dsa_87_backend_registered"] is True
    finally:
        unregister_ml_dsa_87_backend()


def test_pqc_cli_entrypoint_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    specs = discover_commands()
    assert "pqc" in specs

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    register_parser(sub)
    assert COMMAND_SPEC.name == "pqc"

    # status
    args_status = parser.parse_args(["pqc", "status", "--json"])
    assert cmd_pqc(args_status) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["default_alg"] == "slh-dsa-shake-256f"

    # keygen
    key_file = tmp_path / "key.json"
    pub_file = tmp_path / "pub.json"
    args_kg = parser.parse_args(
        ["pqc", "keygen", "--out-key", str(key_file), "--out-pub", str(pub_file), "--json"]
    )
    assert cmd_pqc(args_kg) == 0
    capsys.readouterr()
    assert key_file.exists() and pub_file.exists()

    # sign
    env_file = tmp_path / "env.json"
    args_sign = parser.parse_args(
        [
            "pqc",
            "sign",
            "--payload",
            "cli-payload-data",
            "--key-file",
            str(key_file),
            "--out",
            str(env_file),
            "--json",
        ]
    )
    assert cmd_pqc(args_sign) == 0
    capsys.readouterr()
    assert env_file.exists()

    # verify
    args_verify = parser.parse_args(
        [
            "pqc",
            "verify",
            "--envelope-file",
            str(env_file),
            "--pubkey-file",
            str(pub_file),
            "--payload",
            "cli-payload-data",
            "--json",
        ]
    )
    assert cmd_pqc(args_verify) == 0
    ver_out = json.loads(capsys.readouterr().out)
    assert ver_out["ok"] is True
