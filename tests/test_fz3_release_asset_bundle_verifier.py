"""Tests for release asset bundle verifier (Issue #9071 / Epic #9065)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.security.cnsa2_digest import SHA384SUMS_FILENAME, hash_bytes
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    KeyPair,
    generate_keypair,
    sign_envelope,
)
from fractalpus.upgrade_cells.pqc_release_verifier import (
    verify_cross_repo_release_asset_bundle,
)
from fractalpus.upgrade_cells.release_asset_bundle_verifier import (
    DEFAULT_SBOM_FILENAME,
    DEFAULT_SIGNATURE_BUNDLE_FILENAME,
    REASON_BUNDLE_DIGEST_MISMATCH,
    REASON_MALFORMED_SBOM,
    REASON_MISSING_SBOM,
    REASON_MISSING_SIGNATURE_BUNDLE,
    REASON_PATH_TRAVERSAL,
    REASON_SBOM_COMPONENT_MISSING,
    REASON_SBOM_HASH_MISMATCH,
    REASON_SBOM_SPEC_VERSION_INVALID,
    REASON_SHA384_MISMATCH,
    REASON_SIGNATURE_VERIFICATION_FAILED,
    REASON_UNCATALOGUED_ASSET,
    ReleaseAssetBundleInput,
    ReleaseBundleVerificationReceipt,
    compute_bundle_digest_sha384,
    verify_release_asset_bundle,
)

WHEEL_NAME = "demo_pkg-1.2.3-py3-none-any.whl"
SDIST_NAME = "demo_pkg-1.2.3.tar.gz"
WHEEL_BYTES = b"PK\x03\x04demo-wheel-payload-bytes"
SDIST_BYTES = b"\x1f\x8b\x08demo-sdist-payload-bytes"


@pytest.fixture(scope="module")
def pqc_keypair() -> KeyPair:
    return generate_keypair(
        DEFAULT_PQC_ALG,
        sk_seed=b"\x11" * 32,
        sk_prf=b"\x22" * 32,
        pk_seed=b"\x33" * 32,
    )


def _build_sbom_doc(
    asset_digests: dict[str, str],
    *,
    spec_version: str = "1.5",
) -> dict[str, Any]:
    components = [
        {
            "type": "library",
            "name": name,
            "version": "1.2.3",
            "purl": f"pkg:pypi/demo-pkg@1.2.3?file={name}",
            "hashes": [{"alg": "SHA-384", "content": digest}],
        }
        for name, digest in sorted(asset_digests.items())
    ]
    return {
        "bomFormat": "CycloneDX",
        "specVersion": spec_version,
        "version": 1,
        "components": components,
    }


def _write_coherent_bundle(
    bundle_dir: Path,
    keypair: KeyPair,
    *,
    combined_signature: bool = True,
    payload_type: str | None = None,
    spec_version: str = "1.5",
    repo_name: str = "example-org/demo-pkg",
    release_tag: str = "v1.2.3",
) -> tuple[Path, dict[str, str], bytes, bytes]:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = bundle_dir / WHEEL_NAME
    sdist_path = bundle_dir / SDIST_NAME
    wheel_path.write_bytes(WHEEL_BYTES)
    sdist_path.write_bytes(SDIST_BYTES)

    asset_digests = {
        WHEEL_NAME: hash_bytes(WHEEL_BYTES, alg="sha384"),
        SDIST_NAME: hash_bytes(SDIST_BYTES, alg="sha384"),
    }

    manifest_lines = [
        f"{digest}  {name}" for name, digest in sorted(asset_digests.items())
    ]
    manifest_bytes = ("\n".join(manifest_lines) + "\n").encode("utf-8")
    manifest_path = bundle_dir / SHA384SUMS_FILENAME
    manifest_path.write_bytes(manifest_bytes)

    sbom_doc = _build_sbom_doc(asset_digests, spec_version=spec_version)
    sbom_bytes = json.dumps(sbom_doc, indent=2, sort_keys=True).encode("utf-8")
    sbom_path = bundle_dir / DEFAULT_SBOM_FILENAME
    sbom_path.write_bytes(sbom_bytes)

    bundle_digest = compute_bundle_digest_sha384(manifest_bytes, sbom_bytes)
    signing_payload = (
        bundle_digest.encode("ascii")
        if payload_type == "bundle_digest"
        else manifest_bytes
    )
    envelope = sign_envelope(signing_payload, keypair, deterministic=True)

    sig_path = bundle_dir / DEFAULT_SIGNATURE_BUNDLE_FILENAME
    if combined_signature:
        sig_doc: dict[str, Any] = {
            "manifest_sha384": hash_bytes(manifest_bytes, alg="sha384"),
            "sbom_sha384": hash_bytes(sbom_bytes, alg="sha384"),
            "bundle_digest_sha384": bundle_digest,
            "envelope": envelope.to_dict(),
        }
        if payload_type is not None:
            sig_doc["payload_type"] = payload_type
    else:
        sig_doc = envelope.to_dict()
    sig_path.write_text(json.dumps(sig_doc, indent=2, sort_keys=True), encoding="utf-8")

    return bundle_dir, asset_digests, manifest_bytes, sbom_bytes


def _make_bundle_input(
    bundle_dir: Path,
    keypair: KeyPair,
    *,
    expected_assets: tuple[str, ...] | None = None,
    repo_name: str | None = "example-org/demo-pkg",
    release_tag: str | None = "v1.2.3",
) -> ReleaseAssetBundleInput:
    return ReleaseAssetBundleInput(
        bundle_dir=bundle_dir,
        public_key=keypair.public_key,
        manifest_path=bundle_dir / SHA384SUMS_FILENAME,
        sbom_path=bundle_dir / DEFAULT_SBOM_FILENAME,
        signature_bundle_path=bundle_dir / DEFAULT_SIGNATURE_BUNDLE_FILENAME,
        expected_assets=expected_assets,
        pqc_strict=True,
        repo_name=repo_name,
        release_tag=release_tag,
    )


def test_coherent_multi_asset_release_bundle_passes(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    bundle_dir, _, manifest_bytes, sbom_bytes = _write_coherent_bundle(
        tmp_path / "bundle", pqc_keypair, combined_signature=True
    )
    bundle_input = _make_bundle_input(
        bundle_dir, pqc_keypair, expected_assets=(WHEEL_NAME, SDIST_NAME)
    )

    receipt = verify_release_asset_bundle(bundle_input)

    assert isinstance(receipt, ReleaseBundleVerificationReceipt)
    assert receipt.verified is True
    assert bool(receipt) is True
    assert receipt.reason_codes == ()
    assert set(receipt.verified_assets) == {WHEEL_NAME, SDIST_NAME}
    assert receipt.sbom_spec_version == "1.5"
    assert receipt.bundle_digest_sha384 is not None
    assert bytes.fromhex(receipt.bundle_digest_sha384)
    assert receipt.bundle_digest_sha384 == compute_bundle_digest_sha384(
        manifest_bytes, sbom_bytes
    )
    assert receipt.checked_at_utc.endswith("+00:00") or receipt.checked_at_utc.endswith(
        "Z"
    )
    assert receipt.signature_alg == DEFAULT_PQC_ALG
    assert receipt.repo_name == "example-org/demo-pkg"
    assert receipt.release_tag == "v1.2.3"

    as_dict = receipt.to_dict()
    assert as_dict["verified"] is True
    assert as_dict["reason_codes"] == []
    assert as_dict["sbom_spec_version"] == "1.5"
    assert as_dict["bundle_digest_sha384"] == receipt.bundle_digest_sha384
    assert as_dict["repo_name"] == "example-org/demo-pkg"
    assert as_dict["release_tag"] == "v1.2.3"

    input_dict = bundle_input.to_dict()
    assert input_dict["public_key_len"] == len(pqc_keypair.public_key)
    assert "public_key" not in input_dict


def test_direct_signature_envelope_v2_bundle_passes(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    bundle_dir, _, _, _ = _write_coherent_bundle(
        tmp_path / "bundle_direct", pqc_keypair, combined_signature=False
    )

    receipt = verify_release_asset_bundle(
        bundle_dir,
        public_key=pqc_keypair.public_key,
    )

    assert receipt.verified is True
    assert receipt.reason_codes == ()
    assert receipt.sbom_spec_version == "1.5"


def test_tampered_wheel_fails_sha384_mismatch(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    bundle_dir, _, _, _ = _write_coherent_bundle(tmp_path / "bundle", pqc_keypair)
    wheel_path = bundle_dir / WHEEL_NAME
    tampered = bytearray(wheel_path.read_bytes())
    tampered[-1] ^= 0x01
    wheel_path.write_bytes(bytes(tampered))

    receipt = verify_release_asset_bundle(_make_bundle_input(bundle_dir, pqc_keypair))

    assert receipt.verified is False
    assert REASON_SHA384_MISMATCH in receipt.reason_codes


def test_missing_sbom_component_fails_closed(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    bundle_dir, asset_digests, manifest_bytes, _ = _write_coherent_bundle(
        tmp_path / "bundle", pqc_keypair
    )
    partial_sbom = _build_sbom_doc({WHEEL_NAME: asset_digests[WHEEL_NAME]})
    sbom_bytes = json.dumps(partial_sbom, indent=2, sort_keys=True).encode("utf-8")
    (bundle_dir / DEFAULT_SBOM_FILENAME).write_bytes(sbom_bytes)

    sig_path = bundle_dir / DEFAULT_SIGNATURE_BUNDLE_FILENAME
    sig_doc = json.loads(sig_path.read_text(encoding="utf-8"))
    sig_doc["sbom_sha384"] = hash_bytes(sbom_bytes, alg="sha384")
    sig_doc["bundle_digest_sha384"] = compute_bundle_digest_sha384(
        manifest_bytes, sbom_bytes
    )
    sig_path.write_text(json.dumps(sig_doc, indent=2, sort_keys=True), encoding="utf-8")

    receipt = verify_release_asset_bundle(_make_bundle_input(bundle_dir, pqc_keypair))

    assert receipt.verified is False
    assert REASON_SBOM_COMPONENT_MISSING in receipt.reason_codes


def test_wrong_sbom_spec_version_fails_closed(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    bundle_dir, _, _, _ = _write_coherent_bundle(
        tmp_path / "bundle", pqc_keypair, spec_version="1.4"
    )

    receipt = verify_release_asset_bundle(_make_bundle_input(bundle_dir, pqc_keypair))

    assert receipt.verified is False
    assert REASON_SBOM_SPEC_VERSION_INVALID in receipt.reason_codes
    assert receipt.sbom_spec_version == "1.4"


def test_malformed_and_missing_sbom_fail_closed(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    malformed_dir, _, _, _ = _write_coherent_bundle(
        tmp_path / "malformed", pqc_keypair
    )
    (malformed_dir / DEFAULT_SBOM_FILENAME).write_text("{not-json", encoding="utf-8")
    malformed_receipt = verify_release_asset_bundle(
        _make_bundle_input(malformed_dir, pqc_keypair)
    )
    assert malformed_receipt.verified is False
    assert REASON_MALFORMED_SBOM in malformed_receipt.reason_codes

    missing_dir, _, _, _ = _write_coherent_bundle(tmp_path / "missing", pqc_keypair)
    (missing_dir / DEFAULT_SBOM_FILENAME).unlink()
    missing_receipt = verify_release_asset_bundle(
        _make_bundle_input(missing_dir, pqc_keypair)
    )
    assert missing_receipt.verified is False
    assert REASON_MISSING_SBOM in missing_receipt.reason_codes


def test_sbom_component_hash_mismatch_fails_closed(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    bundle_dir, asset_digests, manifest_bytes, _ = _write_coherent_bundle(
        tmp_path / "bundle", pqc_keypair
    )
    bad_digests = dict(asset_digests)
    orig = bad_digests[WHEEL_NAME]
    bad_digests[WHEEL_NAME] = ("0" if orig[0] != "0" else "1") + orig[1:]
    bad_sbom = _build_sbom_doc(bad_digests)
    sbom_bytes = json.dumps(bad_sbom, indent=2, sort_keys=True).encode("utf-8")
    (bundle_dir / DEFAULT_SBOM_FILENAME).write_bytes(sbom_bytes)

    sig_path = bundle_dir / DEFAULT_SIGNATURE_BUNDLE_FILENAME
    sig_doc = json.loads(sig_path.read_text(encoding="utf-8"))
    sig_doc["sbom_sha384"] = hash_bytes(sbom_bytes, alg="sha384")
    sig_doc["bundle_digest_sha384"] = compute_bundle_digest_sha384(
        manifest_bytes, sbom_bytes
    )
    sig_path.write_text(json.dumps(sig_doc, indent=2, sort_keys=True), encoding="utf-8")

    receipt = verify_release_asset_bundle(_make_bundle_input(bundle_dir, pqc_keypair))

    assert receipt.verified is False
    assert REASON_SBOM_HASH_MISMATCH in receipt.reason_codes


def test_signature_bundle_adversarial_cases_fail_closed(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    # 1. Tampered signature bytes
    bad_sig_dir, _, _, _ = _write_coherent_bundle(tmp_path / "bad_sig", pqc_keypair)
    sig_path = bad_sig_dir / DEFAULT_SIGNATURE_BUNDLE_FILENAME
    sig_doc = json.loads(sig_path.read_text(encoding="utf-8"))
    raw_sig = bytearray(base64.b64decode(sig_doc["envelope"]["signature_b64"]))
    raw_sig[0] ^= 0xFF
    sig_doc["envelope"]["signature_b64"] = base64.b64encode(bytes(raw_sig)).decode(
        "ascii"
    )
    sig_path.write_text(json.dumps(sig_doc, indent=2, sort_keys=True), encoding="utf-8")
    bad_sig_receipt = verify_release_asset_bundle(
        _make_bundle_input(bad_sig_dir, pqc_keypair)
    )
    assert bad_sig_receipt.verified is False
    assert REASON_SIGNATURE_VERIFICATION_FAILED in bad_sig_receipt.reason_codes

    # 2. Tampered sbom_sha384 digest binding
    bad_digest_dir, _, _, _ = _write_coherent_bundle(
        tmp_path / "bad_digest", pqc_keypair
    )
    digest_sig_path = bad_digest_dir / DEFAULT_SIGNATURE_BUNDLE_FILENAME
    digest_sig_doc = json.loads(digest_sig_path.read_text(encoding="utf-8"))
    digest_sig_doc["sbom_sha384"] = "f" * 96
    digest_sig_path.write_text(
        json.dumps(digest_sig_doc, indent=2, sort_keys=True), encoding="utf-8"
    )
    bad_digest_receipt = verify_release_asset_bundle(
        _make_bundle_input(bad_digest_dir, pqc_keypair)
    )
    assert bad_digest_receipt.verified is False
    assert REASON_BUNDLE_DIGEST_MISMATCH in bad_digest_receipt.reason_codes

    # 3. Missing signature bundle
    missing_sig_dir, _, _, _ = _write_coherent_bundle(
        tmp_path / "missing_sig", pqc_keypair
    )
    (missing_sig_dir / DEFAULT_SIGNATURE_BUNDLE_FILENAME).unlink()
    missing_sig_receipt = verify_release_asset_bundle(
        _make_bundle_input(missing_sig_dir, pqc_keypair)
    )
    assert missing_sig_receipt.verified is False
    assert REASON_MISSING_SIGNATURE_BUNDLE in missing_sig_receipt.reason_codes


def test_path_traversal_in_manifest_fails_closed(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    bundle_dir, asset_digests, _, sbom_bytes = _write_coherent_bundle(
        tmp_path / "bundle", pqc_keypair
    )
    escaped_file = tmp_path / "escape.whl"
    escaped_file.write_bytes(b"outside-bundle")
    traversal_name = "../escape.whl"
    manifest_lines = [
        f"{hash_bytes(b'outside-bundle', alg='sha384')}  {traversal_name}",
        *[f"{digest}  {name}" for name, digest in sorted(asset_digests.items())],
    ]
    manifest_bytes = ("\n".join(manifest_lines) + "\n").encode("utf-8")
    (bundle_dir / SHA384SUMS_FILENAME).write_bytes(manifest_bytes)

    envelope = sign_envelope(manifest_bytes, pqc_keypair, deterministic=True)
    sig_doc = {
        "manifest_sha384": hash_bytes(manifest_bytes, alg="sha384"),
        "sbom_sha384": hash_bytes(sbom_bytes, alg="sha384"),
        "bundle_digest_sha384": compute_bundle_digest_sha384(
            manifest_bytes, sbom_bytes
        ),
        "envelope": envelope.to_dict(),
    }
    (bundle_dir / DEFAULT_SIGNATURE_BUNDLE_FILENAME).write_text(
        json.dumps(sig_doc, indent=2, sort_keys=True), encoding="utf-8"
    )

    receipt = verify_release_asset_bundle(_make_bundle_input(bundle_dir, pqc_keypair))

    assert receipt.verified is False
    assert REASON_PATH_TRAVERSAL in receipt.reason_codes


def test_uncatalogued_asset_fails_closed(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    bundle_dir, _, _, _ = _write_coherent_bundle(tmp_path / "bundle", pqc_keypair)
    (bundle_dir / "rogue_extra-0.0.1-py3-none-any.whl").write_bytes(b"sneaky-asset")

    receipt = verify_release_asset_bundle(_make_bundle_input(bundle_dir, pqc_keypair))

    assert receipt.verified is False
    assert REASON_UNCATALOGUED_ASSET in receipt.reason_codes


def test_verify_cross_repo_release_asset_bundle_integration(
    tmp_path: Path, pqc_keypair: KeyPair
) -> None:
    bundle_dir, _, _, _ = _write_coherent_bundle(
        tmp_path / "cross_repo_bundle",
        pqc_keypair,
        combined_signature=True,
        payload_type="bundle_digest",
    )

    receipt = verify_cross_repo_release_asset_bundle(
        bundle_dir,
        public_key=pqc_keypair.public_key,
        expected_assets=(WHEEL_NAME, SDIST_NAME),
        pqc_strict=True,
        repo_name="example-org/demo-pkg",
        release_tag="v1.2.3",
    )

    assert receipt.verified is True
    assert receipt.reason_codes == ()
    assert set(receipt.verified_assets) == {WHEEL_NAME, SDIST_NAME}
    assert receipt.sbom_spec_version == "1.5"
    assert receipt.repo_name == "example-org/demo-pkg"
    assert receipt.release_tag == "v1.2.3"
