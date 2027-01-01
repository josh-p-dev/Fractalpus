"""Behavioral and adversarial falsification tests for FH-2 #8947 air-gap bundle replayer."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.enterprise_cells.airgap_bundle_replayer import (
    AirgapReplayResult,
    compute_bundle_root_sha384,
    replay_airgap_release_bundle,
)
from fractalpus.enterprise_cells.airgap_mirror_failover import (
    AirgapIntegrityError,
    replay_verified_airgap_bundle,
)

_UTF8_BOM = b"\xef\xbb\xbf"


def _sha384_hex(data: bytes) -> str:
    return hashlib.sha384(data).hexdigest()


def _make_bundle(
    tmp_path: Path,
    *,
    bundle_id: str = "release-2027-01-01",
    files: dict[str, bytes] | None = None,
    algorithm: str = "ML-DSA-87",
    hash_algorithm: str = "SHA-384",
    signature: str = "deadbeef" * 16,
    key_id: str | None = "pqc-root-key-1",
    manifest_overrides: dict[str, Any] | None = None,
    pqc_envelope_override: Any = "__DEFAULT__",
) -> tuple[Path, dict[str, str], str]:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    payloads = files or {
        "bin/app.py": b"print('airgap-ok')\n",
        "config/policy.json": b'{"mode": "strict"}\n',
    }
    file_digests: dict[str, str] = {}
    manifest_files: list[dict[str, str]] = []
    for rel_path, content in payloads.items():
        target = bundle_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        digest = _sha384_hex(content)
        file_digests[rel_path] = digest
        manifest_files.append({"path": rel_path, "sha384": digest})

    root_sha384 = compute_bundle_root_sha384(file_digests)

    if pqc_envelope_override == "__DEFAULT__":
        pqc_envelope: dict[str, Any] = {
            "algorithm": algorithm,
            "hash_algorithm": hash_algorithm,
            "signature": signature,
        }
        if key_id is not None:
            pqc_envelope["key_id"] = key_id
    else:
        pqc_envelope = pqc_envelope_override

    manifest: dict[str, Any] = {
        "bundle_id": bundle_id,
        "root_sha384": root_sha384,
        "files": manifest_files,
    }
    if pqc_envelope is not None:
        manifest["pqc_envelope"] = pqc_envelope
    if manifest_overrides:
        manifest.update(manifest_overrides)

    (bundle_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return bundle_dir, file_digests, root_sha384


def _seed_existing_dest(dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "sentinel.txt").write_bytes(b"KEEP-ME-UNTOUCHED")


def _assert_dest_untouched(dest_dir: Path) -> None:
    assert (dest_dir / "sentinel.txt").read_bytes() == b"KEEP-ME-UNTOUCHED"
    assert sorted(p.name for p in dest_dir.iterdir()) == ["sentinel.txt"]


@pytest.mark.parametrize("algorithm", ["ML-DSA-87", "SLH-DSA"])
def test_valid_signed_bundle_replays_cleanly_with_atomic_receipt(
    tmp_path: Path, algorithm: str
) -> None:
    bundle_dir, file_digests, expected_root = _make_bundle(tmp_path, algorithm=algorithm)
    dest_dir = tmp_path / "deployed"
    receipt_path = tmp_path / "receipts" / "replay_receipt.json"

    result = replay_airgap_release_bundle(
        bundle_dir, dest_dir, receipt_path=receipt_path
    )

    assert isinstance(result, AirgapReplayResult)
    assert result.verified is True
    assert result.bundle_id == "release-2027-01-01"
    assert result.root_sha384 == expected_root
    assert result.file_count == len(file_digests)
    assert result.pqc_algorithm == algorithm
    assert result.dest_dir == dest_dir
    assert result.receipt_path == receipt_path

    # Validate timestamp parses as timezone-aware UTC ISO-8601 string.
    parsed_ts = datetime.fromisoformat(result.replayed_at_utc.replace("Z", "+00:00"))
    assert parsed_ts.tzinfo is not None
    assert parsed_ts.utcoffset() == timezone.utc.utcoffset(parsed_ts)

    # Verify replayed files exist and match digests.
    for rel_path, expected_digest in file_digests.items():
        replayed = dest_dir / rel_path
        assert replayed.is_file()
        assert _sha384_hex(replayed.read_bytes()) == expected_digest

    # Verify atomic receipt JSON has no UTF-8 BOM.
    raw_receipt = receipt_path.read_bytes()
    assert not raw_receipt.startswith(_UTF8_BOM)
    receipt = json.loads(raw_receipt.decode("utf-8"))
    assert receipt["verified"] is True
    assert receipt["bundle_id"] == "release-2027-01-01"
    assert receipt["root_sha384"] == expected_root
    assert receipt["file_count"] == len(file_digests)
    assert receipt["pqc_algorithm"] == algorithm


def test_one_byte_tampered_artifact_fails_closed(tmp_path: Path) -> None:
    bundle_dir, _, _ = _make_bundle(tmp_path)
    target = bundle_dir / "bin/app.py"
    raw = bytearray(target.read_bytes())
    raw[0] ^= 0x01
    target.write_bytes(bytes(raw))

    # Case A: dest_dir does not exist -> must not be created.
    missing_dest = tmp_path / "never_created"
    with pytest.raises(AirgapIntegrityError):
        replay_airgap_release_bundle(bundle_dir, missing_dest)
    assert not missing_dest.exists()

    # Case B: dest_dir already exists -> must remain untouched.
    existing_dest = tmp_path / "existing"
    _seed_existing_dest(existing_dest)
    with pytest.raises(AirgapIntegrityError):
        replay_airgap_release_bundle(bundle_dir, existing_dest)
    _assert_dest_untouched(existing_dest)


def test_tampered_root_sha384_fails_closed(tmp_path: Path) -> None:
    bundle_dir, _, root_sha384 = _make_bundle(tmp_path)
    bad_root = ("0" if root_sha384[0] != "0" else "1") + root_sha384[1:]
    manifest_path = bundle_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["root_sha384"] = bad_root
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    dest_dir = tmp_path / "existing"
    _seed_existing_dest(dest_dir)
    with pytest.raises(AirgapIntegrityError):
        replay_airgap_release_bundle(bundle_dir, dest_dir)
    _assert_dest_untouched(dest_dir)


@pytest.mark.parametrize(
    "bad_path",
    [
        "../escape.txt",
        "/etc/passwd",
        "C:" + "\\Windows\\win.ini",
        "C:foo",
    ],
)
def test_path_traversal_and_absolute_paths_fail_closed(
    tmp_path: Path, bad_path: str
) -> None:
    bundle_dir, _, _ = _make_bundle(tmp_path)
    manifest_path = bundle_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].append({"path": bad_path, "sha384": _sha384_hex(b"x")})
    raw_lines = "".join(
        f"{entry['path']}:{entry['sha384']}\n"
        for entry in sorted(manifest["files"], key=lambda e: e["path"])
    ).encode("utf-8")
    manifest["root_sha384"] = hashlib.sha384(raw_lines).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    dest_dir = tmp_path / "existing"
    _seed_existing_dest(dest_dir)
    with pytest.raises(AirgapIntegrityError):
        replay_airgap_release_bundle(bundle_dir, dest_dir)
    _assert_dest_untouched(dest_dir)


def test_symlink_escape_fails_closed(tmp_path: Path) -> None:
    bundle_dir, _, _ = _make_bundle(tmp_path)
    outside_file = tmp_path / "outside_secret.txt"
    outside_file.write_bytes(b"SECRET")
    link_path = bundle_dir / "evil_link.txt"
    try:
        os.symlink(outside_file, link_path)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation unavailable on this OS/privilege level: {exc}")

    manifest_path = bundle_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].append(
        {"path": "evil_link.txt", "sha384": _sha384_hex(b"SECRET")}
    )
    manifest["root_sha384"] = compute_bundle_root_sha384(
        {entry["path"]: entry["sha384"] for entry in manifest["files"]}
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    dest_dir = tmp_path / "existing"
    _seed_existing_dest(dest_dir)
    with pytest.raises(AirgapIntegrityError):
        replay_airgap_release_bundle(bundle_dir, dest_dir)
    _assert_dest_untouched(dest_dir)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"algorithm": "RSA"},
        {"algorithm": "ECDSA"},
        {"algorithm": "Ed25519"},
        {"pqc_envelope_override": None},
        {"hash_algorithm": "SHA-256"},
        {"signature": ""},
    ],
)
def test_invalid_or_classical_pqc_envelopes_fail_closed(
    tmp_path: Path, kwargs: dict[str, Any]
) -> None:
    bundle_dir, _, _ = _make_bundle(tmp_path, **kwargs)
    dest_dir = tmp_path / "existing"
    _seed_existing_dest(dest_dir)
    with pytest.raises(AirgapIntegrityError):
        replay_airgap_release_bundle(bundle_dir, dest_dir)
    _assert_dest_untouched(dest_dir)


def test_mirror_failover_wrapper_integration(tmp_path: Path) -> None:
    bundle_dir, file_digests, expected_root = _make_bundle(
        tmp_path, algorithm="ML-DSA-87"
    )
    dest_dir = tmp_path / "mirror_dest"
    receipt_path = tmp_path / "mirror_receipt.json"

    result = replay_verified_airgap_bundle(
        bundle_dir, dest_dir, receipt_path=receipt_path
    )

    assert result.verified is True
    assert result.root_sha384 == expected_root
    assert result.file_count == len(file_digests)
    assert result.dest_dir == dest_dir
    assert receipt_path.is_file()
    for rel_path, expected_digest in file_digests.items():
        assert _sha384_hex((dest_dir / rel_path).read_bytes()) == expected_digest
