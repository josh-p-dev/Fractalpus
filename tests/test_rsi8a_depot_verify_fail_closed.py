"""Adversarial fail-closed tests for ``fractalpus depot verify`` (RSI-8A / #9706)."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.bridges.ssdepot_client import verify_depot_pack
from fractalpus.commands import depot_cmd

REPO_ROOT = Path(__file__).resolve().parents[1]
_HAS_PQC_DEPOT = (
    importlib.util.find_spec("smartscript_depot") is not None
    and importlib.util.find_spec("smartscript_depot.verification.pqc_envelope") is not None
)


def _run_cli_verify(args: list[str]) -> tuple[int, dict[str, object]]:
    """Run ``python -m fractalpus.cli depot verify ...`` in a live subprocess."""
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "depot", "verify", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.stdout.strip(), f"Expected JSON stdout, got empty stdout; stderr={proc.stderr!r}"
    return proc.returncode, json.loads(proc.stdout)


def test_live_subprocess_tampered_fips205_pack_fails_closed(tmp_path: Path) -> None:
    """Exact P0 reproducer: forged SLH-DSA pack must exit 1 with ok/verified/signature_verified all False."""
    tampered = tmp_path / "tampered_pack.json"
    tampered.write_text(
        json.dumps(
            {
                "alg": "SLH-DSA-SHA2-128s",
                "sig_b64": "QUFBQQ==",
                "sha384": "00" * 48,
                "command": "echo TAMPERED",
            }
        ),
        encoding="utf-8",
    )

    rc, payload = _run_cli_verify([str(tampered), "--json"])
    assert rc == 1
    assert payload["ok"] is False
    assert payload["verified"] is False
    assert payload["signature_verified"] is False
    expected_verdicts = {"DIGEST_MISMATCH", "SIGNATURE_INVALID", "MISSING_PUBLIC_KEY"}
    if not _HAS_PQC_DEPOT:
        expected_verdicts.add("PQC_VERIFIER_UNAVAILABLE")
    assert payload["verdict"] in expected_verdicts


def test_forged_signature_with_valid_digest_fails_closed(tmp_path: Path) -> None:
    """Valid SHA-384 digest + valid public key + forged SLH-DSA signature must fail closed."""
    pqc_envelope = pytest.importorskip("smartscript_depot.verification.pqc_envelope")
    pqc_slh_dsa = pytest.importorskip("smartscript_depot.verification.pqc_slh_dsa")

    pk, _sk = pqc_slh_dsa.generate_keypair("slh-dsa-shake-256f")
    pack_payload = {"id": "forged.sig", "command": "echo FORGED"}
    digest = pqc_envelope.compute_payload_digest(pack_payload, digest_alg="sha384")

    forged_pack = tmp_path / "forged_sig.json"
    forged_pack.write_text(
        json.dumps(
            {
                "payload": pack_payload,
                "envelope": {
                    "schema_version": "pack_envelope.v2",
                    "alg": "slh-dsa-shake-256f",
                    "digest_alg": "sha384",
                    "payload_digest": digest,
                    "key_id": "test-key",
                    "signature_b64": base64.b64encode(b"FORGED_SIGNATURE_BYTES").decode("ascii"),
                    "created_utc": "2027-01-01T00:00:00Z",
                },
            }
        ),
        encoding="utf-8",
    )
    pk_file = tmp_path / "pub.key"
    pk_file.write_bytes(pk)

    rc, out = _run_cli_verify([str(forged_pack), "--public-key", str(pk_file), "--json"])
    assert rc == 1
    assert out["ok"] is False
    assert out["verified"] is False
    assert out["signature_verified"] is False


def test_wrong_sha384_digest_fails_closed(tmp_path: Path) -> None:
    """Signed PackEnvelopeV2 whose payload is mutated after signing must fail closed with DIGEST_MISMATCH."""
    pqc_envelope = pytest.importorskip("smartscript_depot.verification.pqc_envelope")
    pqc_slh_dsa = pytest.importorskip("smartscript_depot.verification.pqc_slh_dsa")

    pk, sk = pqc_slh_dsa.generate_keypair("slh-dsa-shake-256f")
    original_payload = {"id": "demo.pack", "command": "echo SAFE"}
    envelope = pqc_envelope.sign_pack_envelope(
        original_payload,
        secret_key=sk,
        key_id="k1",
        alg="slh-dsa-shake-256f",
    )
    tampered_payload = {"id": "demo.pack", "command": "echo PWNED"}
    pack_file = tmp_path / "tampered_payload.json"
    pack_file.write_text(
        json.dumps({"payload": tampered_payload, "envelope": envelope.to_dict()}),
        encoding="utf-8",
    )

    res = verify_depot_pack(pack_file, public_key=pk)
    assert res["ok"] is False
    assert res["verified"] is False
    assert res["signature_verified"] is False
    assert res["verdict"] == "DIGEST_MISMATCH"


def test_missing_signature_on_pqc_envelope_fails_closed(tmp_path: Path) -> None:
    """Envelope claiming PQC signing without signature_b64 must fail closed."""
    pack_file = tmp_path / "missing_sig.json"
    pack_file.write_text(
        json.dumps(
            {
                "payload": {"id": "demo.missing_sig"},
                "envelope": {
                    "schema_version": "pack_envelope.v2",
                    "alg": "slh-dsa-sha2-128s",
                    "digest_alg": "sha384",
                    "payload_digest": "ab" * 48,
                    "key_id": "k1",
                },
            }
        ),
        encoding="utf-8",
    )

    res = verify_depot_pack(pack_file)
    assert res["ok"] is False
    assert res["verified"] is False
    assert res["signature_verified"] is False
    if _HAS_PQC_DEPOT:
        assert res["verdict"] == "MISSING_SIGNATURE"
    else:
        assert res["verdict"] in {"MISSING_SIGNATURE", "PQC_VERIFIER_UNAVAILABLE"}


def test_unsigned_pack_fails_closed_by_default_and_never_verified_with_allow_unsigned(
    tmp_path: Path,
) -> None:
    """Unsigned pack fails closed by default; --allow-unsigned still emits verified=False, signature_verified=False."""
    unsigned_pack = tmp_path / "unsigned.json"
    unsigned_pack.write_text(
        json.dumps(
            {
                "schema_version": "smartscript.v2",
                "id": "demo.unsigned",
                "name": "Demo Unsigned",
                "version": "1.0.0",
                "steps": [{"id": "s1", "kind": "det", "ref": "depot://test/s1", "depends_on": []}],
            }
        ),
        encoding="utf-8",
    )

    rc_default, out_default = _run_cli_verify([str(unsigned_pack), "--json"])
    assert rc_default == 1
    assert out_default["ok"] is False
    assert out_default["verified"] is False
    assert out_default["signature_verified"] is False
    assert out_default["verdict"] == "UNSIGNED"

    rc_preview, out_preview = _run_cli_verify([str(unsigned_pack), "--allow-unsigned", "--json"])
    assert rc_preview == 0
    assert out_preview["ok"] is True
    assert out_preview["verified"] is False
    assert out_preview["signature_verified"] is False

    # Tampered pack MUST still fail closed even when --allow-unsigned is passed.
    tampered = tmp_path / "tampered_with_allow.json"
    tampered.write_text(
        json.dumps(
            {
                "alg": "SLH-DSA-SHA2-128s",
                "sig_b64": "QUFBQQ==",
                "sha384": "00" * 48,
                "command": "echo TAMPERED",
            }
        ),
        encoding="utf-8",
    )
    rc_tampered, out_tampered = _run_cli_verify([str(tampered), "--allow-unsigned", "--json"])
    assert rc_tampered == 1
    assert out_tampered["ok"] is False
    assert out_tampered["verified"] is False
    assert out_tampered["signature_verified"] is False


def test_malformed_json_fails_closed(tmp_path: Path) -> None:
    """Malformed JSON file must exit 1 with ok/verified/signature_verified all False."""
    broken = tmp_path / "broken.json"
    broken.write_text("{not valid json", encoding="utf-8")

    rc, out = _run_cli_verify([str(broken), "--json"])
    assert rc == 1
    assert out["ok"] is False
    assert out["verified"] is False
    assert out["signature_verified"] is False
    assert out["verdict"] == "INVALID_JSON"


def test_valid_slh_dsa_pack_envelope_v2_verifies_cleanly(tmp_path: Path) -> None:
    """Valid SLH-DSA signed PackEnvelopeV2 verifies with EXIT=0, ok=True, verified=True, signature_verified=True."""
    pqc_envelope = pytest.importorskip("smartscript_depot.verification.pqc_envelope")
    pqc_slh_dsa = pytest.importorskip("smartscript_depot.verification.pqc_slh_dsa")

    pk, sk = pqc_slh_dsa.generate_keypair("slh-dsa-shake-256f")
    pack_payload = {
        "schema_version": "smartscript.v2",
        "id": "demo.signed.valid",
        "name": "Demo Signed Valid",
        "version": "1.0.0",
        "steps": [{"id": "s1", "kind": "det", "ref": "depot://test/s1", "depends_on": []}],
    }
    envelope = pqc_envelope.sign_pack_envelope(
        pack_payload,
        secret_key=sk,
        key_id="release-key-1",
        alg="slh-dsa-shake-256f",
    )
    signed_pack = tmp_path / "valid_signed_pack.json"
    signed_pack.write_text(
        json.dumps(
            {
                "payload": pack_payload,
                "envelope": envelope.to_dict(),
                "public_key_b64": base64.b64encode(pk).decode("ascii"),
            }
        ),
        encoding="utf-8",
    )

    rc, out = _run_cli_verify([str(signed_pack), "--json"])
    assert rc == 0
    assert out["ok"] is True
    assert out["verified"] is True
    assert out["signature_verified"] is True
    assert out["verdict"] == "VERIFIED"

    human_lines = depot_cmd._format_human_verify(out)
    assert any(line.startswith("signature_verified:") for line in human_lines)
