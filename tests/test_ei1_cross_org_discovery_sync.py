"""Adversarial falsification tests for EI-1 cross-org federated discovery sync."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.depot.cross_org_discovery_sync import (
    CatalogSource,
    CrossOrgSyncConfig,
    sync_cross_org_catalogs,
)
from fractalpus.depot.inbound_auto_refresh import refresh_federated_cross_org
from fractalpus.security.pqc_crypto import generate_keypair, sign_envelope


@pytest.fixture(scope="module")
def pqc_keys() -> tuple[Any, Any]:
    return (
        generate_keypair(sk_seed=b"1" * 32, sk_prf=b"2" * 32, pk_seed=b"3" * 32),
        generate_keypair(sk_seed=b"4" * 32, sk_prf=b"5" * 32, pk_seed=b"6" * 32),
    )


def _signed_entry(
    *,
    uri: str,
    rel_path: str,
    content: str,
    keypair: Any,
    signer: str | None = None,
) -> dict[str, Any]:
    payload = content.encode("utf-8")
    env = sign_envelope(payload, keypair, deterministic=True)
    return {
        "uri": uri,
        "rel_path": rel_path,
        "kind": "role",
        "content": content,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "signature": env.to_json(),
        "signature_alg": env.alg,
        "signer": signer or keypair.key_id,
    }


def _make_catalog_fetcher(responses: dict[str, tuple[int, dict[str, str], bytes]]):
    calls: list[tuple[str, str, str | None]] = []

    def _fetch(
        url: str,
        *,
        method: str = "GET",
        etag: str | None = None,
        timeout_sec: float = 15.0,
        user_agent: str = "",
    ) -> tuple[int, dict[str, str], bytes]:
        calls.append((url, method, etag))
        return responses[url]

    return _fetch, calls


def test_ordered_catalogs_precedence_and_shadowing(tmp_path: Path, pqc_keys: tuple[Any, Any]) -> None:
    kp1, kp2 = pqc_keys
    url_a = "https://org-a.example/catalog.json"
    url_b = "https://org-b.example/catalog.json"

    shared_uri = "depot://shared/role/builder"
    entry_a = _signed_entry(
        uri=shared_uri,
        rel_path="roles/builder.md",
        content="org-a builder role\n",
        keypair=kp1,
    )
    entry_b_dup = _signed_entry(
        uri=shared_uri,
        rel_path="roles/builder.md",
        content="org-b builder role\n",
        keypair=kp2,
    )
    entry_b_unique = _signed_entry(
        uri="depot://org-b/skill/review",
        rel_path="skills/review.md",
        content="org-b review skill\n",
        keypair=kp2,
    )

    fetcher, _ = _make_catalog_fetcher(
        {
            url_a: (
                200,
                {"etag": '"etag-a-1"'},
                json.dumps({"entries": [entry_a]}).encode("utf-8"),
            ),
            url_b: (
                200,
                {"etag": '"etag-b-1"'},
                json.dumps({"entries": [entry_b_dup, entry_b_unique]}).encode("utf-8"),
            ),
        }
    )

    target_dir = tmp_path / "staged"
    receipt_path = tmp_path / "receipt.json"
    config = CrossOrgSyncConfig(
        catalogs=(
            CatalogSource(org_id="org-a", catalog_url=url_a, public_key=kp1.public_key),
            CatalogSource(org_id="org-b", catalog_url=url_b, public_key=kp2.public_key),
        ),
        target_dir=target_dir,
        receipt_path=receipt_path,
    )

    receipt = refresh_federated_cross_org(config, fetcher=fetcher)
    assert receipt.ok is True
    assert receipt.status == "updated"
    assert (target_dir / "roles/builder.md").read_text(encoding="utf-8") == "org-a builder role\n"
    assert (target_dir / "skills/review.md").read_text(encoding="utf-8") == "org-b review skill\n"
    assert len(receipt.shadowed_uris) == 1
    assert receipt.shadowed_uris[0].uri == shared_uri
    assert receipt.shadowed_uris[0].winning_org == "org-a"
    assert receipt.shadowed_uris[0].shadowed_org == "org-b"

    # Receipt is atomically written and valid JSON.
    disk_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert disk_receipt["ok"] is True
    assert disk_receipt["shadowed_uris"][0]["winning_org"] == "org-a"


def test_etag_304_skips_rewrite(tmp_path: Path, pqc_keys: tuple[Any, Any]) -> None:
    kp1, _ = pqc_keys
    url_a = "https://org-a.example/catalog.json"
    entry = _signed_entry(
        uri="depot://org-a/role/scout",
        rel_path="roles/scout.md",
        content="scout v1\n",
        keypair=kp1,
    )
    target_dir = tmp_path / "staged"
    config = CrossOrgSyncConfig(
        catalogs=(CatalogSource(org_id="org-a", catalog_url=url_a, public_key=kp1.public_key),),
        target_dir=target_dir,
    )

    fetcher1, _ = _make_catalog_fetcher(
        {url_a: (200, {"etag": '"v1"'}, json.dumps({"entries": [entry]}).encode("utf-8"))}
    )
    r1 = sync_cross_org_catalogs(config, fetcher=fetcher1)
    assert r1.ok is True
    assert r1.staged_uris == ("depot://org-a/role/scout",)

    staged_file = target_dir / "roles/scout.md"
    before_mtime = staged_file.stat().st_mtime_ns

    fetcher2, calls2 = _make_catalog_fetcher({url_a: (304, {"etag": '"v1"'}, b"")})
    r2 = sync_cross_org_catalogs(config, fetcher=fetcher2)
    assert r2.ok is True
    assert r2.status == "not_modified"
    assert r2.catalogs_not_modified == 1
    assert calls2 == [(url_a, "GET", '"v1"')]
    assert staged_file.stat().st_mtime_ns == before_mtime


def test_rejects_unsigned_tampered_and_revoked_entries_fail_closed(
    tmp_path: Path, pqc_keys: tuple[Any, Any]
) -> None:
    kp1, _ = pqc_keys
    url_a = "https://org-a.example/catalog.json"

    unsigned = {
        "uri": "depot://org-a/role/unsigned",
        "rel_path": "roles/unsigned.md",
        "content": "unsigned content\n",
    }
    tampered = _signed_entry(
        uri="depot://org-a/role/tampered",
        rel_path="roles/tampered.md",
        content="original content\n",
        keypair=kp1,
    )
    tampered["content"] = "tampered content\n"

    revoked_entry = _signed_entry(
        uri="depot://org-a/role/revoked",
        rel_path="roles/revoked.md",
        content="revoked content\n",
        keypair=kp1,
    )
    krl = {"revoked_key_ids": [kp1.key_id], "key_epochs": {}}

    fetcher, _ = _make_catalog_fetcher(
        {
            url_a: (
                200,
                {},
                json.dumps({"entries": [unsigned, tampered, revoked_entry]}).encode("utf-8"),
            )
        }
    )

    target_dir = tmp_path / "staged"
    config = CrossOrgSyncConfig(
        catalogs=(CatalogSource(org_id="org-a", catalog_url=url_a, public_key=kp1.public_key, krl=krl),),
        target_dir=target_dir,
    )
    receipt = sync_cross_org_catalogs(config, fetcher=fetcher)
    assert receipt.ok is False
    assert receipt.status == "failed"
    assert receipt.staged_uris == ()
    reasons = {r.uri: r.reason for r in receipt.rejected_entries}
    assert reasons["depot://org-a/role/unsigned"] == "missing_signature"
    assert reasons["depot://org-a/role/tampered"] == "sha256_mismatch"
    assert reasons["depot://org-a/role/revoked"] == "key_revoked"
    assert not (target_dir / "roles/unsigned.md").exists()
    assert not (target_dir / "roles/tampered.md").exists()
    assert not (target_dir / "roles/revoked.md").exists()


def test_preserves_local_edits_unless_force_true(tmp_path: Path, pqc_keys: tuple[Any, Any]) -> None:
    kp1, _ = pqc_keys
    url_a = "https://org-a.example/catalog.json"
    entry_v1 = _signed_entry(
        uri="depot://org-a/role/ops",
        rel_path="roles/ops.md",
        content="ops v1\n",
        keypair=kp1,
    )
    entry_v2 = _signed_entry(
        uri="depot://org-a/role/ops",
        rel_path="roles/ops.md",
        content="ops v2\n",
        keypair=kp1,
    )

    target_dir = tmp_path / "staged"
    base_config = CrossOrgSyncConfig(
        catalogs=(CatalogSource(org_id="org-a", catalog_url=url_a, public_key=kp1.public_key),),
        target_dir=target_dir,
    )
    f1, _ = _make_catalog_fetcher({url_a: (200, {}, json.dumps({"entries": [entry_v1]}).encode("utf-8"))})
    r1 = sync_cross_org_catalogs(base_config, fetcher=f1)
    assert r1.ok is True

    ops_file = target_dir / "roles/ops.md"
    ops_file.write_text("my local customization\n", encoding="utf-8")

    f2, _ = _make_catalog_fetcher({url_a: (200, {}, json.dumps({"entries": [entry_v2]}).encode("utf-8"))})
    r2 = sync_cross_org_catalogs(base_config, fetcher=f2)
    assert r2.ok is True
    assert ops_file.read_text(encoding="utf-8") == "my local customization\n"
    assert len(r2.skipped_local_edits) == 1
    assert r2.skipped_local_edits[0].reason == "local_modification"

    force_config = CrossOrgSyncConfig(
        catalogs=(CatalogSource(org_id="org-a", catalog_url=url_a, public_key=kp1.public_key),),
        target_dir=target_dir,
        force=True,
    )
    r3 = sync_cross_org_catalogs(force_config, fetcher=f2)
    assert r3.ok is True
    assert ops_file.read_text(encoding="utf-8") == "ops v2\n"


@pytest.mark.parametrize("bad_method", ["POST", "PUT", "DELETE", "PATCH"])
def test_non_readonly_http_method_raises_value_error(tmp_path: Path, bad_method: str) -> None:
    with pytest.raises(ValueError, match="forbidden"):
        CrossOrgSyncConfig(
            catalogs=(),
            target_dir=tmp_path / "staged",
            method=bad_method,
        )
