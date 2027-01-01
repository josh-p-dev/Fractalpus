"""Behavioral and adversarial tests for DZ-1 (#8683):
Smartscript-Depot v0.9.0 sharded depot_index.v2, PQC SLH-DSA/SHA-384 envelopes,
selective-context-router recognition, and honest index_schema_used telemetry.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.depot import ssdepot_library_importer as importer


def _write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _make_pack(pack_id: str, version: str = "1.0.0", ability: str = "route") -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2",
        "id": pack_id,
        "version": version,
        "ability": ability,
        "steps": [{"id": "s0", "kind": "det", "ref": "noop"}],
    }


def _make_pqc_envelope(
    payload_bytes: bytes,
    *,
    alg: str = "slh-dsa-shake-256f",
    digest_alg: str = "sha384",
    digest_override: str | None = None,
    signature_b64: str | None = None,
    schema_version: str = "2.0",
) -> dict[str, Any]:
    digest = digest_override if digest_override is not None else hashlib.new(digest_alg, payload_bytes).hexdigest()
    sig = signature_b64 if signature_b64 is not None else base64.b64encode(b"pqc-test-sig-bytes").decode("ascii")
    return {
        "schema_version": schema_version,
        "alg": alg,
        "digest_alg": digest_alg,
        "payload_digest": digest,
        "key_id": "depot-root-pqc-2027",
        "signature_b64": sig,
        "created_utc": "2027-01-01T00:00:00Z",
    }


def _block_tier1(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_import = importlib.import_module

    def _raise_missing(name: str, package: str | None = None) -> Any:
        if name == "smartscript_depot.core.registry":
            raise ModuleNotFoundError("No module named 'smartscript_depot'")
        return orig_import(name, package)

    monkeypatch.setattr(importer.importlib, "import_module", _raise_missing)


def test_v090_sharded_index_on_disk_and_embedded_with_scr_and_consent_skip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _block_tier1(monkeypatch)
    cache_dir = tmp_path / "cache_on_disk"
    pack_rel = "packs/selective-context-router.smartscript.json"
    pack_file = _write_json(cache_dir / pack_rel, _make_pack("library/selective-context-router", version="0.9.0"))
    env = _make_pqc_envelope(pack_file.read_bytes())

    shard_doc = {
        "schema_version": "depot_index_shard.v2",
        "namespace": "library",
        "packs": [
            {
                "pack_id": "library/selective-context-router",
                "version": "0.9.0",
                "schema_version": "smartscript.v2",
                "sha256": hashlib.sha256(pack_file.read_bytes()).hexdigest(),
                "trust_tier": "verified",
                "capabilities": ["route"],
                "updated_utc": "2027-01-01T00:00:00Z",
                "path": pack_rel,
                "etag": '"scr-v090"',
                "pqc_envelope": env,
            },
            {
                "pack_id": "library/selective-context-router.smartscript.consent",
                "path": "packs/selective-context-router.smartscript.consent.json",
                "version": "0.9.0",
            },
            {
                "pack_id": "library/extra.consent",
                "path": "packs/extra.consent.json",
                "version": "0.9.0",
            },
        ],
    }
    _write_json(cache_dir / "shards" / "library.index.v2.json", shard_doc)
    _write_json(
        cache_dir / "depot_index.v2.json",
        {
            "schema_version": "depot_index.v2",
            "shards": {
                "library": {
                    "namespace": "library",
                    "schema_version": "depot_index_shard.v2",
                    "pack_count": 1,
                    "etag": '"lib-v2"',
                    "path": "shards/library.index.v2.json",
                }
            },
        },
    )

    res = importer.discover_depot_library_packs(cache_dir=cache_dir, bundled_dir=tmp_path / "empty_bundled")
    assert res["tier_used"] == 2
    assert res["index_schema_used"] == "depot_index.v2"
    assert res["uris"] == ["depot://library/selective-context-router"]
    pack_entry = res["packs"][0]
    assert pack_entry["pack_kind"] == "selective-context-router"
    assert pack_entry["is_selective_context_router"] is True
    assert pack_entry["pqc_envelope_verified"] is True
    assert pack_entry["pqc_alg"] == "slh-dsa-shake-256f"
    assert pack_entry["pqc_digest_alg"] == "sha384"
    assert pack_entry["pqc_error"] is None

    # Embedded shard_manifests variant
    embedded_cache = tmp_path / "cache_embedded"
    emb_pack = _write_json(
        embedded_cache / "packs" / "living-issue-author.smartscript.json",
        _make_pack("library/living-issue-author", version="0.9.0"),
    )
    _write_json(
        embedded_cache / "index.json",
        {
            "schema_version": "depot_index.v2",
            "shards": {"library": {"namespace": "library", "pack_count": 1}},
            "shard_manifests": {
                "library": {
                    "schema_version": "depot_index_shard.v2",
                    "namespace": "library",
                    "packs": [
                        {
                            "pack_id": "library/living-issue-author",
                            "version": "0.9.0",
                            "path": "packs/living-issue-author.smartscript.json",
                            "envelope": _make_pqc_envelope(emb_pack.read_bytes(), digest_alg="sha512"),
                        }
                    ],
                }
            },
        },
    )
    emb_res = importer.discover_depot_library_packs(cache_dir=embedded_cache, bundled_dir=tmp_path / "empty_bundled")
    assert emb_res["index_schema_used"] == "depot_index.v2"
    assert emb_res["uris"] == ["depot://library/living-issue-author"]
    assert emb_res["packs"][0]["pqc_envelope_verified"] is True
    assert emb_res["packs"][0]["pqc_digest_alg"] == "sha512"


def test_v090_rejects_unsafe_shard_and_pack_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _block_tier1(monkeypatch)
    cache_dir = tmp_path / "cache_traversal"
    win_drive_path = "C" + ":" + "/evil/pack.smartscript.json"
    backslash_path = "packs" + "\\" + "evil.smartscript.json"
    unsafe_paths = [
        "../outside.smartscript.json",
        "/etc/passwd.smartscript.json",
        backslash_path,
        win_drive_path,
    ]
    _write_json(
        cache_dir / "depot_index.v2.json",
        {
            "schema_version": "depot_index.v2",
            "shards": {
                "library": {
                    "namespace": "library",
                    "path": "../escape.index.v2.json",
                }
            },
        },
    )
    res_bad_shard = importer.discover_depot_library_packs(cache_dir=cache_dir, bundled_dir=tmp_path / "empty")
    assert res_bad_shard["tier_used"] == 4
    assert res_bad_shard["index_schema_used"] == "bundled_fallback"

    bad_pack_cache = tmp_path / "cache_bad_packs"
    _write_json(
        bad_pack_cache / "depot_index.v2.json",
        {
            "schema_version": "depot_index.v2",
            "shards": {"library": {"namespace": "library"}},
            "shard_manifests": {
                "library": {
                    "schema_version": "depot_index_shard.v2",
                    "packs": [{"pack_id": f"library/bad-{idx}", "path": bad_p} for idx, bad_p in enumerate(unsafe_paths)],
                }
            },
        },
    )
    res_bad_packs = importer.discover_depot_library_packs(cache_dir=bad_pack_cache, bundled_dir=tmp_path / "empty")
    assert res_bad_packs["tier_used"] == 4
    assert res_bad_packs["index_schema_used"] == "bundled_fallback"


def test_pqc_envelope_flags_and_rejects_tampered_malformed_and_deprecated() -> None:
    payload = b'{"id":"library/demo","version":"1.0.0"}'

    ok = importer.verify_pqc_envelope_metadata(_make_pqc_envelope(payload), payload_bytes=payload)
    assert ok["pqc_envelope_verified"] is True
    assert ok["pqc_error"] is None

    tampered = importer.verify_pqc_envelope_metadata(
        _make_pqc_envelope(payload, digest_override="0" * 96),
        payload_bytes=payload,
    )
    assert tampered["pqc_envelope_verified"] is False
    assert tampered["pqc_error"] == "payload_digest_mismatch:sha384"

    bad_sig = importer.verify_pqc_envelope_metadata(
        _make_pqc_envelope(payload, signature_b64="!!!not-base64!!!"),
        payload_bytes=payload,
    )
    assert bad_sig["pqc_envelope_verified"] is False
    assert bad_sig["pqc_error"] == "invalid_signature_b64"

    deprecated_strict = importer.verify_pqc_envelope_metadata(
        _make_pqc_envelope(payload, alg="ed25519"),
        payload_bytes=payload,
        pqc_strict=True,
    )
    assert deprecated_strict["pqc_envelope_verified"] is False
    assert deprecated_strict["pqc_error"] == "deprecated_alg:ed25519"


def test_v1_and_bundled_fallback_index_schema_used(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _block_tier1(monkeypatch)

    # v1 index cache
    v1_cache = tmp_path / "v1_cache"
    _write_json(v1_cache / "packs" / "ci-failure-triage.smartscript.json", _make_pack("library/ci-failure-triage"))
    _write_json(
        v1_cache / "depot_index.v1.json",
        {
            "schema_version": "depot_index.v1",
            "packs": [
                {
                    "pack_id": "library/ci-failure-triage",
                    "namespace": "library",
                    "version": "0.8.0",
                    "path": "packs/ci-failure-triage.smartscript.json",
                }
            ],
        },
    )
    res_v1 = importer.discover_depot_library_packs(cache_dir=v1_cache, bundled_dir=tmp_path / "empty_bundled")
    assert res_v1["tier_used"] == 2
    assert res_v1["index_schema_used"] == "depot_index.v1"
    assert res_v1["uris"] == ["depot://library/ci-failure-triage"]

    # Tier 3 bundled fallback
    bundled_dir = tmp_path / "bundled"
    _write_json(bundled_dir / "living-issue-author.smartscript.json", _make_pack("library/living-issue-author"))
    res_t3 = importer.discover_depot_library_packs(cache_dir=tmp_path / "no_cache", bundled_dir=bundled_dir)
    assert res_t3["tier_used"] == 3
    assert res_t3["index_schema_used"] == "bundled_fallback"

    # Tier 4 baseline fallback includes selective-context-router
    res_t4 = importer.discover_depot_library_packs(cache_dir=tmp_path / "no_cache", bundled_dir=tmp_path / "no_bundled")
    assert res_t4["tier_used"] == 4
    assert res_t4["index_schema_used"] == "bundled_fallback"
    assert "depot://library/selective-context-router" in res_t4["uris"]


def test_materialize_propagates_index_schema_used_and_skips_consent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _block_tier1(monkeypatch)
    cache_dir = tmp_path / "cache"
    pack_rel = "packs/selective-context-router.smartscript.json"
    pack_file = _write_json(cache_dir / pack_rel, _make_pack("library/selective-context-router", version="0.9.0"))
    _write_json(cache_dir / "packs" / "selective-context-router.consent.json", {"consent": True})
    _write_json(
        cache_dir / "depot_index.v2.json",
        {
            "schema_version": "depot_index.v2",
            "shards": {"library": {"namespace": "library"}},
            "shard_manifests": {
                "library": {
                    "schema_version": "depot_index_shard.v2",
                    "packs": [
                        {
                            "pack_id": "library/selective-context-router",
                            "version": "0.9.0",
                            "path": pack_rel,
                            "pqc_envelope": _make_pqc_envelope(pack_file.read_bytes()),
                        },
                        {
                            "pack_id": "library/selective-context-router.consent",
                            "path": "packs/selective-context-router.consent.json",
                        },
                    ],
                }
            },
        },
    )

    store_dir = tmp_path / "store"
    report = importer.materialize_depot_library_packs(
        store_dir,
        cache_dir=cache_dir,
        bundled_dir=tmp_path / "empty_bundled",
    )
    assert report["index_schema_used"] == "depot_index.v2"
    assert len(report["written"]) == 1
    assert (store_dir / "selective-context-router.smartscript.json").is_file()
    assert not (store_dir / "selective-context-router.consent.json").exists()


def test_zero_top_level_smartscript_depot_import() -> None:
    mod_path = Path(importer.__file__)
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("smartscript_depot")
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("smartscript_depot")
