"""Behavioral tests for WL-3 clean-room fresh-repo Overdrive acceptance gate (#7250)."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.doctor_cells.config_policy import (
    CELL_CHECKS,
    audit_overdrive_config_policy,
)
from scripts.clean_room_acceptance import (
    _check_overdrive_consent_onboarding,
    _check_zero_orphan_hygiene,
    run_overdrive_acceptance_checks,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def test_overdrive_policy_unconfigured_repo_has_no_false_failure(tmp_path: Path) -> None:
    audit = audit_overdrive_config_policy(tmp_path)
    assert audit["ok"] is True
    assert audit["configured"] is False
    assert audit["consent_state"] == "unconfigured"
    assert audit["violations"] == []

    check = CELL_CHECKS["config.overdrive_policy"](tmp_path, {"apply_fix": False})
    assert check["status"] == "ok"


def test_overdrive_policy_valid_consented_config_passes(tmp_path: Path) -> None:
    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {
            "overdrive": {
                "enabled": True,
                "mode": "standard",
                "consent_required": True,
                "consent_granted": True,
            }
        },
    )
    audit = audit_overdrive_config_policy(tmp_path)
    assert audit["ok"] is True
    assert audit["configured"] is True
    assert audit["enabled"] is True
    assert audit["consent_state"] == "granted"
    assert audit["violations"] == []

    check = CELL_CHECKS["config.overdrive_policy"](tmp_path, {"apply_fix": False})
    assert check["status"] == "ok"


def test_overdrive_policy_detects_missing_consent_violation(tmp_path: Path) -> None:
    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {
            "overdrive": {
                "enabled": True,
                "consent_required": True,
                "consent_granted": False,
            }
        },
    )
    audit = audit_overdrive_config_policy(tmp_path)
    assert audit["ok"] is False
    assert audit["consent_state"] == "required_pending"
    assert audit["violations"]

    check = CELL_CHECKS["config.overdrive_policy"](tmp_path, {"apply_fix": False})
    assert check["status"] == "error"


def test_overdrive_policy_detects_invalid_types(tmp_path: Path) -> None:
    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {"overdrive": {"enabled": "yes", "mode": ""}},
    )
    audit = audit_overdrive_config_policy(tmp_path)
    assert audit["ok"] is False
    assert len(audit["violations"]) == 2


def test_consent_onboarding_checks_fresh_repo_states(tmp_path: Path) -> None:
    clean_res = _check_overdrive_consent_onboarding(tmp_path)
    assert clean_res["status"] == "passed"
    assert clean_res["executed"] is True
    assert clean_res["consent_state"] == "unconfigured"

    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {"overdrive": {"enabled": True, "consent_required": True, "consent_granted": False}},
    )
    blocked_res = _check_overdrive_consent_onboarding(tmp_path)
    assert blocked_res["status"] == "failed"
    assert blocked_res["consent_state"] == "required_pending"

    _write_json(
        tmp_path / ".ops" / "fractalpus.json",
        {"overdrive": {"enabled": True, "consent_required": True, "consent_granted": True}},
    )
    ok_res = _check_overdrive_consent_onboarding(tmp_path)
    assert ok_res["status"] == "passed"
    assert ok_res["consent_state"] == "granted"


def test_zero_orphan_hygiene_detects_and_ignores_git_dir(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "ignored.tmp").write_text("x", encoding="utf-8")
    (tmp_path / "README.md").write_text("ok\n", encoding="utf-8")

    clean_res = _check_zero_orphan_hygiene(tmp_path)
    assert clean_res["status"] == "passed"
    assert clean_res["orphan_count"] == 0

    (tmp_path / "leftover~").write_text("tilde", encoding="utf-8")
    (tmp_path / "artifact.tmp").write_text("tmp", encoding="utf-8")
    dirty_res = _check_zero_orphan_hygiene(tmp_path)
    assert dirty_res["status"] == "failed"
    assert dirty_res["orphan_count"] == 2
    assert "leftover~" in dirty_res["orphans"]
    assert "artifact.tmp" in dirty_res["orphans"]


def test_run_overdrive_acceptance_checks_honest_skipped_receipts(tmp_path: Path) -> None:
    result = run_overdrive_acceptance_checks(repo_dir=tmp_path, fp_cli=None)
    assert result["status"] == "passed"
    assert result["executed_count"] == 2
    assert result["skipped_count"] == 3
    assert result["failed_count"] == 0
    assert result["checks"]["status"]["status"] == "skipped_unavailable"
    assert result["checks"]["doctor"]["status"] == "skipped_unavailable"
    assert result["checks"]["native_cutover"]["status"] == "skipped_unavailable"
    assert result["checks"]["consent_onboarding"]["status"] == "passed"
    assert result["checks"]["zero_orphan_hygiene"]["status"] == "passed"
