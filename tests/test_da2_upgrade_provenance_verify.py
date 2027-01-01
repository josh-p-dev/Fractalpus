"""Tests for DA-2 #8460: fail-closed attestation, SBOM, and cosign provenance verifier."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.upgrade_cells.activation_receipt import (
    PLUGIN_RECEIPT_NAME,
    REPO_RECEIPT_REL_PATH,
    build_activation_receipt,
    compute_receipt_digest,
    verify_activation_receipt,
    write_activation_receipts,
)
from fractalpus.upgrade_cells.provenance_verifier import (
    SIGSTORE_BUNDLE_MEDIA_PREFIX,
    ProvenanceVerificationError,
    verify_release_bundle,
)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _write_cyclonedx_sbom(
    path: Path,
    *,
    artifact_name: str,
    artifact_sha256: str,
) -> str:
    payload = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "components": [
            {
                "type": "library",
                "name": artifact_name,
                "hashes": [{"alg": "SHA-256", "content": artifact_sha256}],
            }
        ],
    }
    raw = json.dumps(payload, indent=2).encode("utf-8")
    path.write_bytes(raw)
    return _sha256_hex(raw)


def _write_sigstore_bundle(
    path: Path,
    *,
    artifact_name: str,
    artifact_sha256: str,
    repository: str = "https://github.com/josh-p-dev/Fractalpus",
) -> None:
    statement = {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [
            {
                "name": artifact_name,
                "digest": {"sha256": artifact_sha256},
            }
        ],
        "predicateType": "https://slsa.dev/provenance/v1",
        "predicate": {
            "buildDefinition": {
                "externalParameters": {
                    "workflow": {
                        "repository": repository,
                    }
                }
            }
        },
    }
    payload_b64 = base64.b64encode(json.dumps(statement).encode("utf-8")).decode("ascii")
    bundle = {
        "mediaType": f"{SIGSTORE_BUNDLE_MEDIA_PREFIX}.v0.3+json",
        "verificationMaterial": {
            "certificate": {
                "subjectAlternativeName": (
                    f"{repository}/.github/workflows/release.yml@refs/tags/v1.0.0"
                )
            }
        },
        "dsseEnvelope": {
            "payloadType": "application/vnd.in-toto+json",
            "payload": payload_b64,
            "signatures": [],
        },
    }
    path.write_text(json.dumps(bundle, indent=2), encoding="utf-8")


def _base_receipt_kwargs() -> dict[str, Any]:
    return {
        "activated_version": "5.21.57",
        "activated_commit_sha": "abc123def456",
        "python_site_packages": {},
        "plugin_json_version": "5.21.57",
        "native_binary_sha256": "0" * 64,
        "recycled_mcp_pids": [],
        "activated_utc": "2027-01-01T12:00:00Z",
    }


def test_one_byte_tamper_rejects_and_aborts_activation_write(tmp_path: Path) -> None:
    artifact = tmp_path / "fractalpus-5.21.57-py3-none-any.whl"
    good_bytes = b"PK\x03\x04valid-release-wheel-bytes"
    expected_sha = _sha256_hex(good_bytes)
    artifact.write_bytes(b"PK\x03\x04valid-release-wheel-byteS")  # 1-byte tamper

    res = verify_release_bundle(
        artifact,
        expected_sha256=expected_sha,
        which_fn=lambda _name: None,
    )
    assert res["ok"] is False
    assert res["reason"] == "digest_mismatch"
    assert res["verification_tier"] == "rejected"

    receipt = build_activation_receipt(**_base_receipt_kwargs())
    repo_root = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    with pytest.raises(ProvenanceVerificationError) as exc_info:
        write_activation_receipts(
            receipt,
            repo_root=repo_root,
            plugins_dir=plugins_dir,
            release_bundle={
                "artifact_path": artifact,
                "expected_sha256": expected_sha,
                "which_fn": lambda _name: None,
            },
        )
    assert exc_info.value.result["reason"] == "digest_mismatch"
    assert not (repo_root / REPO_RECEIPT_REL_PATH).exists()
    assert not (plugins_dir / "fractalpus" / PLUGIN_RECEIPT_NAME).exists()


def test_offline_honesty_records_digest_and_sbom_verified(tmp_path: Path) -> None:
    artifact = tmp_path / "fractalpus-5.21.57-py3-none-any.whl"
    data = b"offline-wheel-payload"
    artifact.write_bytes(data)
    art_sha = _sha256_hex(data)

    sbom = tmp_path / "sbom.cdx.json"
    sbom_sha = _write_cyclonedx_sbom(sbom, artifact_name=artifact.name, artifact_sha256=art_sha)

    res = verify_release_bundle(
        artifact,
        expected_sha256=art_sha,
        sbom_path=sbom,
        expected_sbom_sha256=sbom_sha,
        which_fn=lambda _name: None,
    )
    assert res["ok"] is True
    assert res["reason"] == "verified"
    assert res["verification_tier"] == "digest_and_sbom_verified"
    assert res["cli_used"] == "none"
    assert res["sbom_sha256"] == sbom_sha
    assert res["artifact_sha256"] == art_sha

    receipt = build_activation_receipt(**_base_receipt_kwargs(), provenance_result=res)
    assert receipt["verification_tier"] == "digest_and_sbom_verified"
    assert receipt["sbom_sha256"] == sbom_sha
    assert receipt["provenance_cli_used"] == "none"
    assert verify_activation_receipt(receipt)["ok"] is True


def test_mocked_cosign_pass_and_fail_closed(tmp_path: Path) -> None:
    artifact = tmp_path / "fractalpus-5.21.57-py3-none-any.whl"
    data = b"cosign-wheel-payload"
    artifact.write_bytes(data)
    art_sha = _sha256_hex(data)
    bundle = tmp_path / "artifact.sigstore.json"
    _write_sigstore_bundle(bundle, artifact_name=artifact.name, artifact_sha256=art_sha)

    def _which(name: str) -> str | None:
        return "/usr/bin/cosign" if name == "cosign" else None

    ok_res = verify_release_bundle(
        artifact,
        expected_sha256=art_sha,
        sigstore_bundle_path=bundle,
        expected_repo="josh-p-dev/Fractalpus",
        which_fn=_which,
        runner=lambda _cmd, timeout=30.0: SimpleNamespace(returncode=0, stdout="Verified OK", stderr=""),
    )
    assert ok_res["ok"] is True
    assert ok_res["verification_tier"] == "sigstore_verified"
    assert ok_res["cli_used"] == "cosign"

    fail_res = verify_release_bundle(
        artifact,
        expected_sha256=art_sha,
        sigstore_bundle_path=bundle,
        expected_repo="josh-p-dev/Fractalpus",
        which_fn=_which,
        runner=lambda _cmd, timeout=30.0: SimpleNamespace(returncode=1, stdout="", stderr="bad signature"),
    )
    assert fail_res["ok"] is False
    assert fail_res["reason"] == "cosign_verification_failed"
    assert fail_res["verification_tier"] == "rejected"


def test_mocked_gh_attestation_pass_and_fail_closed(tmp_path: Path) -> None:
    artifact = tmp_path / "fractalpus-5.21.57-py3-none-any.whl"
    data = b"gh-wheel-payload"
    artifact.write_bytes(data)
    art_sha = _sha256_hex(data)

    def _which(name: str) -> str | None:
        return "/usr/bin/gh" if name == "gh" else None

    ok_res = verify_release_bundle(
        artifact,
        expected_sha256=art_sha,
        expected_repo="josh-p-dev/Fractalpus",
        which_fn=_which,
        runner=lambda _cmd, timeout=30.0: SimpleNamespace(returncode=0, stdout="ok", stderr=""),
    )
    assert ok_res["ok"] is True
    assert ok_res["verification_tier"] == "gh_attestation_verified"
    assert ok_res["cli_used"] == "gh"

    fail_res = verify_release_bundle(
        artifact,
        expected_sha256=art_sha,
        expected_repo="josh-p-dev/Fractalpus",
        which_fn=_which,
        runner=lambda _cmd, timeout=30.0: SimpleNamespace(returncode=1, stdout="", stderr="no attestation"),
    )
    assert fail_res["ok"] is False
    assert fail_res["reason"] == "gh_attestation_failed"
    assert fail_res["verification_tier"] == "rejected"


def test_subject_identity_mismatch_rejected(tmp_path: Path) -> None:
    artifact = tmp_path / "fractalpus-5.21.57-py3-none-any.whl"
    data = b"evil-wheel-payload"
    artifact.write_bytes(data)
    art_sha = _sha256_hex(data)
    bundle = tmp_path / "evil.sigstore.json"
    _write_sigstore_bundle(
        bundle,
        artifact_name=artifact.name,
        artifact_sha256=art_sha,
        repository="https://github.com/evil-org/evil-repo",
    )

    res = verify_release_bundle(
        artifact,
        expected_sha256=art_sha,
        sigstore_bundle_path=bundle,
        expected_repo="josh-p-dev/Fractalpus",
        which_fn=lambda _name: None,
    )
    assert res["ok"] is False
    assert res["reason"] == "subject_identity_mismatch"
    assert res["verification_tier"] == "rejected"


def test_malformed_sigstore_bundle_rejected(tmp_path: Path) -> None:
    artifact = tmp_path / "fractalpus-5.21.57-py3-none-any.whl"
    data = b"wheel-payload"
    artifact.write_bytes(data)
    art_sha = _sha256_hex(data)
    bundle = tmp_path / "broken.sigstore.json"
    bundle.write_text("{truncated json", encoding="utf-8")

    res = verify_release_bundle(
        artifact,
        expected_sha256=art_sha,
        sigstore_bundle_path=bundle,
        which_fn=lambda _name: None,
    )
    assert res["ok"] is False
    assert res["reason"] == "sigstore_bundle_malformed"
    assert res["verification_tier"] == "rejected"


def test_tampered_sbom_digest_and_malformed_sbom_rejected(tmp_path: Path) -> None:
    artifact = tmp_path / "fractalpus-5.21.57-py3-none-any.whl"
    data = b"sbom-test-payload"
    artifact.write_bytes(data)
    art_sha = _sha256_hex(data)

    sbom = tmp_path / "sbom.cdx.json"
    real_sbom_sha = _write_cyclonedx_sbom(sbom, artifact_name=artifact.name, artifact_sha256=art_sha)
    bad_sbom_sha = ("f" if real_sbom_sha[0] != "f" else "0") + real_sbom_sha[1:]

    mismatch_res = verify_release_bundle(
        artifact,
        expected_sha256=art_sha,
        sbom_path=sbom,
        expected_sbom_sha256=bad_sbom_sha,
        which_fn=lambda _name: None,
    )
    assert mismatch_res["ok"] is False
    assert mismatch_res["reason"] == "sbom_digest_mismatch"

    malformed = tmp_path / "not_cyclonedx.json"
    malformed.write_text(json.dumps({"hello": "world"}), encoding="utf-8")
    malformed_res = verify_release_bundle(
        artifact,
        expected_sha256=art_sha,
        sbom_path=malformed,
        which_fn=lambda _name: None,
    )
    assert malformed_res["ok"] is False
    assert malformed_res["reason"] == "sbom_malformed"


def test_verify_activation_receipt_rejects_forged_sigstore_tier() -> None:
    receipt = build_activation_receipt(**_base_receipt_kwargs())
    receipt["verification_tier"] = "sigstore_verified"
    receipt["provenance_cli_used"] = "none"
    receipt["receipt_sha256"] = compute_receipt_digest(receipt)

    checked = verify_activation_receipt(receipt)
    assert checked["ok"] is False
    assert any("honesty violation" in err for err in checked["errors"])
