"""Behavioral hardening tests for SD-3 (#6122) cross-project compounding & federation sync."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.security.smartscript_share_consent import build_required_consent_phrase
from fractalpus.smartscripts.cross_project_compounding import (
    TRANSFER_SCHEMA_VERSION,
    BundleIntegrityError,
    OutboundShareConsentError,
    _bundle_without_manifest_sha,
    compute_sha256_digest,
    export_compounding_bundle,
    import_compounding_bundle,
    verify_bundle_integrity,
)
from fractalpus.smartscripts.federation_sync import (
    FEDERATION_BUNDLE_SCHEMA,
    FederationConsentError,
    _compute_bundle_payload_sha256,
    export_federation_bundle,
    import_federation_bundle,
    verify_federation_bundle,
)
from fractalpus.smartscripts.federation_sync import main as federation_main


def _write_graduated_pack(repo: Path, pack_id: str = "alpha-pack", version: str = "1.0.0") -> dict[str, Any]:
    store = repo / ".ops" / "smartscripts"
    store.mkdir(parents=True, exist_ok=True)
    pack: dict[str, Any] = {
        "schema_version": "smartscript.v2",
        "pack_id": pack_id,
        "skill_id": pack_id,
        "version": version,
        "status": "graduated",
        "graduated": True,
        "action": "echo",
        "message": "ok",
    }
    (store / f"{pack_id}.json").write_text(json.dumps(pack, indent=2), encoding="utf-8")
    return pack


def _make_receipt(source_repo_name: str, target_repo: str, pack_sha256: str) -> dict[str, Any]:
    return {
        "source_repo_name": source_repo_name,
        "target_repo": target_repo,
        "pack_sha256": pack_sha256,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": build_required_consent_phrase(source_repo_name, target_repo),
    }


def _reseal_compounding_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    sealed = dict(bundle)
    sealed["manifest_sha256"] = compute_sha256_digest(_bundle_without_manifest_sha(sealed))
    return sealed


def _reseal_federation_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    sealed = dict(bundle)
    sealed["bundle_sha256"] = _compute_bundle_payload_sha256(sealed)
    return sealed


class TestCompoundingHardening:
    def test_verify_rejects_mismatched_and_malformed_pack_count(self) -> None:
        pack = {"schema_version": "smartscript.v2", "pack_id": "safe-pack", "action": "echo"}
        base = {
            "schema_version": TRANSFER_SCHEMA_VERSION,
            "created_at": "2026-12-31T00:00:00+00:00",
            "source_label": "src",
            "pack_count": 1,
            "packs": [
                {
                    "pack_id": "safe-pack",
                    "sha256": compute_sha256_digest(pack),
                    "pack": pack,
                }
            ],
        }
        assert verify_bundle_integrity(_reseal_compounding_bundle(base))["ok"] is True

        for bad_count in (2, True, "1", None):
            bad = _reseal_compounding_bundle({**base, "pack_count": bad_count})
            res = verify_bundle_integrity(bad)
            assert res["ok"] is False
            assert any("pack_count" in err for err in res["errors"])

    def test_import_rejects_path_traversal_pack_id(self, tmp_path: Path) -> None:
        evil_pack = {"schema_version": "smartscript.v2", "pack_id": "../../escape", "action": "echo"}
        bundle = _reseal_compounding_bundle(
            {
                "schema_version": TRANSFER_SCHEMA_VERSION,
                "created_at": "2026-12-31T00:00:00+00:00",
                "source_label": "src",
                "pack_count": 1,
                "packs": [
                    {
                        "pack_id": "../../escape",
                        "sha256": compute_sha256_digest(evil_pack),
                        "pack": evil_pack,
                    }
                ],
            }
        )
        res = verify_bundle_integrity(bundle)
        assert res["ok"] is False
        assert any("unsafe_pack_id" in err for err in res["errors"])

        target = tmp_path / "target-repo"
        with pytest.raises(BundleIntegrityError):
            import_compounding_bundle(bundle, target)
        assert not (tmp_path / "escape.json").exists()

    def test_export_blocks_bypass_env_and_missing_consent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = tmp_path / "src-repo"
        _write_graduated_pack(src)
        monkeypatch.setenv("FRACTALPUS_AUTO_APPROVE_SHARE", "1")
        with pytest.raises(OutboundShareConsentError):
            export_compounding_bundle(src, target_repo="other-repo")


class TestFederationHardening:
    def test_verify_handles_malformed_pack_count_fail_closed(self) -> None:
        for bad_count in ("not-an-int", True, None, 99):
            bundle = _reseal_federation_bundle(
                {
                    "schema_version": FEDERATION_BUNDLE_SCHEMA,
                    "source_repo_id": "src-repo",
                    "exported_utc": "2026-12-31T00:00:00+00:00",
                    "pack_count": bad_count,
                    "packs": [],
                }
            )
            receipt = verify_federation_bundle(bundle, require_signature=False)
            assert receipt.ok is False
            assert any("pack_count" in err for err in receipt.errors)

    def test_cli_export_fails_closed_on_missing_or_bad_consent_receipt(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        src = tmp_path / "src-repo"
        _write_graduated_pack(src)
        out = tmp_path / "out.json"

        missing = tmp_path / "missing.json"
        rc = federation_main(
            [
                "export",
                "--source-repo",
                str(src),
                "--output",
                str(out),
                "--target-repo",
                "Smartscript-Depot",
                "--consent-receipt",
                str(missing),
            ]
        )
        assert rc == 1
        assert not out.exists()
        assert json.loads(capsys.readouterr().out)["ok"] is False

        bad_json = tmp_path / "bad.json"
        bad_json.write_text("{not-json", encoding="utf-8")
        rc2 = federation_main(
            [
                "export",
                "--source-repo",
                str(src),
                "--output",
                str(out),
                "--target-repo",
                "Smartscript-Depot",
                "--consent-receipt",
                str(bad_json),
            ]
        )
        assert rc2 == 1
        assert not out.exists()
        assert json.loads(capsys.readouterr().out)["ok"] is False

    def test_signed_roundtrip_with_exact_verbatim_consent(self, tmp_path: Path) -> None:
        src = tmp_path / "src-repo"
        dst = tmp_path / "dst-repo"
        pack = _write_graduated_pack(src, pack_id="clean-pack", version="1.2.0")
        exported_utc = "2026-12-31T00:00:00+00:00"
        expected_sha = _compute_bundle_payload_sha256(
            {
                "schema_version": FEDERATION_BUNDLE_SCHEMA,
                "source_repo_id": "src-repo",
                "exported_utc": exported_utc,
                "pack_count": 1,
                "packs": [
                    {
                        "pack_id": "clean-pack",
                        "skill_id": "clean-pack",
                        "version": "1.2.0",
                        "relative_path": "clean-pack.json",
                        "pack_sha256": compute_sha256_digest(pack),
                        "pack": pack,
                    }
                ],
            }
        )
        receipt = _make_receipt("src-repo", "dst-repo", expected_sha)
        bundle_path = tmp_path / "signed.json"
        export_receipt = export_federation_bundle(
            src,
            output_path=bundle_path,
            source_repo_id="src-repo",
            target_repo="dst-repo",
            consent_receipt=receipt,
            signing_key="test-hmac-key",
            key_id="k1",
            exported_utc=exported_utc,
        )
        assert export_receipt.ok is True
        assert export_receipt.signed is True

        ver = verify_federation_bundle(bundle_path, signing_key="test-hmac-key")
        assert ver.ok is True
        assert ver.verified_pack_ids == ["clean-pack"]

        imp = import_federation_bundle(bundle_path, dst, signing_key="test-hmac-key")
        assert imp.ok is True
        assert imp.imported_count == 1
        assert (dst / ".ops" / "smartscripts" / "clean-pack.json").is_file()

        with pytest.raises(FederationConsentError):
            export_federation_bundle(
                src,
                source_repo_id="src-repo",
                target_repo="dst-repo",
                consent_receipt=None,
                exported_utc=exported_utc,
            )
