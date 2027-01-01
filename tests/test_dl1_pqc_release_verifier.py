"""Behavioral & adversarial tests for DL-1 PQC release artifact verifier."""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path

import pytest

import fractalpus.commands
from fractalpus.cli import main as cli_main
from fractalpus.security.cnsa2_digest import SHA384SUMS_FILENAME
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    ERR_DEPRECATED_ALG_BLOCKED,
    generate_keypair,
)
from fractalpus.upgrade_cells.pqc_release_verifier import (
    ERR_DIGEST_MISMATCH,
    ERR_MALFORMED_ENVELOPE,
    ERR_MISSING_ARTIFACT,
    ERR_MISSING_ENVELOPE,
    ERR_MISSING_MANIFEST,
    SHA384SUMS_SIG_FILENAME,
    sign_pqc_release_bundle,
    verify_pqc_release_bundle,
    verify_release_artifact_pre_activation,
)


@pytest.fixture(scope="module")
def slh_keypair():
    """Generate one deterministic SLH-DSA keypair for fast real-crypto tests."""
    return generate_keypair(
        DEFAULT_PQC_ALG,
        sk_seed=b"\x11" * 32,
        sk_prf=b"\x22" * 32,
        pk_seed=b"\x33" * 32,
    )


def _make_bundle(tmp_path: Path, slh_keypair) -> tuple[Path, Path, Path]:
    bundle = tmp_path / "release_bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    wheel = bundle / "fractalpus-1.0.0-py3-none-any.whl"
    binary = bundle / "fractalpus-native-bin"
    wheel.write_bytes(b"PK\x03\x04wheel-payload-bytes")
    binary.write_bytes(b"\x7fELFnative-binary-bytes")
    sign_pqc_release_bundle(bundle, slh_keypair, deterministic=True)
    return bundle, wheel, binary


def test_happy_path_slh_dsa_sha384_bundle(tmp_path: Path, slh_keypair) -> None:
    bundle, wheel, binary = _make_bundle(tmp_path, slh_keypair)
    result = verify_pqc_release_bundle(bundle, slh_keypair.public_key)
    assert result.ok is True
    assert result.error_code is None
    assert result.alg == DEFAULT_PQC_ALG
    assert result.digest_alg == "sha384"
    assert set(result.verified_artifacts) == {wheel.name, binary.name}


def test_pre_activation_single_artifact_happy_path(tmp_path: Path, slh_keypair) -> None:
    bundle, wheel, _ = _make_bundle(tmp_path, slh_keypair)
    result = verify_release_artifact_pre_activation(wheel, slh_keypair.public_key, bundle_dir=bundle)
    assert result.ok is True
    assert wheel.name in result.verified_artifacts


def test_one_byte_artifact_tamper_fails_closed(tmp_path: Path, slh_keypair) -> None:
    bundle, _, binary = _make_bundle(tmp_path, slh_keypair)
    raw = bytearray(binary.read_bytes())
    raw[-1] ^= 0x01
    binary.write_bytes(bytes(raw))

    result = verify_pqc_release_bundle(bundle, slh_keypair.public_key)
    assert result.ok is False
    assert result.error_code == ERR_DIGEST_MISMATCH


def test_deprecated_ed25519_downgrade_blocked_under_pqc_strict(tmp_path: Path, slh_keypair) -> None:
    bundle, _, _ = _make_bundle(tmp_path, slh_keypair)
    sig_path = bundle / SHA384SUMS_SIG_FILENAME
    doc = json.loads(sig_path.read_text(encoding="utf-8"))
    doc["alg"] = "ed25519"
    sig_path.write_text(json.dumps(doc), encoding="utf-8")

    result = verify_pqc_release_bundle(bundle, slh_keypair.public_key, pqc_strict=True)
    assert result.ok is False
    assert result.error_code == ERR_DEPRECATED_ALG_BLOCKED


def test_missing_manifest_fails_closed(tmp_path: Path, slh_keypair) -> None:
    bundle, _, _ = _make_bundle(tmp_path, slh_keypair)
    (bundle / SHA384SUMS_FILENAME).unlink()

    result = verify_pqc_release_bundle(bundle, slh_keypair.public_key)
    assert result.ok is False
    assert result.error_code == ERR_MISSING_MANIFEST


def test_missing_and_malformed_envelope_fail_closed(tmp_path: Path, slh_keypair) -> None:
    bundle, _, _ = _make_bundle(tmp_path, slh_keypair)
    sig_path = bundle / SHA384SUMS_SIG_FILENAME
    sig_path.unlink()

    missing_res = verify_pqc_release_bundle(bundle, slh_keypair.public_key)
    assert missing_res.ok is False
    assert missing_res.error_code == ERR_MISSING_ENVELOPE

    sig_path.write_text("{not-valid-json", encoding="utf-8")
    malformed_res = verify_pqc_release_bundle(bundle, slh_keypair.public_key)
    assert malformed_res.ok is False
    assert malformed_res.error_code == ERR_MALFORMED_ENVELOPE


def test_missing_artifact_listed_in_manifest_fails_closed(tmp_path: Path, slh_keypair) -> None:
    bundle, _, binary = _make_bundle(tmp_path, slh_keypair)
    binary.unlink()

    result = verify_pqc_release_bundle(bundle, slh_keypair.public_key)
    assert result.ok is False
    assert result.error_code == ERR_MISSING_ARTIFACT


def test_cli_live_entrypoint_verify_ok_and_fail(tmp_path: Path, slh_keypair, capsys) -> None:
    specs = fractalpus.commands.discover_commands()
    assert "pqc-release-verify" in specs
    spec = specs["pqc-release-verify"]
    assert spec.handler is not None

    bundle, _, binary = _make_bundle(tmp_path, slh_keypair)
    pub_file = tmp_path / "pub.json"
    pub_file.write_text(
        json.dumps(
            {
                "alg": slh_keypair.alg,
                "key_id": slh_keypair.key_id,
                "public_key_b64": base64.b64encode(slh_keypair.public_key).decode("ascii"),
            }
        ),
        encoding="utf-8",
    )

    rc_discovered = spec.handler(
        argparse.Namespace(
            pqc_release_action="verify",
            bundle_dir=str(bundle),
            pubkey_file=str(pub_file),
            manifest_file=None,
            envelope_file=None,
            allow_deprecated=False,
            json_output=True,
        )
    )
    assert rc_discovered == 0
    payload_discovered = json.loads(capsys.readouterr().out)
    assert payload_discovered["ok"] is True

    rc_ok = cli_main(
        [
            "pqc-release-verify",
            "verify",
            "--bundle-dir",
            str(bundle),
            "--pubkey-file",
            str(pub_file),
            "--json",
        ]
    )
    assert rc_ok == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["ok"] is True
    assert payload_ok["alg"] == DEFAULT_PQC_ALG

    binary.write_bytes(b"tampered")
    rc_fail = cli_main(
        [
            "pqc-release-verify",
            "verify",
            "--bundle-dir",
            str(bundle),
            "--pubkey-file",
            str(pub_file),
            "--json",
        ]
    )
    assert rc_fail == 1
    payload_fail = json.loads(capsys.readouterr().out)
    assert payload_fail["ok"] is False
    assert payload_fail["error_code"] == ERR_DIGEST_MISMATCH
