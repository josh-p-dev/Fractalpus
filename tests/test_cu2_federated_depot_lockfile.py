"""Behavioral & adversarial tests for CU-2 federated depot:// lockfile resolver.

Pure Python stdlib only (no yaml import).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.depot.depot_registry import DepotRegistry
from fractalpus.depot.lockfile_resolver import (
    CorruptLockfileError,
    DigestMismatchError,
    FederatedSource,
    LockfileError,
    UnpinnedFetchError,
    compute_sha256_bytes,
    load_lockfile,
    parse_depot_uri,
    resolve_depot_uri,
)
from fractalpus.depot.pack_sync_v21 import (
    SCHEMA_VERSION_V21,
    compute_pack_v21_sha256,
    sync_packs_v21,
)
from fractalpus.security.github_airlock_gate import AirlockBlockedError


def test_parse_depot_uri_valid_and_invalid() -> None:
    assert parse_depot_uri("depot://library/example@1.0.0") == ("library", "example", "1.0.0")
    with pytest.raises(LockfileError):
        parse_depot_uri("not-a-depot-uri")


def test_pinned_install_writes_and_verifies_lockfile(tmp_path: Path) -> None:
    lockfile = tmp_path / "depot.lock.json"
    payload = b'{"name":"example","version":"1.0.0"}\n'
    source = FederatedSource(name="official_index", source_type="official_index", location="https://example.invalid/depot")

    def _fetcher(src: FederatedSource, uri: str) -> tuple[bytes, str] | None:
        del uri
        if src.name == "official_index":
            return payload, src.name
        return None

    first = resolve_depot_uri(
        "depot://library/example@1.0.0",
        lockfile_path=lockfile,
        sources=[source],
        fetcher=_fetcher,
    )
    assert first.from_lockfile is False
    assert first.sha256 == compute_sha256_bytes(payload)
    assert lockfile.is_file()

    entries = load_lockfile(lockfile)
    assert "depot://library/example@1.0.0" in entries
    entry = entries["depot://library/example@1.0.0"]
    assert entry.version == "1.0.0"
    assert entry.sha256 == first.sha256
    assert entry.source_registry == "official_index"
    assert entry.verified_utc

    second = resolve_depot_uri(
        "depot://library/example@1.0.0",
        lockfile_path=lockfile,
        sources=[source],
        fetcher=_fetcher,
    )
    assert second.from_lockfile is True
    assert second.sha256 == first.sha256


def test_digest_mismatch_aborts_fail_closed(tmp_path: Path) -> None:
    lockfile = tmp_path / "depot.lock.json"
    good_payload = b'{"name":"example","version":"1.0.0"}\n'
    tampered_payload = b'{"name":"example","version":"1.0.0","tampered":true}\n'
    source = FederatedSource(name="official_index", source_type="official_index", location="https://example.invalid/depot")

    resolve_depot_uri(
        "depot://library/example@1.0.0",
        lockfile_path=lockfile,
        sources=[source],
        fetcher=lambda s, u: (good_payload, s.name),
    )

    with pytest.raises(DigestMismatchError, match="SHA-256 digest mismatch"):
        resolve_depot_uri(
            "depot://library/example@1.0.0",
            lockfile_path=lockfile,
            sources=[source],
            fetcher=lambda s, u: (tampered_payload, s.name),
        )


def test_corrupt_lockfile_fails_closed_with_remediation(tmp_path: Path) -> None:
    lockfile = tmp_path / "depot.lock.json"
    lockfile.write_text("{corrupt json", encoding="utf-8")

    with pytest.raises(CorruptLockfileError, match="Remediation"):
        load_lockfile(lockfile)

    with pytest.raises(CorruptLockfileError, match="Remediation"):
        resolve_depot_uri(
            "depot://library/example@1.0.0",
            lockfile_path=lockfile,
            sources=[FederatedSource(name="local_ops", source_type="local_ops", location=str(tmp_path))],
        )
    # Must not silently overwrite the corrupt file
    assert lockfile.read_text(encoding="utf-8") == "{corrupt json"


def test_unpinned_latest_rejected_without_lockfile(tmp_path: Path) -> None:
    lockfile = tmp_path / "depot.lock.json"
    with pytest.raises(UnpinnedFetchError, match="@latest"):
        resolve_depot_uri(
            "depot://library/example@latest",
            lockfile_path=lockfile,
            sources=[FederatedSource(name="local_ops", source_type="local_ops", location=str(tmp_path))],
        )


def test_registry_resolve_uri_uses_federated_local_ops(tmp_path: Path) -> None:
    local_depot = tmp_path / ".ops" / "depot" / "library"
    local_depot.mkdir(parents=True)
    local_file = local_depot / "demo@2.0.0.json"
    local_file.write_text(json.dumps({"pack": "demo", "version": "2.0.0"}), encoding="utf-8")

    reg = DepotRegistry()
    lockfile = tmp_path / "depot.lock.json"
    receipt = reg.resolve_uri(
        "depot://library/demo@2.0.0",
        lockfile_path=lockfile,
        repo_root=tmp_path,
    )
    assert receipt.source_registry == "local_ops"
    assert receipt.sha256 == compute_sha256_bytes(local_file.read_bytes())


def test_outbound_publish_airlock_blocks_secret_and_local_path(tmp_path: Path) -> None:
    target_repo = tmp_path / "target-repo"
    target_repo.mkdir()
    # Construct synthetic secret dynamically via string concatenation
    synthetic_secret = "gh" + "p_" + ("A" * 24)
    files = {"script.py": f"TOKEN = '{synthetic_secret}'\n"}
    pack_sha = compute_pack_v21_sha256(
        schema_version=SCHEMA_VERSION_V21,
        pack_id="depot/library/leak",
        version="1.0.0",
        files=files,
        metadata={"source_repo_name": "src-repo"},
    )
    pack = {
        "schema_version": SCHEMA_VERSION_V21,
        "pack_id": "depot/library/leak",
        "version": "1.0.0",
        "metadata": {"source_repo_name": "src-repo"},
        "files": files,
        "sha256": pack_sha,
    }
    consent = {
        "source_repo_name": "src-repo",
        "target_repo": "target-repo",
        "pack_sha256": pack_sha,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": "I CONSENT TO SHARE SMARTSCRIPTS FROM src-repo TO target-repo",
    }

    report = sync_packs_v21([pack], [target_repo], consent_receipt=consent, fail_fast=False)
    assert report.rejected == 1
    assert report.synced == 0
    assert report.receipts[0].status == "rejected"
    assert "pack_secret_leak" in report.receipts[0].reason or "airlock_blocked" in report.receipts[0].reason
    assert AirlockBlockedError is not None
