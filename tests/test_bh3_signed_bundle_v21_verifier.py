"""Behavioral tests for smartscript.v2.1 signed bundles and depot_verifier integration."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from fractalpus.depot.depot_verifier import compute_sha256, verify_pack
from fractalpus.depot.signed_bundle_v21 import (
    MANIFEST_FILENAME,
    SCHEMA_VERSION_V21,
    build_signed_bundle_v21,
    verify_signed_bundle_v21,
)

_SECRET = "test-hmac-secret-bh3-8173"
_FILES = {
    "meta.json": json.dumps({"name": "demo-pack", "version": "1.0.0"}),
    "scripts/run.py": "print('hello smartscript')\n",
    "assets/data.bin": b"\x00\x01\x02\xff\xfe",
}


def _canonical_pack_bytes(bundle: dict[str, object]) -> bytes:
    return json.dumps(
        bundle,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def test_valid_build_and_verify_round_trip_in_memory_and_on_disk(tmp_path: Path) -> None:
    out_dir = tmp_path / "bundle_out"
    bundle = build_signed_bundle_v21(
        _FILES,
        secret=_SECRET,
        signer="ci-signer",
        metadata={"origin": "unit-test"},
        output_dir=out_dir,
    )

    assert bundle["schema_version"] == SCHEMA_VERSION_V21
    assert (out_dir / MANIFEST_FILENAME).is_file()

    mem_report = verify_signed_bundle_v21(bundle, secret=_SECRET)
    assert mem_report.ok is True
    assert mem_report.verdict == "ALLOW"
    assert mem_report.reason == "ok"
    assert mem_report.schema_version == SCHEMA_VERSION_V21
    assert mem_report.signer == "ci-signer"
    assert mem_report.errors == ()

    disk_report = verify_signed_bundle_v21(out_dir, secret=_SECRET)
    assert disk_report.ok is True
    assert disk_report.verdict == "ALLOW"
    assert disk_report.reason == "ok"
    assert disk_report.manifest_digest == mem_report.manifest_digest
    assert disk_report.file_digests == mem_report.file_digests

    explicit_dir_report = verify_signed_bundle_v21(
        bundle,
        secret=_SECRET,
        bundle_dir=out_dir,
    )
    assert explicit_dir_report.ok is True
    assert explicit_dir_report.verdict == "ALLOW"


def test_tampered_file_bytes_rejected_in_memory_and_on_disk(tmp_path: Path) -> None:
    out_dir = tmp_path / "bundle_tamper"
    bundle = build_signed_bundle_v21(_FILES, secret=_SECRET, output_dir=out_dir)

    tampered = copy.deepcopy(bundle)
    tampered["files"]["scripts/run.py"] = "print('tampered')\n"
    mem_report = verify_signed_bundle_v21(tampered, secret=_SECRET)
    assert mem_report.ok is False
    assert mem_report.verdict == "BLOCK"
    assert mem_report.reason == "file_digest_mismatch"

    (out_dir / "scripts/run.py").write_text("print('tampered on disk')\n", encoding="utf-8")
    disk_report = verify_signed_bundle_v21(out_dir, secret=_SECRET)
    assert disk_report.ok is False
    assert disk_report.verdict == "BLOCK"
    assert disk_report.reason == "file_digest_mismatch"


def test_tampered_manifest_digest_rejected() -> None:
    bundle = build_signed_bundle_v21(_FILES, secret=_SECRET)
    tampered = copy.deepcopy(bundle)
    original_digest = str(tampered["manifest_digest"])
    flipped = "0" if original_digest[0] != "0" else "1"
    tampered["manifest_digest"] = flipped + original_digest[1:]

    report = verify_signed_bundle_v21(tampered, secret=_SECRET)
    assert report.ok is False
    assert report.verdict == "BLOCK"
    assert report.reason == "manifest_digest_mismatch"


def test_invalid_hmac_signature_rejected() -> None:
    bundle = build_signed_bundle_v21(_FILES, secret=_SECRET)

    wrong_secret_report = verify_signed_bundle_v21(bundle, secret="wrong-secret")
    assert wrong_secret_report.ok is False
    assert wrong_secret_report.verdict == "BLOCK"
    assert wrong_secret_report.reason == "invalid_signature"

    tampered = copy.deepcopy(bundle)
    original_sig = str(tampered["signature"])
    flipped = "a" if original_sig[0] != "a" else "b"
    tampered["signature"] = flipped + original_sig[1:]
    tampered_sig_report = verify_signed_bundle_v21(tampered, secret=_SECRET)
    assert tampered_sig_report.ok is False
    assert tampered_sig_report.verdict == "BLOCK"
    assert tampered_sig_report.reason == "invalid_signature"


@pytest.mark.parametrize(
    "bad_path",
    [
        "../evil.py",
        "/etc/passwd",
        "dir" + "\\" + "evil.py",
        "C:" + "\\Windows\\System32\\cmd.exe",
    ],
)
def test_path_traversal_rejected_on_build_and_verify(bad_path: str) -> None:
    with pytest.raises(ValueError):
        build_signed_bundle_v21({bad_path: "payload"}, secret=_SECRET)

    bundle = build_signed_bundle_v21(_FILES, secret=_SECRET)
    bad_digests_bundle = copy.deepcopy(bundle)
    bad_digests_bundle["file_digests"][bad_path] = "0" * 64
    report_digests = verify_signed_bundle_v21(bad_digests_bundle, secret=_SECRET)
    assert report_digests.ok is False
    assert report_digests.verdict == "BLOCK"
    assert report_digests.reason == "path_traversal"

    bad_files_bundle = copy.deepcopy(bundle)
    bad_files_bundle["files"][bad_path] = "evil"
    report_files = verify_signed_bundle_v21(bad_files_bundle, secret=_SECRET)
    assert report_files.ok is False
    assert report_files.verdict == "BLOCK"
    assert report_files.reason == "path_traversal"


@pytest.mark.parametrize("bad_schema", ["smartscript.v2.0", "smartscript.v1", "", None])
def test_schema_downgrade_rejected(bad_schema: str | None) -> None:
    bundle = build_signed_bundle_v21(_FILES, secret=_SECRET)
    downgraded = copy.deepcopy(bundle)
    if bad_schema is None:
        downgraded.pop("schema_version", None)
    else:
        downgraded["schema_version"] = bad_schema

    report = verify_signed_bundle_v21(downgraded, secret=_SECRET)
    assert report.ok is False
    assert report.verdict == "BLOCK"
    assert report.reason == "schema_version_invalid"


def test_missing_and_extra_files_rejected_in_memory_and_on_disk(tmp_path: Path) -> None:
    out_dir = tmp_path / "bundle_inventory"
    bundle = build_signed_bundle_v21(_FILES, secret=_SECRET, output_dir=out_dir)

    missing_mem = copy.deepcopy(bundle)
    del missing_mem["files"]["meta.json"]
    report_missing_mem = verify_signed_bundle_v21(missing_mem, secret=_SECRET)
    assert report_missing_mem.ok is False
    assert report_missing_mem.verdict == "BLOCK"
    assert report_missing_mem.reason == "missing_file"

    extra_mem = copy.deepcopy(bundle)
    extra_mem["files"]["unlisted.txt"] = "extra"
    report_extra_mem = verify_signed_bundle_v21(extra_mem, secret=_SECRET)
    assert report_extra_mem.ok is False
    assert report_extra_mem.verdict == "BLOCK"
    assert report_extra_mem.reason == "extra_file"

    unlisted_path = out_dir / "unlisted.txt"
    unlisted_path.write_text("extra on disk", encoding="utf-8")
    report_extra_disk = verify_signed_bundle_v21(out_dir, secret=_SECRET)
    assert report_extra_disk.ok is False
    assert report_extra_disk.verdict == "BLOCK"
    assert report_extra_disk.reason == "extra_file"
    unlisted_path.unlink()

    (out_dir / "meta.json").unlink()
    report_missing_disk = verify_signed_bundle_v21(out_dir, secret=_SECRET)
    assert report_missing_disk.ok is False
    assert report_missing_disk.verdict == "BLOCK"
    assert report_missing_disk.reason == "missing_file"


def test_verify_pack_integration_v21_bundle() -> None:
    bundle = build_signed_bundle_v21(_FILES, secret=_SECRET, signer="release-bot")
    expected_sha = compute_sha256(_canonical_pack_bytes(bundle))

    ok_result = verify_pack(
        bundle,
        expected_sha256=expected_sha,
        signature_secret=_SECRET,
        pack_id="demo-v21",
    )
    assert ok_result.ok is True
    assert ok_result.reason == "ok"

    tampered = copy.deepcopy(bundle)
    tampered["files"]["scripts/run.py"] = "print('tampered')\n"
    tampered_sha = compute_sha256(_canonical_pack_bytes(tampered))
    tampered_result = verify_pack(
        tampered,
        expected_sha256=tampered_sha,
        signature_secret=_SECRET,
        pack_id="demo-v21-tampered",
    )
    assert tampered_result.ok is False
    assert tampered_result.verdict == "BLOCK"
    assert tampered_result.reason == "file_digest_mismatch"

    downgraded = copy.deepcopy(bundle)
    downgraded["schema_version"] = "smartscript.v2.0"
    downgraded_sha = compute_sha256(_canonical_pack_bytes(downgraded))
    downgraded_result = verify_pack(
        downgraded,
        expected_sha256=downgraded_sha,
        signature_secret=_SECRET,
        pack_id="demo-v21-downgraded",
    )
    assert downgraded_result.ok is False
    assert downgraded_result.verdict == "BLOCK"
    assert downgraded_result.reason == "invalid_signature"
