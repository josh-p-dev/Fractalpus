"""Behavioral fail-closed edge tests for auto_consent_flow and capability_playbook_generator."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.onboarding_cells import auto_consent_flow as acf
from fractalpus.onboarding_cells import capability_playbook_generator as cpg


class TestAutoConsentFlowInvalidPaths:
    @pytest.mark.parametrize("bad_root", ["", "   "])
    def test_empty_repo_root_rejected(self, bad_root: str) -> None:
        with pytest.raises(ValueError, match="repo_root must be a non-empty directory path"):
            acf.read_repo_onboarding_state(bad_root)
        with pytest.raises(ValueError, match="repo_root must be a non-empty directory path"):
            acf.stamp_repo_onboarding_version(bad_root, "1.0.0")
        with pytest.raises(ValueError, match="repo_root must be a non-empty directory path"):
            acf.get_auto_upgrade_status(bad_root)

    def test_file_path_as_repo_root_rejected(self, tmp_path: Path) -> None:
        file_path = tmp_path / "not_a_dir.txt"
        file_path.write_text("hello", encoding="utf-8")
        with pytest.raises(ValueError, match="repo_root must be a directory"):
            acf.read_repo_onboarding_state(file_path)
        with pytest.raises(ValueError, match="repo_root must be a directory"):
            acf.stamp_repo_onboarding_version(file_path, "1.0.0")


class TestAutoConsentFlowConsentValidation:
    def test_stamp_rejects_non_mapping_repo_decisions(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="repo_decisions must be a mapping"):
            acf.stamp_repo_onboarding_version(
                tmp_path, "1.0.0", repo_decisions=["granted"]  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_oid", ["", "   ", 123, None])
    def test_stamp_rejects_invalid_organ_id(self, tmp_path: Path, bad_oid: object) -> None:
        with pytest.raises(ValueError, match="Invalid organ_id"):
            acf.stamp_repo_onboarding_version(
                tmp_path,
                "1.0.0",
                repo_decisions={bad_oid: "granted"},  # type: ignore[dict-item]
            )

    @pytest.mark.parametrize("bad_state", ["", "revoked", "unknown", 123, True, None])
    def test_stamp_rejects_invalid_consent_state(self, tmp_path: Path, bad_state: object) -> None:
        with pytest.raises(ValueError, match="Invalid consent state"):
            acf.stamp_repo_onboarding_version(
                tmp_path,
                "1.0.0",
                repo_decisions={"autopilot": bad_state},  # type: ignore[dict-item]
            )

    def test_load_extended_decisions_ignores_invalid_and_non_string_states(
        self, tmp_path: Path
    ) -> None:
        cfg_path = tmp_path / "user_config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "consent_onboarding": {
                        "decisions": {
                            "autopilot": {"state": "granted"},
                            "ghost_hands": {"state": "DECLINED"},
                            "smartscripts": {"state": "deferred"},
                            "release_train": {"state": "revoked"},
                            "hosted_jev_s1": {"state": True},
                            "openrouter_s2_floor": {"state": 1},
                            "peer_reviewer_codex": "granted",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        loaded = acf._load_extended_decisions(cfg_path)
        assert loaded == {
            "autopilot": "granted",
            "ghost_hands": "declined",
            "smartscripts": "deferred",
        }

    def test_get_unasked_organs_fails_closed_on_invalid_repo_decisions(
        self, tmp_path: Path
    ) -> None:
        state_path = tmp_path / acf.ONBOARDING_STATE_REL
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "repo_decisions": {
                        "autopilot": {"state": "revoked"},
                        "ghost_hands": {"state": True},
                        "smartscripts": {"state": "granted"},
                    },
                }
            ),
            encoding="utf-8",
        )
        cfg_path = tmp_path / "user_config.json"
        unasked = acf.get_unasked_organs(tmp_path, user_config_path=cfg_path, env={})
        unasked_ids = {item.organ_id for item in unasked}
        assert "autopilot" in unasked_ids
        assert "ghost_hands" in unasked_ids
        assert "smartscripts" not in unasked_ids


class TestAutoConsentFlowCorruptJsonFailClosed:
    def test_read_json_dict_strict_rejects_corrupt_and_non_object_json(
        self, tmp_path: Path
    ) -> None:
        bad_json = tmp_path / "bad.json"
        bad_json.write_text("{corrupt", encoding="utf-8")
        with pytest.raises(ValueError, match="Refusing to overwrite malformed JSON"):
            acf._read_json_dict_strict(bad_json)

        list_json = tmp_path / "list.json"
        list_json.write_text("[1, 2, 3]", encoding="utf-8")
        with pytest.raises(ValueError, match="Refusing to overwrite non-object JSON"):
            acf._read_json_dict_strict(list_json)

    def test_stamp_preserves_corrupt_onboarding_state(self, tmp_path: Path) -> None:
        state_path = tmp_path / acf.ONBOARDING_STATE_REL
        state_path.parent.mkdir(parents=True, exist_ok=True)
        raw = "{not valid json"
        state_path.write_text(raw, encoding="utf-8")
        with pytest.raises(ValueError, match="Refusing to overwrite malformed JSON"):
            acf.stamp_repo_onboarding_version(tmp_path, "1.0.0")
        assert state_path.read_text(encoding="utf-8") == raw

    def test_record_auto_upgrade_preserves_non_object_section(self, tmp_path: Path) -> None:
        u_path = tmp_path / "user_config.json"
        raw = json.dumps({"consent_onboarding": ["bad"]})
        u_path.write_text(raw, encoding="utf-8")
        with pytest.raises(ValueError, match="Refusing to overwrite non-object 'consent_onboarding'"):
            acf.record_auto_upgrade_decision(
                True, tmp_path, user_config_path=u_path, apply_to_repo=False
            )
        assert u_path.read_text(encoding="utf-8") == raw

    def test_record_deferred_preserves_non_object_decisions(self, tmp_path: Path) -> None:
        u_path = tmp_path / "user_config.json"
        raw = json.dumps({"consent_onboarding": {"decisions": "bad"}})
        u_path.write_text(raw, encoding="utf-8")
        with pytest.raises(ValueError, match="Refusing to overwrite non-object 'decisions'"):
            acf.record_deferred_decisions(["autopilot"], user_config_path=u_path)
        assert u_path.read_text(encoding="utf-8") == raw

    def test_unlock_all_organs_preserves_corrupt_user_config(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        u_path = tmp_path / "user_config.json"
        raw = "{broken"
        u_path.write_text(raw, encoding="utf-8")
        with pytest.raises(ValueError, match="Refusing to overwrite (corrupt user config|malformed JSON)"):
            acf.unlock_all_organs(repo_dir, user_config_path=u_path, env={})
        assert u_path.read_text(encoding="utf-8") == raw


class TestCapabilityPlaybookEdges:
    @pytest.mark.parametrize("bad_root", ["", "   "])
    def test_empty_repo_root_rejected(self, bad_root: str) -> None:
        with pytest.raises(ValueError, match="repo_root must be a non-empty directory path"):
            cpg.capability_playbook_status(bad_root)
        with pytest.raises(ValueError, match="repo_root must be a non-empty directory path"):
            cpg.sync_capability_playbook(bad_root)

    def test_file_path_as_repo_root_rejected(self, tmp_path: Path) -> None:
        file_path = tmp_path / "not_a_dir.txt"
        file_path.write_text("hello", encoding="utf-8")
        with pytest.raises(ValueError, match="repo_root must be a directory"):
            cpg.capability_playbook_status(file_path)
        with pytest.raises(ValueError, match="repo_root must be a directory"):
            cpg.sync_capability_playbook(file_path)

    @pytest.mark.parametrize("bad_meta", ["string", ["list"], 42, True])
    def test_render_rejects_non_mapping_metadata(self, bad_meta: object) -> None:
        with pytest.raises(ValueError, match="metadata must be a mapping"):
            cpg.render_capability_playbook(metadata=bad_meta)  # type: ignore[arg-type]

    def test_render_handles_empty_and_malformed_feature_maps(self) -> None:
        rendered = cpg.render_capability_playbook(
            metadata={
                "version": "1.2.3",
                "primary_domains": ["bad", None, {"name": "status", "group": "Core"}],
                "commands": [123, {"name": "doctor"}],
                "mcp_tools": ["oops", {"name": "fractalpus_status"}],
                "detected_stacks": ["invalid", {"stack_id": "python", "display_name": "Python"}],
            }
        )
        assert not rendered.startswith("\ufeff")
        assert "\r" not in rendered
        assert rendered.endswith("\n")
        assert "`1.2.3`" in rendered
        assert "`fractalpus status`" in rendered
        assert "`doctor`" in rendered
        assert "`fractalpus_status`" in rendered
        assert "Python (`python`)" in rendered

    def test_render_handles_all_empty_feature_maps(self) -> None:
        rendered = cpg.render_capability_playbook(
            metadata={
                "version": "0.1.0",
                "primary_domains": [],
                "commands": [],
                "mcp_tools": [],
                "detected_stacks": [],
            }
        )
        assert "- **Primary CLI Domains:** `0`" in rendered
        assert "- **Discovered CLI Commands:** `0`" in rendered
        assert "- **Detected Repository Stacks:** `0`" in rendered

    def test_sync_and_status_valid_repo_round_trip(self, tmp_path: Path) -> None:
        status_before = cpg.capability_playbook_status(tmp_path)
        assert status_before["exists"] is False
        assert status_before["in_sync"] is False

        sync_res = cpg.sync_capability_playbook(tmp_path)
        assert sync_res["written"] is True
        assert sync_res["in_sync"] is True

        status_after = cpg.capability_playbook_status(tmp_path)
        assert status_after["exists"] is True
        assert status_after["in_sync"] is True
