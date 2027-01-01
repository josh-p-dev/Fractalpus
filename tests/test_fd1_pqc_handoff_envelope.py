"""Behavioral & adversarial falsification tests for FD-1 PQC handoff envelopes."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
from pathlib import Path

import pytest

from fractalpus.bus_cells import pqc_handoff_envelope as cell
from fractalpus.bus_cells.pqc_handoff_envelope import (
    ERR_DIGEST_MISMATCH,
    HandoffEnvelope,
    read_handoff_envelope,
    register_subparser,
    seal_handoff_envelope,
    verify_handoff_envelope,
    write_handoff_envelope,
)
from fractalpus.security.cnsa2_digest import is_valid_digest_hex
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    ERR_BACKEND_UNAVAILABLE,
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_SIGNATURE_INVALID,
    ML_DSA_87_ALG,
    KeyPair,
    generate_keypair,
    register_ml_dsa_87_backend,
    unregister_ml_dsa_87_backend,
)


def _sample_payload() -> dict[str, object]:
    return {
        "parent_cid": "7298e7aa-1126-4895-959d-2e662ff66333",
        "active_epics": ["FD #8913", "M9 #8425"],
        "open_prs": [8914],
        "owned_globs": [
            "fractalpus/bus_cells/pqc_handoff_envelope.py",
            "tests/test_fd1_pqc_handoff_envelope.py",
        ],
        "shift": 1,
    }


@pytest.fixture(scope="module")
def slh_keypair() -> KeyPair:
    return generate_keypair(
        DEFAULT_PQC_ALG,
        sk_seed=b"\x11" * 32,
        sk_prf=b"\x22" * 32,
        pk_seed=b"\x33" * 32,
    )


@pytest.fixture(scope="module")
def sealed_envelope(slh_keypair: KeyPair) -> HandoffEnvelope:
    return seal_handoff_envelope(
        _sample_payload(),
        slh_keypair,
        deterministic=True,
    )


def test_valid_roundtrip_default_fips205_and_sha384(
    slh_keypair: KeyPair,
    sealed_envelope: HandoffEnvelope,
) -> None:
    assert sealed_envelope.alg == "slh-dsa-shake-256f"
    assert sealed_envelope.digest_alg == "sha384"
    assert is_valid_digest_hex(sealed_envelope.payload_digest, "sha384")

    result = verify_handoff_envelope(sealed_envelope, slh_keypair.public_key)
    assert result.ok is True
    assert result.alg == "slh-dsa-shake-256f"
    assert result.digest_alg == "sha384"
    assert result.error_code is None
    assert result.payload == _sample_payload()


def test_tampered_payload_fails_closed(
    slh_keypair: KeyPair,
    sealed_envelope: HandoffEnvelope,
) -> None:
    data = sealed_envelope.to_dict()
    data["payload"] = dict(data["payload"])
    data["payload"]["shift"] = 2

    result = verify_handoff_envelope(data, slh_keypair.public_key)
    assert result.ok is False
    assert result.error_code == ERR_DIGEST_MISMATCH


def test_tampered_digest_fails_closed(
    slh_keypair: KeyPair,
    sealed_envelope: HandoffEnvelope,
) -> None:
    data = sealed_envelope.to_dict()
    last = data["payload_digest"][-1]
    flipped = "0" if last != "0" else "1"
    data["payload_digest"] = data["payload_digest"][:-1] + flipped

    result = verify_handoff_envelope(data, slh_keypair.public_key)
    assert result.ok is False
    assert result.error_code == ERR_DIGEST_MISMATCH


def test_tampered_signature_fails_closed(
    slh_keypair: KeyPair,
    sealed_envelope: HandoffEnvelope,
) -> None:
    data = sealed_envelope.to_dict()
    sig_env = dict(data["signature_envelope"])
    raw_sig = bytearray(base64.b64decode(sig_env["signature_b64"]))
    raw_sig[0] ^= 0x01
    sig_env["signature_b64"] = base64.b64encode(bytes(raw_sig)).decode("ascii")
    data["signature_envelope"] = sig_env

    result = verify_handoff_envelope(data, slh_keypair.public_key)
    assert result.ok is False
    assert result.error_code == ERR_SIGNATURE_INVALID


def test_legacy_ed25519_blocked_under_pqc_strict(
    slh_keypair: KeyPair,
    sealed_envelope: HandoffEnvelope,
) -> None:
    with pytest.raises(ValueError, match=ERR_DEPRECATED_ALG_BLOCKED):
        seal_handoff_envelope(_sample_payload(), slh_keypair, alg="ed25519", pqc_strict=True)

    data = sealed_envelope.to_dict()
    data["alg"] = "ed25519"
    sig_env = dict(data["signature_envelope"])
    sig_env["alg"] = "ed25519"
    data["signature_envelope"] = sig_env

    result = verify_handoff_envelope(data, slh_keypair.public_key, pqc_strict=True)
    assert result.ok is False
    assert result.error_code == ERR_DEPRECATED_ALG_BLOCKED


def test_ml_dsa_87_hook_unavailable_then_registered() -> None:
    unregister_ml_dsa_87_backend()
    dummy_kp = KeyPair(
        alg=ML_DSA_87_ALG,
        key_id="0" * 24,
        public_key=b"pub",
        secret_key=b"sec",
    )
    with pytest.raises(RuntimeError, match=ERR_BACKEND_UNAVAILABLE):
        seal_handoff_envelope(_sample_payload(), dummy_kp, alg=ML_DSA_87_ALG)

    secret = b"test-hmac-key-for-ml-dsa-87-hook"
    register_ml_dsa_87_backend(
        name="unit-test-hook",
        keygen=lambda: (secret, secret),
        sign=lambda msg, sk: hmac.new(sk, msg, hashlib.sha384).digest(),
        verify=lambda msg, sig, pk: hmac.compare_digest(
            hmac.new(pk, msg, hashlib.sha384).digest(), sig
        ),
    )
    try:
        kp = generate_keypair(ML_DSA_87_ALG)
        env = seal_handoff_envelope(_sample_payload(), kp, alg=ML_DSA_87_ALG)
        ok_res = verify_handoff_envelope(env, kp.public_key)
        assert ok_res.ok is True
        assert ok_res.alg == ML_DSA_87_ALG
    finally:
        unregister_ml_dsa_87_backend()

    unreg_res = verify_handoff_envelope(env, kp.public_key)
    assert unreg_res.ok is False
    assert unreg_res.error_code == ERR_BACKEND_UNAVAILABLE


def test_atomic_bomless_write_read_roundtrip(
    tmp_path: Path,
    slh_keypair: KeyPair,
    sealed_envelope: HandoffEnvelope,
) -> None:
    env_path = tmp_path / "nested" / "handoff_envelope.json"
    written = write_handoff_envelope(sealed_envelope, env_path)
    assert written == env_path
    raw = env_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")

    loaded = read_handoff_envelope(env_path)
    res = verify_handoff_envelope(loaded, slh_keypair.public_key)
    assert res.ok is True

    bom_path = tmp_path / "bom.json"
    bom_path.write_bytes(b"\xef\xbb\xbf" + raw)
    with pytest.raises(ValueError, match="BOM-less"):
        read_handoff_envelope(bom_path)


def test_cli_register_subparser_and_status(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    slh_keypair: KeyPair,
    sealed_envelope: HandoffEnvelope,
) -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_subparser(subparsers)

    status_args = parser.parse_args(["pqc-handoff", "status"])
    assert status_args.func(status_args) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["default_alg"] == "slh-dsa-shake-256f"
    assert status_out["default_digest_alg"] == "sha384"

    env_path = tmp_path / "env.json"
    pk_path = tmp_path / "pk.b64"
    write_handoff_envelope(sealed_envelope, env_path)
    pk_path.write_text(
        base64.b64encode(slh_keypair.public_key).decode("ascii"),
        encoding="utf-8",
    )
    verify_args = parser.parse_args(
        ["pqc-handoff", "verify", "--envelope", str(env_path), "--public-key", str(pk_path)]
    )
    assert verify_args.func(verify_args) == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["ok"] is True
    assert cell.HANDOFF_ENVELOPE_VERSION == "1.0"


def test_live_org_bus_entrypoint_seal_verify_and_tamper_rejection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from scripts import org_bus

    payload_path = tmp_path / "payload.json"
    env_path = tmp_path / "sealed.json"
    pk_path = tmp_path / "pk.b64"
    payload_path.write_text(json.dumps(_sample_payload()), encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus",
            "pqc-handoff",
            "seal",
            "--payload",
            str(payload_path),
            "--out",
            str(env_path),
            "--public-key-out",
            str(pk_path),
        ],
    )
    seal_rc = org_bus.main()
    assert seal_rc == 0
    seal_out = json.loads(capsys.readouterr().out)
    assert seal_out["ok"] is True
    assert env_path.is_file()
    assert pk_path.is_file()

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus",
            "pqc-handoff",
            "verify",
            "--envelope",
            str(env_path),
            "--public-key",
            str(pk_path),
        ],
    )
    verify_rc = org_bus.main()
    assert verify_rc == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["ok"] is True

    tampered = json.loads(env_path.read_text(encoding="utf-8"))
    tampered["payload"]["shift"] = 99
    env_path.write_text(json.dumps(tampered), encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "org_bus",
            "pqc-handoff",
            "verify",
            "--envelope",
            str(env_path),
            "--public-key",
            str(pk_path),
        ],
    )
    tamper_rc = org_bus.main()
    assert tamper_rc == 1
    tamper_out = json.loads(capsys.readouterr().out)
    assert tamper_out["ok"] is False
    assert tamper_out["error_code"] == ERR_DIGEST_MISMATCH

