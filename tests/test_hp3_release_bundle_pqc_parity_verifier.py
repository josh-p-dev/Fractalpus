"""Tests for HP-3 (#9350): wheel/sdist & SHA-384 manifest parity verifier."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from fractalpus.security.cnsa2_digest import SHA384SUMS_FILENAME, hash_bytes
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    generate_keypair,
    sign_envelope,
)
from fractalpus.upgrade_cells.release_asset_bundle_verifier import (
    DEFAULT_SBOM_FILENAME,
    DEFAULT_SIGNATURE_BUNDLE_FILENAME,
    SUPPORTED_SBOM_FORMAT,
    SUPPORTED_SBOM_SPEC_VERSION,
    compute_bundle_digest_sha384,
    verify_release_asset_bundle_with_wheel_sdist_parity,
)
from fractalpus.upgrade_cells.release_bundle_pqc_parity_verifier import (
    REASON_MALFORMED_MANIFEST,
    REASON_MISSING_MANIFEST,
    REASON_MISSING_SDIST,
    REASON_MISSING_WHEEL,
    REASON_PATH_TRAVERSAL,
    REASON_SHA384_MISMATCH,
    REASON_UNCATALOGUED_ASSET,
    ReleaseBundlePqcParityInput,
    verify_parity_receipt_integrity,
    verify_release_bundle_pqc_parity,
)


def _write_sha384_manifest(bundle_dir: Path, entries: dict[str, str]) -> Path:
    manifest_path = bundle_dir / SHA384SUMS_FILENAME
    lines = [f"{digest}  {name}\n" for name, digest in sorted(entries.items())]
    manifest_path.write_text("".join(lines), encoding="utf-8", newline="\n")
    return manifest_path


def _create_complete_wheel_sdist_bundle(bundle_dir: Path) -> tuple[Path, Path, Path]:
    wheel_path = bundle_dir / "fractalpus-1.0.0-py3-none-any.whl"
    sdist_path = bundle_dir / "fractalpus-1.0.0.tar.gz"
    wheel_bytes = b"wheel-binary-content"
    sdist_bytes = b"sdist-tar-content"
    wheel_path.write_bytes(wheel_bytes)
    sdist_path.write_bytes(sdist_bytes)
    manifest_path = _write_sha384_manifest(
        bundle_dir,
        {
            wheel_path.name: hash_bytes(wheel_bytes, alg="sha384"),
            sdist_path.name: hash_bytes(sdist_bytes, alg="sha384"),
        },
    )
    return wheel_path, sdist_path, manifest_path


def test_clean_wheel_sdist_manifest_parity_verified(tmp_path: Path) -> None:
    _create_complete_wheel_sdist_bundle(tmp_path)

    receipt = verify_release_bundle_pqc_parity(
        ReleaseBundlePqcParityInput(
            bundle_dir=tmp_path,
            repo_name="josh-p-dev/Fractalpus",
            release_tag="v1.0.0",
        )
    )

    assert receipt.verified is True
    assert bool(receipt) is True
    assert receipt.reason_codes == ()
    assert receipt.wheel_assets == ("fractalpus-1.0.0-py3-none-any.whl",)
    assert receipt.sdist_assets == ("fractalpus-1.0.0.tar.gz",)
    assert len(receipt.verified_assets) == 2
    assert receipt.manifest_sha384 is not None
    assert len(receipt.manifest_sha384) == 96
    assert receipt.full_bundle_verified is None
    assert verify_parity_receipt_integrity(receipt) is True
    assert verify_parity_receipt_integrity(receipt.to_dict()) is True


def test_full_bundle_parity_with_sbom_and_pqc_signature(tmp_path: Path) -> None:
    wheel_path, sdist_path, manifest_path = _create_complete_wheel_sdist_bundle(tmp_path)
    manifest_bytes = manifest_path.read_bytes()

    sbom_doc = {
        "bomFormat": SUPPORTED_SBOM_FORMAT,
        "specVersion": SUPPORTED_SBOM_SPEC_VERSION,
        "components": [
            {
                "name": wheel_path.name,
                "hashes": [
                    {"alg": "SHA-384", "content": hash_bytes(wheel_path.read_bytes(), alg="sha384")}
                ],
            },
            {
                "name": sdist_path.name,
                "hashes": [
                    {"alg": "SHA-384", "content": hash_bytes(sdist_path.read_bytes(), alg="sha384")}
                ],
            },
        ],
    }
    sbom_path = tmp_path / DEFAULT_SBOM_FILENAME
    sbom_bytes = json.dumps(sbom_doc).encode("utf-8")
    sbom_path.write_bytes(sbom_bytes)

    keypair = generate_keypair(
        DEFAULT_PQC_ALG,
        sk_seed=b"\x11" * 32,
        sk_prf=b"\x22" * 32,
        pk_seed=b"\x33" * 32,
    )
    bundle_digest = compute_bundle_digest_sha384(manifest_bytes, sbom_bytes)
    envelope = sign_envelope(manifest_bytes, keypair, alg=DEFAULT_PQC_ALG)
    sig_doc = {
        "envelope": envelope.to_dict(),
        "manifest_sha384": hash_bytes(manifest_bytes, alg="sha384"),
        "sbom_sha384": hash_bytes(sbom_bytes, alg="sha384"),
        "bundle_digest_sha384": bundle_digest,
    }
    sig_path = tmp_path / DEFAULT_SIGNATURE_BUNDLE_FILENAME
    sig_path.write_text(json.dumps(sig_doc), encoding="utf-8")

    receipt = verify_release_bundle_pqc_parity(
        tmp_path,
        public_key=keypair.public_key,
        sbom_path=sbom_path,
        signature_bundle_path=sig_path,
    )

    assert receipt.verified is True
    assert receipt.full_bundle_verified is True
    assert receipt.full_bundle_reason_codes == ()
    assert receipt.full_bundle_digest_sha384 == bundle_digest
    assert verify_parity_receipt_integrity(receipt) is True


def test_missing_wheel_fails_closed(tmp_path: Path) -> None:
    sdist_path = tmp_path / "fractalpus-1.0.0.tar.gz"
    sdist_bytes = b"only-sdist"
    sdist_path.write_bytes(sdist_bytes)
    _write_sha384_manifest(tmp_path, {sdist_path.name: hash_bytes(sdist_bytes, alg="sha384")})

    receipt = verify_release_bundle_pqc_parity(tmp_path)

    assert receipt.verified is False
    assert REASON_MISSING_WHEEL in receipt.reason_codes
    assert verify_parity_receipt_integrity(receipt) is True


def test_missing_sdist_fails_closed(tmp_path: Path) -> None:
    wheel_path = tmp_path / "fractalpus-1.0.0-py3-none-any.whl"
    wheel_bytes = b"only-wheel"
    wheel_path.write_bytes(wheel_bytes)
    _write_sha384_manifest(tmp_path, {wheel_path.name: hash_bytes(wheel_bytes, alg="sha384")})

    receipt = verify_release_bundle_pqc_parity(tmp_path)

    assert receipt.verified is False
    assert REASON_MISSING_SDIST in receipt.reason_codes


def test_missing_manifest_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "fractalpus-1.0.0-py3-none-any.whl").write_bytes(b"whl")
    (tmp_path / "fractalpus-1.0.0.tar.gz").write_bytes(b"sdist")

    receipt = verify_release_bundle_pqc_parity(tmp_path)

    assert receipt.verified is False
    assert REASON_MISSING_MANIFEST in receipt.reason_codes


def test_malformed_manifest_fails_closed(tmp_path: Path) -> None:
    manifest_path = tmp_path / SHA384SUMS_FILENAME
    manifest_path.write_text("not-a-valid-checksum-line\n", encoding="utf-8")

    receipt = verify_release_bundle_pqc_parity(tmp_path)

    assert receipt.verified is False
    assert REASON_MALFORMED_MANIFEST in receipt.reason_codes


def test_sha384_mismatch_fails_closed(tmp_path: Path) -> None:
    wheel_path, _sdist_path, _manifest_path = _create_complete_wheel_sdist_bundle(tmp_path)
    wheel_path.write_bytes(b"tampered-wheel-bytes")

    receipt = verify_release_bundle_pqc_parity(tmp_path)

    assert receipt.verified is False
    assert REASON_SHA384_MISMATCH in receipt.reason_codes


def test_path_traversal_in_manifest_fails_closed(tmp_path: Path) -> None:
    _create_complete_wheel_sdist_bundle(tmp_path)
    manifest_path = tmp_path / SHA384SUMS_FILENAME
    manifest_path.write_text(
        manifest_path.read_text(encoding="utf-8")
        + f"{'a' * 96}  ../escape.whl\n",
        encoding="utf-8",
    )

    receipt = verify_release_bundle_pqc_parity(tmp_path)

    assert receipt.verified is False
    assert REASON_PATH_TRAVERSAL in receipt.reason_codes


def test_uncatalogued_release_asset_fails_closed(tmp_path: Path) -> None:
    _create_complete_wheel_sdist_bundle(tmp_path)
    (tmp_path / "extra-sneaky-1.0.0.whl").write_bytes(b"extra")

    receipt = verify_release_bundle_pqc_parity(tmp_path)

    assert receipt.verified is False
    assert REASON_UNCATALOGUED_ASSET in receipt.reason_codes


def test_tampered_parity_receipt_detected(tmp_path: Path) -> None:
    _create_complete_wheel_sdist_bundle(tmp_path)
    receipt = verify_release_bundle_pqc_parity(tmp_path)
    assert verify_parity_receipt_integrity(receipt) is True

    tampered = replace(receipt, release_tag="v9.9.9")
    assert verify_parity_receipt_integrity(tampered) is False

    tampered_dict = receipt.to_dict()
    tampered_dict["verified"] = False
    assert verify_parity_receipt_integrity(tampered_dict) is False


def test_live_entrypoint_via_release_asset_bundle_verifier(tmp_path: Path) -> None:
    _create_complete_wheel_sdist_bundle(tmp_path)

    receipt = verify_release_asset_bundle_with_wheel_sdist_parity(
        tmp_path,
        release_tag="v1.0.0",
    )

    assert receipt.verified is True
    assert verify_parity_receipt_integrity(receipt) is True
