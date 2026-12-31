"""Behavioral tests for P0 (#5945) outbound SmartScript sync lock.

Verifies default-OFF fail-closed behavior, mandatory verbatim human consent
receipts, exact repo-name & SHA-256 binding, preview + Bucket-A redaction
requirements, zero bypass flags, and autopilot crystallizer outbound lock.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.subsystems.smartscript_crystallizer import (
    is_federation_opt_in_enabled,
    run_smartscript_crystallizer_tick,
)
from fractalpus.smartscripts.cross_project_compounding import (
    OutboundShareConsentError,
    compute_sha256_digest,
    export_compounding_bundle,
    run_cross_project_compounding,
)
from fractalpus.smartscripts.federation_sync import (
    FEDERATION_BUNDLE_SCHEMA,
    FederationConsentError,
    _compute_bundle_payload_sha256,
    export_federation_bundle,
)


def _write_graduated_pack(repo: Path, pack_id: str = "demo-pack") -> Path:
    store = repo / ".ops" / "smartscripts"
    store.mkdir(parents=True, exist_ok=True)
    pack = {
        "schema_version": "smartscript.v2",
        "pack_id": pack_id,
        "skill_id": pack_id,
        "version": "1.0.0",
        "status": "graduated",
        "graduated": True,
        "action": "echo",
        "message": "hello-world",
    }
    path = store / f"{pack_id}.json"
    path.write_text(json.dumps(pack, indent=2), encoding="utf-8")
    return path


def _make_consent_receipt(
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
    preview_shown: bool = True,
    bucket_a_redacted: bool = True,
    typed_phrase: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    phrase = (
        typed_phrase
        if typed_phrase is not None
        else f"I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}"
    )
    receipt: dict[str, Any] = {
        "source_repo_name": source_repo_name,
        "target_repo": target_repo,
        "pack_sha256": pack_sha256,
        "preview_shown": preview_shown,
        "bucket_a_redacted": bucket_a_redacted,
        "typed_phrase": phrase,
    }
    receipt.update(extra)
    return receipt


def _compute_expected_federation_sha(
    repo: Path,
    *,
    source_repo_id: str,
    exported_utc: str,
) -> str:
    pack_path = repo / ".ops" / "smartscripts" / "demo-pack.json"
    pack_obj = json.loads(pack_path.read_text(encoding="utf-8"))
    pack_sha = compute_sha256_digest(pack_obj)
    bundle_body = {
        "schema_version": FEDERATION_BUNDLE_SCHEMA,
        "source_repo_id": source_repo_id,
        "exported_utc": exported_utc,
        "pack_count": 1,
        "packs": [
            {
                "pack_id": "demo-pack",
                "skill_id": "demo-pack",
                "version": "1.0.0",
                "relative_path": "demo-pack.json",
                "pack_sha256": pack_sha,
                "pack": pack_obj,
            }
        ],
    }
    return _compute_bundle_payload_sha256(bundle_body)


class TestFederationSyncOutboundLock:
    """Tests for federation_sync.export_federation_bundle P0 consent lock."""

    def test_default_off_rejects_missing_consent(self, tmp_path: Path) -> None:
        src = tmp_path / "src-repo"
        _write_graduated_pack(src)
        out = tmp_path / "bundle.json"

        with pytest.raises(FederationConsentError):
            export_federation_bundle(
                src,
                output_path=out,
                source_repo_id="src-repo",
                target_repo="Smartscript-Depot",
                exported_utc="2026-12-31T00:00:00+00:00",
            )
        assert not out.exists()

    @pytest.mark.parametrize("flag", ["yes", "force", "auto_approve"])
    def test_rejects_bypass_kwargs(self, tmp_path: Path, flag: str) -> None:
        src = tmp_path / "src-repo"
        _write_graduated_pack(src)
        out = tmp_path / "bundle.json"
        kwargs = {flag: True}

        with pytest.raises(FederationConsentError):
            export_federation_bundle(
                src,
                output_path=out,
                source_repo_id="src-repo",
                target_repo="Smartscript-Depot",
                exported_utc="2026-12-31T00:00:00+00:00",
                **kwargs,
            )
        assert not out.exists()

    def test_rejects_wrong_repo_name_or_mismatched_sha_or_missing_preview(
        self, tmp_path: Path
    ) -> None:
        src = tmp_path / "src-repo"
        _write_graduated_pack(src)
        ts = "2026-12-31T00:00:00+00:00"
        expected_sha = _compute_expected_federation_sha(
            src, source_repo_id="src-repo", exported_utc=ts
        )

        # Wrong source repo name
        bad_src = _make_consent_receipt(
            source_repo_name="other-repo",
            target_repo="Smartscript-Depot",
            pack_sha256=expected_sha,
        )
        with pytest.raises(FederationConsentError):
            export_federation_bundle(
                src,
                source_repo_id="src-repo",
                target_repo="Smartscript-Depot",
                consent_receipt=bad_src,
                exported_utc=ts,
            )

        # Mismatched pack_sha256
        bad_sha = _make_consent_receipt(
            source_repo_name="src-repo",
            target_repo="Smartscript-Depot",
            pack_sha256="0" * 64,
        )
        with pytest.raises(FederationConsentError):
            export_federation_bundle(
                src,
                source_repo_id="src-repo",
                target_repo="Smartscript-Depot",
                consent_receipt=bad_sha,
                exported_utc=ts,
            )

        # preview_shown=False
        no_preview = _make_consent_receipt(
            source_repo_name="src-repo",
            target_repo="Smartscript-Depot",
            pack_sha256=expected_sha,
            preview_shown=False,
        )
        with pytest.raises(FederationConsentError):
            export_federation_bundle(
                src,
                source_repo_id="src-repo",
                target_repo="Smartscript-Depot",
                consent_receipt=no_preview,
                exported_utc=ts,
            )

        # bucket_a_redacted=False
        no_redact = _make_consent_receipt(
            source_repo_name="src-repo",
            target_repo="Smartscript-Depot",
            pack_sha256=expected_sha,
            bucket_a_redacted=False,
        )
        with pytest.raises(FederationConsentError):
            export_federation_bundle(
                src,
                source_repo_id="src-repo",
                target_repo="Smartscript-Depot",
                consent_receipt=no_redact,
                exported_utc=ts,
            )

        # Wrong typed phrase
        bad_phrase = _make_consent_receipt(
            source_repo_name="src-repo",
            target_repo="Smartscript-Depot",
            pack_sha256=expected_sha,
            typed_phrase="yes I agree",
        )
        with pytest.raises(FederationConsentError):
            export_federation_bundle(
                src,
                source_repo_id="src-repo",
                target_repo="Smartscript-Depot",
                consent_receipt=bad_phrase,
                exported_utc=ts,
            )

    def test_valid_verbatim_consent_succeeds(self, tmp_path: Path) -> None:
        src = tmp_path / "src-repo"
        _write_graduated_pack(src)
        out = tmp_path / "bundle.json"
        ts = "2026-12-31T00:00:00+00:00"
        expected_sha = _compute_expected_federation_sha(
            src, source_repo_id="src-repo", exported_utc=ts
        )
        receipt_obj = _make_consent_receipt(
            source_repo_name="src-repo",
            target_repo="Smartscript-Depot",
            pack_sha256=expected_sha,
        )

        export_rcpt = export_federation_bundle(
            src,
            output_path=out,
            source_repo_id="src-repo",
            target_repo="Smartscript-Depot",
            consent_receipt=receipt_obj,
            exported_utc=ts,
        )
        assert export_rcpt.ok is True
        assert export_rcpt.bundle_sha256 == expected_sha
        assert out.is_file()


class TestCrossProjectCompoundingOutboundLock:
    """Tests for cross_project_compounding outbound consent enforcement."""

    def test_default_off_rejects_missing_consent(self, tmp_path: Path) -> None:
        src = tmp_path / "src-repo"
        tgt = tmp_path / "tgt-repo"
        _write_graduated_pack(src)
        out = tmp_path / "transfer.json"

        with pytest.raises(OutboundShareConsentError):
            export_compounding_bundle(
                src,
                output_path=out,
                source_label="src-repo",
                target_repo="tgt-repo",
            )
        assert not out.exists()

        with pytest.raises(OutboundShareConsentError):
            run_cross_project_compounding(src, tgt, bundle_path=out)
        assert not out.exists()

    @pytest.mark.parametrize("flag", ["yes", "force", "auto_approve"])
    def test_rejects_bypass_kwargs(self, tmp_path: Path, flag: str) -> None:
        src = tmp_path / "src-repo"
        _write_graduated_pack(src)
        kwargs = {flag: True}

        with pytest.raises(OutboundShareConsentError):
            export_compounding_bundle(
                src,
                source_label="src-repo",
                target_repo="tgt-repo",
                **kwargs,
            )

    def test_rejects_bypass_field_in_receipt(self, tmp_path: Path) -> None:
        src = tmp_path / "src-repo"
        _write_graduated_pack(src)
        bad_receipt = _make_consent_receipt(
            source_repo_name="src-repo",
            target_repo="tgt-repo",
            pack_sha256="a" * 64,
            auto_approve=True,
        )
        with pytest.raises(OutboundShareConsentError):
            export_compounding_bundle(
                src,
                source_label="src-repo",
                target_repo="tgt-repo",
                consent_receipt=bad_receipt,
            )


class TestSmartscriptCrystallizerOutboundLock:
    """Tests for smartscript_crystallizer P0 default-OFF outbound lock."""

    def test_federation_opt_in_config_flag_is_permanently_false(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"smartscripts": {"federation_opt_in": True}}),
            encoding="utf-8",
        )
        assert is_federation_opt_in_enabled(tmp_path) is False

    def test_crystallizer_tick_never_writes_to_depot_packs_dir(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"smartscripts": {"federation_opt_in": True}}),
            encoding="utf-8",
        )
        wal = ops_dir / "trajectory_wal.jsonl"
        entries = [
            {"skill_id": "alpha-step", "command": "echo alpha"},
            {"skill_id": "beta-step", "command": "echo beta"},
            {"skill_id": "alpha-step", "command": "echo alpha"},
            {"skill_id": "beta-step", "command": "echo beta"},
        ]
        wal.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

        depot_dir = tmp_path / "external_depot_packs"
        res = run_smartscript_crystallizer_tick(
            tmp_path,
            config={
                "depot_packs_dir": str(depot_dir),
                "shadow_verify": False,
            },
        )
        assert res["federated_packs"] == []
        assert not depot_dir.exists() or list(depot_dir.iterdir()) == []
        assert any(
            "p0_outbound_sync_locked_default_off" in item.get("violations", [])
            for item in res["federation_blocked"]
        )
