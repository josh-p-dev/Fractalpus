"""Behavioral tests for Cross-Repo Tenant Isolation & Redaction Guard (YJ-1 #7594)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.federation_v2.hub import (
    canonical_json_bytes,
    compute_content_hash,
    compute_repo_hash,
    opt_in_federation,
    publish_item,
    pull_items,
)
from fractalpus.federation_v2.tenant_isolation_guard import (
    TenantIsolationViolationError,
    assert_tenant_isolated,
    evaluate_tenant_isolation,
)
from fractalpus.federation_v2.types import SCHEMA_VERSION, BucketAViolationError


def _make_clean_item(source_repo_hash: str, *, title: str = "Safe retry lesson") -> dict[str, object]:
    now = datetime.now(timezone.utc)
    published_at = now.isoformat().replace("+00:00", "Z")
    expiry = (now + timedelta(days=30)).isoformat().replace("+00:00", "Z")
    unsigned: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "item_id": "fed-clean-001",
        "kind": "lesson",
        "title": title,
        "payload": {"summary": "Use exponential backoff with jitter on HTTP 429."},
        "source_repo_hash": source_repo_hash,
        "verified_receipt": {"exit_code": 0, "suite": "unit"},
        "published_at": published_at,
        "expiry": expiry,
        "tags": ["resilience", "backoff"],
    }
    unsigned["content_hash"] = compute_content_hash(unsigned)  # type: ignore[arg-type]
    return unsigned


def _write_hub_item(hub_dir: Path, item: dict[str, object]) -> Path:
    items_dir = hub_dir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)
    path = items_dir / f"{item['content_hash']}.json"
    path.write_bytes(canonical_json_bytes(item))
    return path


def test_clean_item_passes_guard_and_returns_receipt() -> None:
    src_hash = "a" * 64
    dst_hash = "b" * 64
    item = _make_clean_item(src_hash)

    receipt = evaluate_tenant_isolation(
        item,
        stage="publish",
        expected_source_repo_hash=src_hash,
        target_repo_hash=dst_hash,
        allowed_tenant_hashes=[src_hash],
    )
    assert receipt.passed is True
    assert receipt.violations == ()
    assert receipt.source_tenant_hash == src_hash
    assert receipt.target_tenant_hash == dst_hash
    assert receipt.scanned_fields > 0

    asserted = assert_tenant_isolated(
        item,
        stage="publish",
        expected_source_repo_hash=src_hash,
        target_repo_hash=dst_hash,
        allowed_tenant_hashes=[src_hash],
    )
    assert asserted.to_dict() == receipt.to_dict()


def test_forged_and_invalid_source_repo_hash_fail_closed() -> None:
    expected = "1" * 64
    forged = "2" * 64
    item_forged = _make_clean_item(forged)

    with pytest.raises(TenantIsolationViolationError) as exc_info:
        assert_tenant_isolated(
            item_forged,
            stage="publish",
            expected_source_repo_hash=expected,
        )
    assert isinstance(exc_info.value, BucketAViolationError)
    codes = {v.code for v in exc_info.value.receipt.violations}
    assert "forged_tenant_hash" in codes

    item_bad = _make_clean_item("NOT-A-VALID-HASH")
    receipt = evaluate_tenant_isolation(
        item_bad,
        stage="pull",
        expected_source_repo_hash=expected,
    )
    assert receipt.passed is False
    assert "invalid_tenant_hash" in {v.code for v in receipt.violations}


def test_allowlist_violation_fails_closed() -> None:
    src_hash = "c" * 64
    allowed_hash = "d" * 64
    item = _make_clean_item(src_hash)

    receipt = evaluate_tenant_isolation(
        item,
        stage="pull",
        allowed_tenant_hashes=[allowed_hash],
    )
    assert receipt.passed is False
    assert "tenant_not_allowed" in {v.code for v in receipt.violations}


def test_leaked_paths_secrets_and_metadata_never_echoed() -> None:
    src_hash = "e" * 64
    win_path = "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "private" + "\\" + "notes.txt"
    posix_path = "/" + "home" + "/" + "alice" + "/" + "workspace" + "/" + "secret.env"
    secret_token = "sk-" + "A1b2C3d4E5f6G7h8I9j0"
    item = _make_clean_item(src_hash)
    item["payload"] = {
        "win_leak": win_path,
        "posix_leak": posix_path,
        "token_leak": secret_token,
        "tenant_id": "private-acme-tenant-999",
    }

    with pytest.raises(TenantIsolationViolationError) as exc_info:
        assert_tenant_isolated(
            item,
            stage="publish",
            expected_source_repo_hash=src_hash,
            forbidden_identifiers=["private-acme-tenant-999"],
        )

    err = exc_info.value
    serialized = json.dumps(err.to_dict())
    codes = {v.code for v in err.receipt.violations}
    assert "windows_path" in codes
    assert "posix_path" in codes
    assert "secret_sk_token" in codes
    assert "cross_tenant_metadata_leak" in codes
    # Guarantee zero raw secret/path/identifier echo in error or receipt.
    assert win_path not in serialized
    assert posix_path not in serialized
    assert secret_token not in serialized
    assert "private-acme-tenant-999" not in serialized


def test_hub_publish_and_pull_integration(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = tmp_path / "alpha_service_repo"
    repo_b = tmp_path / "beta_service_repo"
    repo_a.mkdir()
    repo_b.mkdir()
    opt_in_federation(repo_a, enabled=True)
    opt_in_federation(repo_b, enabled=True)

    # Clean publish from repo_a -> pull into repo_b succeeds.
    clean_receipt = publish_item(
        repo_a,
        {
            "kind": "lesson",
            "title": "Validate checksums before import",
            "payload": {"detail": "Always verify SHA-256 digests on pull."},
            "verified_receipt": {"ok": True},
            "tags": ["security"],
        },
        hub_dir=hub_dir,
    )
    assert clean_receipt.ok is True

    # Leaky metadata publish from repo_a fails closed.
    with pytest.raises(BucketAViolationError):
        publish_item(
            repo_a,
            {
                "kind": "lesson",
                "title": "Leaky tenant metadata",
                "payload": {"tenant_id": "secret-tenant-xyz"},
                "verified_receipt": {"ok": True},
            },
            hub_dir=hub_dir,
        )

    # Inject a forged/leaky item directly into hub (bypassing publish) and confirm pull rejects it.
    repo_b_hash = compute_repo_hash(repo_b)
    leaky_item = _make_clean_item(repo_b_hash, title="Forged metadata item")
    leaky_item["payload"] = {"workspace_path": "internal-tenant-dir"}
    leaky_item["content_hash"] = compute_content_hash(
        {k: v for k, v in leaky_item.items() if k != "content_hash"}
    )
    _write_hub_item(hub_dir, leaky_item)

    report = pull_items(repo_b, hub_dir=hub_dir)
    assert report.ok is True
    assert len(report.imported) == 1
    assert report.imported[0]["content_hash"] == clean_receipt.content_hash
    assert len(report.rejected_violations) == 1
    assert "cross_tenant_metadata_leak" in report.rejected_violations[0]["codes"]
