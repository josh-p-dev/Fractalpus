"""Behavioral tests for fail-closed secret-leak and atomic schema migration guard."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.skill_prefs.schema_migration_guard import (
    SchemaMigrationReceipt,
    migrate_skill_prefs_safely,
    scan_secret_keys,
)
from fractalpus.skill_prefs.store import SecretValueError, save_skill_config


def _make_fake_sk() -> str:
    return "sk-" + "or-v1-" + "1234567890abcdef"


def _make_fake_ghp() -> str:
    return "ghp_" + "1234567890" + "abcdef123456"


def _make_fake_bearer() -> str:
    return "Bearer " + "eyJhbGciOiJIUzI1NiJ9." + "payloadpart"


def _make_fake_pem() -> str:
    return "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIE..."


class TestMigrateSkillPrefsSafely:
    def test_blocks_secret_values_without_modifying_existing_file(self, tmp_path: Path) -> None:
        prefs_path = tmp_path / "skill_prefs.json"
        original = {"schema_version": 1, "skills": {"podcast": {"onboarded": True, "config": {"tone": "calm"}}}}
        original_text = json.dumps(original, indent=2, sort_keys=True) + "\n"
        prefs_path.write_text(original_text, encoding="utf-8")

        bad_payload = {
            "schema_version": 1,
            "skills": {
                "podcast": {
                    "onboarded": True,
                    "config": {
                        "note": _make_fake_sk(),
                        "gh_ref": _make_fake_ghp(),
                        "auth_hdr": _make_fake_bearer(),
                        "key_blob": _make_fake_pem(),
                    },
                }
            },
        }
        receipt = migrate_skill_prefs_safely(prefs_path, bad_payload, target_version=2)

        assert isinstance(receipt, SchemaMigrationReceipt)
        assert receipt.migrated is False
        assert receipt.from_version == 1
        assert receipt.to_version == 2
        assert receipt.backup_path is None
        assert len(receipt.blocked_secret_keys) == 4
        assert prefs_path.read_text(encoding="utf-8") == original_text

    def test_blocks_sensitive_credential_key_names(self, tmp_path: Path) -> None:
        prefs_path = tmp_path / "skill_prefs.json"
        payload = {
            "schema_version": 1,
            "skills": {
                "status": {
                    "config": {
                        "openai_api_key": "placeholder-" + "value-123",
                        "client_secret": "not-for-" + "disk",
                    }
                }
            },
        }
        receipt = migrate_skill_prefs_safely(prefs_path, payload, target_version=2)

        assert receipt.migrated is False
        assert receipt.backup_path is None
        assert "skills.status.config.openai_api_key" in receipt.blocked_secret_keys
        assert "skills.status.config.client_secret" in receipt.blocked_secret_keys
        assert not prefs_path.exists()

    def test_atomic_v1_to_v2_upgrade_creates_verified_backup(self, tmp_path: Path) -> None:
        prefs_path = tmp_path / "skill_prefs.json"
        v1_doc = {
            "schema_version": 1,
            "skills": {"podcast": {"onboarded": True, "config": {"host_count": 2, "tone": "executive_brief"}}},
        }
        v1_bytes = (json.dumps(v1_doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
        prefs_path.write_bytes(v1_bytes)

        receipt = migrate_skill_prefs_safely(prefs_path, v1_doc, target_version=2)

        assert receipt.migrated is True
        assert receipt.from_version == 1
        assert receipt.to_version == 2
        assert receipt.blocked_secret_keys == ()
        assert receipt.backup_path is not None
        assert Path(receipt.backup_path).exists()
        assert Path(receipt.backup_path).read_bytes() == v1_bytes

        upgraded = json.loads(prefs_path.read_text(encoding="utf-8"))
        assert upgraded["schema_version"] == 2
        assert upgraded["migrated_from_version"] == 1
        assert upgraded["skills"]["podcast"]["config"]["tone"] == "executive_brief"

    def test_dotted_string_schema_version_preserves_format(self, tmp_path: Path) -> None:
        prefs_path = tmp_path / "skill_prefs.json"
        v1_doc = {"schema_version": "1.0", "skills": {"status": {"onboarded": False, "config": {}}}}
        prefs_path.write_text(json.dumps(v1_doc), encoding="utf-8")

        receipt = migrate_skill_prefs_safely(prefs_path, None, target_version=2)

        assert receipt.migrated is True
        assert receipt.from_version == 1
        assert receipt.to_version == 2
        upgraded = json.loads(prefs_path.read_text(encoding="utf-8"))
        assert upgraded["schema_version"] == "2.0"
        assert upgraded["migrated_from_version"] == 1

    def test_fails_closed_on_corrupt_truncated_json(self, tmp_path: Path) -> None:
        prefs_path = tmp_path / "skill_prefs.json"
        corrupt_text = '{"schema_version": 1, "skills": {'
        prefs_path.write_text(corrupt_text, encoding="utf-8")

        receipt = migrate_skill_prefs_safely(
            prefs_path,
            {"schema_version": 2, "skills": {}},
            target_version=2,
        )

        assert receipt.migrated is False
        assert receipt.backup_path is None
        assert prefs_path.read_text(encoding="utf-8") == corrupt_text

    def test_fails_closed_on_non_object_json_root(self, tmp_path: Path) -> None:
        prefs_path = tmp_path / "skill_prefs.json"
        prefs_path.write_text('["not", "an", "object"]', encoding="utf-8")

        receipt = migrate_skill_prefs_safely(prefs_path, {"schema_version": 2, "skills": {}}, target_version=2)

        assert receipt.migrated is False
        assert receipt.backup_path is None
        assert prefs_path.read_text(encoding="utf-8") == '["not", "an", "object"]'

    def test_rolls_back_when_atomic_write_fails(self, tmp_path: Path) -> None:
        prefs_path = tmp_path / "skill_prefs.json"
        v1_text = json.dumps({"schema_version": 1, "skills": {"podcast": {"config": {"tone": "calm"}}}})
        prefs_path.write_text(v1_text, encoding="utf-8")

        with patch(
            "fractalpus.skill_prefs.schema_migration_guard.atomic_write_json",
            side_effect=OSError("simulated disk failure"),
        ):
            receipt = migrate_skill_prefs_safely(
                prefs_path,
                {"schema_version": 2, "skills": {"podcast": {"config": {"tone": "roast"}}}},
                target_version=2,
            )

        assert receipt.migrated is False
        assert receipt.backup_path is not None
        assert Path(receipt.backup_path).read_text(encoding="utf-8") == v1_text
        assert prefs_path.read_text(encoding="utf-8") == v1_text

    def test_scan_secret_keys_ignores_safe_preferences(self) -> None:
        safe = {
            "schema_version": 1,
            "skills": {"podcast": {"onboarded": True, "config": {"tone": "executive_brief", "max_tokens": 500}}},
        }
        assert scan_secret_keys(safe) == ()

    def test_invalid_target_version_raises(self, tmp_path: Path) -> None:
        prefs_path = tmp_path / "skill_prefs.json"
        with pytest.raises(ValueError, match="positive integer"):
            migrate_skill_prefs_safely(prefs_path, {}, target_version=0)
        with pytest.raises(ValueError, match="positive integer"):
            migrate_skill_prefs_safely(prefs_path, {}, target_version=True)

    def test_store_save_skill_config_uses_migration_guard(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "repo"
        (repo_dir / ".git" / "info").mkdir(parents=True)

        save_skill_config("podcast", {"tone": "executive_brief"}, scope="repo", repo_root=repo_dir)
        prefs_path = repo_dir / ".ops" / "skill_prefs.json"
        assert prefs_path.exists()

        with pytest.raises(SecretValueError):
            save_skill_config(
                "podcast",
                {"api_key": "dummy-" + "secret-123"},
                scope="repo",
                repo_root=repo_dir,
            )

        saved = json.loads(prefs_path.read_text(encoding="utf-8"))
        assert saved["skills"]["podcast"]["config"]["tone"] == "executive_brief"
        assert "api_key" not in saved["skills"]["podcast"]["config"]
