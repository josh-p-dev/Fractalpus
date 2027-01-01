"""Tests for DO-2 downstream role & faculty sync bundle export/import."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.faculty_formation.clusterer import FrictionEpisode
from fractalpus.faculty_formation.proposer import build_sync_descriptor, propose_faculty
from fractalpus.roles.downstream_role_sync import (
    RoleSyncBlockedError,
    export_role_bundle,
    import_role_bundle,
    main,
)
from fractalpus.roles.registry import RoleSpecV1, parse_role_markdown

_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
_FUTURE_EXP = (_NOW + timedelta(days=30)).isoformat().replace("+00:00", "Z")
_PAST_EXP = (_NOW - timedelta(days=1)).isoformat().replace("+00:00", "Z")


def _make_clean_role(
    role_id: str = "clean-reviewer",
    *,
    state: str = "ACTIVE",
    reason: str = "Verified clean reviewer role for downstream sync.",
    expiry_utc: str = _FUTURE_EXP,
    body: str = "Review changes carefully and verify tests before approval.",
) -> RoleSpecV1:
    return RoleSpecV1(
        role_id=role_id,
        version="1.0.0",
        origin="repo",
        base_role="reviewer",
        domain_globs=("src/**/*.py",),
        stack_signals=("python",),
        trigger_signals=("review",),
        state=state,
        reason=reason,
        expiry_utc=expiry_utc,
        body=body,
    )


def test_export_blocks_draft_role_and_writes_nothing(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    draft_role = _make_clean_role("draft-role", state="DRAFT")

    with pytest.raises(RoleSyncBlockedError) as exc_info:
        export_role_bundle([draft_role], bundle_dir, now_utc=_NOW)

    assert exc_info.value.exported == 0
    assert any("state_not_active:DRAFT" in v for v in exc_info.value.violations)
    assert not bundle_dir.exists()


def test_export_blocks_secret_tainted_role(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    fake_secret = "sk" + "-" + "abcDEF1234567890"
    secret_role = _make_clean_role("secret-role", body=f"Use token {fake_secret} for checks.")

    with pytest.raises(RoleSyncBlockedError) as exc_info:
        export_role_bundle([secret_role], bundle_dir, now_utc=_NOW)

    assert exc_info.value.exported == 0
    assert any("bucket_a_secret" in v for v in exc_info.value.violations)
    assert not bundle_dir.exists()


def test_export_blocks_local_path_tainted_role(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    win_path = "C:" + "\\" + "Temp" + "\\" + "notes.txt"
    mac_path = "/" + "Us" + "ers/" + "alice/repo"
    win_role = _make_clean_role("win-role", body=f"Inspect {win_path} before finishing.")
    mac_role = _make_clean_role("mac-role", body=f"Inspect {mac_path} before finishing.")

    with pytest.raises(RoleSyncBlockedError) as exc_info:
        export_role_bundle([win_role, mac_role], bundle_dir, now_utc=_NOW)

    assert exc_info.value.exported == 0
    assert any("windows_drive_path" in v for v in exc_info.value.violations)
    assert any("macos_home_path" in v for v in exc_info.value.violations)
    assert not bundle_dir.exists()


def test_export_blocks_expired_role(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    expired_role = _make_clean_role("expired-role", expiry_utc=_PAST_EXP)

    with pytest.raises(RoleSyncBlockedError) as exc_info:
        export_role_bundle([expired_role], bundle_dir, now_utc=_NOW)

    assert exc_info.value.exported == 0
    assert any("expired_role" in v for v in exc_info.value.violations)
    assert not bundle_dir.exists()


def test_export_blocks_missing_reason(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    no_reason_role = _make_clean_role("no-reason-role", reason="   ")

    with pytest.raises(RoleSyncBlockedError) as exc_info:
        export_role_bundle([no_reason_role], bundle_dir, now_utc=_NOW)

    assert exc_info.value.exported == 0
    assert any("missing_reason" in v for v in exc_info.value.violations)
    assert not bundle_dir.exists()


def test_active_clean_role_exports_and_imports(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    target_dir = tmp_path / "target_roles"
    clean_role = _make_clean_role("clean-reviewer")

    export_res = export_role_bundle(
        [clean_role],
        bundle_dir,
        bundle_id="bundle-001",
        now_utc=_NOW,
    )
    assert export_res.exported == 1
    assert export_res.bundle_id == "bundle-001"
    manifest = json.loads(Path(export_res.manifest_path).read_text(encoding="utf-8"))
    assert manifest["read_only"] is True
    assert manifest["exported_count"] == 1
    assert "roles/clean-reviewer.md" in manifest["rollback_metadata"]["file_hashes"]

    import_res = import_role_bundle(bundle_dir, target_dir, now_utc=_NOW)
    assert import_res.imported == ("clean-reviewer",)
    assert import_res.skipped_existing == ()
    assert import_res.blocked == ()

    imported_file = target_dir / "clean-reviewer.md"
    assert imported_file.is_file()
    parsed = parse_role_markdown(imported_file.read_text(encoding="utf-8"), source_path=imported_file)
    assert parsed.role_id == "clean-reviewer"
    assert parsed.state == "ACTIVE"


def test_import_preserves_user_edited_role_unless_force(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    target_dir = tmp_path / "target_roles"
    target_dir.mkdir(parents=True)
    clean_role = _make_clean_role("clean-reviewer")
    export_role_bundle([clean_role], bundle_dir, now_utc=_NOW)

    local_file = target_dir / "clean-reviewer.md"
    local_edited_text = "---\nrole_id: clean-reviewer\nstate: ACTIVE\n---\n\nLocal custom edit.\n"
    local_file.write_text(local_edited_text, encoding="utf-8")

    res_no_force = import_role_bundle(bundle_dir, target_dir, force=False, now_utc=_NOW)
    assert res_no_force.imported == ()
    assert res_no_force.skipped_existing == ("clean-reviewer",)
    assert local_file.read_text(encoding="utf-8") == local_edited_text

    res_force = import_role_bundle(bundle_dir, target_dir, force=True, now_utc=_NOW)
    assert res_force.imported == ("clean-reviewer",)
    assert res_force.skipped_existing == ()
    assert "Local custom edit." not in local_file.read_text(encoding="utf-8")
    assert "clean-reviewer" in res_force.rollback_metadata["previous_hashes"]


def test_cli_import_with_and_without_force(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bundle_dir = tmp_path / "bundle"
    target_dir = tmp_path / "target_roles"
    target_dir.mkdir(parents=True)
    future_exp = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat().replace("+00:00", "Z")
    clean_role = _make_clean_role("cli-role", expiry_utc=future_exp)
    export_role_bundle([clean_role], bundle_dir)

    local_file = target_dir / "cli-role.md"
    local_edited = "---\nrole_id: cli-role\nstate: ACTIVE\n---\n\nKeep me.\n"
    local_file.write_text(local_edited, encoding="utf-8")

    rc_skip = main([
        "import",
        "--bundle-dir",
        str(bundle_dir),
        "--target-roles-dir",
        str(target_dir),
    ])
    assert rc_skip == 0
    out_skip = json.loads(capsys.readouterr().out)
    assert out_skip["skipped_existing"] == ["cli-role"]
    assert local_file.read_text(encoding="utf-8") == local_edited

    rc_force = main([
        "import",
        "--bundle-dir",
        str(bundle_dir),
        "--target-roles-dir",
        str(target_dir),
        "--force",
    ])
    assert rc_force == 0
    out_force = json.loads(capsys.readouterr().out)
    assert out_force["imported"] == ["cli-role"]
    assert "Keep me." not in local_file.read_text(encoding="utf-8")


def test_proposer_emits_sync_descriptor_on_approved_promotion() -> None:
    episodes = [
        FrictionEpisode(
            episode_id=f"ep-{idx}",
            domain="testing",
            signature="flaky-import-order",
            summary="Import order flakiness during parallel test runs.",
            verified=True,
            wave_id=f"wave-{idx}",
        )
        for idx in range(3)
    ]
    result = propose_faculty(episodes, min_episodes=3, now_utc=_NOW)
    assert result.status == "faculty_proposed"
    assert result.faculty is not None
    assert "sync_descriptor" in result.faculty.metadata

    desc = result.faculty.metadata["sync_descriptor"]
    assert desc["kind"] == "faculty_sync_descriptor"
    assert desc["read_only"] is True
    assert desc["faculty_id"] == result.faculty.faculty_id
    assert desc["rollback_metadata"]["faculty_sha256"]
    assert build_sync_descriptor(result.faculty) == desc
