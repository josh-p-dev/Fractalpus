"""Tests for DU-2 downstream role propagation crucible and CLI wiring."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.crucibles import downstream_role_propagation_crucible as crucible_mod
from fractalpus.crucibles.downstream_role_propagation_crucible import (
    CRUCIBLE_NAME,
    SCHEMA_VERSION,
    CrucibleResult,
    DownstreamRolePropagationReceipt,
    run_downstream_role_propagation_crucible,
)
from fractalpus.roles import downstream_role_sync

_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_crucible_e2e_explicit_paths(tmp_path: Path) -> None:
    work_dir = tmp_path / "crucible_work"
    receipt_path = tmp_path / "receipts" / "du2_receipt.json"

    result = run_downstream_role_propagation_crucible(
        work_dir=work_dir,
        receipt_path=receipt_path,
        now_utc=_NOW,
    )

    assert isinstance(result, DownstreamRolePropagationReceipt)
    assert CrucibleResult is DownstreamRolePropagationReceipt
    assert result.passed is True
    assert result.schema_version == SCHEMA_VERSION
    assert result.crucible_name == CRUCIBLE_NAME
    assert re.fullmatch(r"[0-9a-f]{40,64}", result.source_commit_sha)
    assert re.fullmatch(r"[0-9a-f]{40,64}", result.downstream_commit_sha)
    assert result.source_commit_sha != result.downstream_commit_sha
    assert result.active_exported == 2
    assert result.faculties_exported == 1
    assert result.active_imported == 1
    assert result.skipped_existing_count == 1
    assert result.draft_blocked == 1
    assert result.oversized_blocked == 1
    assert result.secret_tainted_blocked == 1
    assert result.tainted_blocked == 2
    assert result.local_sentinel_preserved is True
    assert result.sentinel_role_id == "du2-specialist-sentinel"
    assert result.sentinel_sha256_before == result.sentinel_sha256_after
    assert result.idempotent_reimport_ok is True
    assert result.imported_role_ids == ("du2-specialist-new",)
    assert result.skipped_existing_ids == ("du2-specialist-sentinel",)
    assert any("state_not_active:DRAFT" in v for v in result.violations)
    assert any("exceeds limit" in v for v in result.violations)
    assert any("bucket_a_secret" in v for v in result.violations)

    assert receipt_path.is_file()
    assert Path(result.receipt_path) == receipt_path
    loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert loaded == result.to_dict()
    assert loaded["passed"] is True
    assert loaded["imported_role_ids"] == ["du2-specialist-new"]
    assert loaded["skipped_existing_ids"] == ["du2-specialist-sentinel"]

    sentinel_file = work_dir / "downstream_repo" / ".ops" / "roles" / "du2-specialist-sentinel.md"
    assert sentinel_file.is_file()
    assert "DU2_LOCAL_SENTINEL_PRESERVED_MARKER_V1" in sentinel_file.read_text(encoding="utf-8")


def test_crucible_defaults_create_parseable_receipt() -> None:
    result = run_downstream_role_propagation_crucible()
    receipt_file = Path(result.receipt_path)
    try:
        assert result.passed is True
        assert receipt_file.is_file()
        parsed = json.loads(receipt_file.read_text(encoding="utf-8"))
        assert parsed["schema_version"] == SCHEMA_VERSION
        assert parsed["crucible_name"] == CRUCIBLE_NAME
        assert parsed["passed"] is True
        assert parsed["local_sentinel_preserved"] is True
        assert parsed["idempotent_reimport_ok"] is True
    finally:
        receipt_file.unlink(missing_ok=True)


def test_crucible_cli_entrypoints(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sync_work = tmp_path / "sync_cli"
    sync_receipt = tmp_path / "sync_receipt.json"
    rc_sync = downstream_role_sync.main([
        "crucible",
        "--work-dir",
        str(sync_work),
        "--receipt-path",
        str(sync_receipt),
    ])
    assert rc_sync == 0
    sync_payload = json.loads(capsys.readouterr().out)
    assert sync_payload["passed"] is True
    assert sync_payload["receipt_path"] == str(sync_receipt)
    assert sync_receipt.is_file()

    mod_work = tmp_path / "mod_cli"
    mod_receipt = tmp_path / "mod_receipt.json"
    rc_mod = crucible_mod.main([
        "--work-dir",
        str(mod_work),
        "--receipt-path",
        str(mod_receipt),
    ])
    assert rc_mod == 0
    mod_payload = json.loads(capsys.readouterr().out)
    assert mod_payload["passed"] is True
    assert mod_payload["receipt_path"] == str(mod_receipt)
    assert mod_receipt.is_file()
