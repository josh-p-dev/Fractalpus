"""Behavioral tests for downstream post-upgrade consent discovery & autopilot activation cure.

Simulates a realistic downstream repository upgraded from v5.6.2 -> v5.9.1 on a host
where ~/.fractalpus/config.json ALREADY has prior global consent decisions from Repo A.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.onboarding.consent_discovery import ORGAN_IDS, discover_organs
from fractalpus.onboarding_cells.auto_consent_flow import (
    get_unasked_organs,
    read_repo_onboarding_state,
    stamp_repo_onboarding_version,
    unlock_all_organs,
)
from fractalpus.onboarding_cells.profile_activation import (
    activate_profile_capabilities,
    run_non_destructive_capability_migration,
)
from hooks import session_start


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _seed_legacy_global_6_organs(user_cfg_path: Path, *, unlock_all_granted: bool = False) -> None:
    legacy_six = (
        "openrouter_s2_floor",
        "hosted_jev_s1",
        "peer_reviewer_codex",
        "native_blood_hooks",
        "brownfield_intent_recovery",
        "cross_project_federation",
    )
    section: dict = {
        "schema_version": "1.0",
        "auto_upgrade_decided": True,
        "auto_upgrade_enabled": True,
        "decisions": {
            oid: {"state": "granted", "decided_utc": "2026-01-01T00:00:00Z", "actor": "user", "harness": "antigravity"}
            for oid in legacy_six
        },
    }
    if unlock_all_granted:
        section["unlock_all_granted"] = True
    _write_json(user_cfg_path, {"consent_onboarding": section})


def test_profile_activation_wires_ghost_hands_and_autopilot_for_high_profile(tmp_path: Path) -> None:
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"
    _write_json(user_cfg, {})
    cfg = {"autonomy_profile": "high"}
    updated, activations = activate_profile_capabilities(cfg, profile="high", user_config_path=user_cfg)
    assert updated["autopilot"]["enabled"] is True
    assert updated["ghost_hands"]["enabled"] is True
    cap_names = {a["capability"] for a in activations}
    assert "autopilot" in cap_names
    assert "ghost_hands" in cap_names


def test_standing_unlock_all_auto_enables_autopilot_and_ghost_hands_on_upgrade_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"
    _seed_legacy_global_6_organs(user_cfg, unlock_all_granted=True)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))

    repo = tmp_path / "downstream_repo"
    ops_dir = repo / ".ops"
    _write_json(ops_dir / "fractalpus.json", {"autonomy_profile": "balanced", "autopilot": {"enabled": False}})

    report = run_non_destructive_capability_migration(
        repo,
        dry_run=False,
        user_config_path=user_cfg,
        installed_version="5.9.1",
    )
    assert report["changed"] is True
    saved_cfg = json.loads((ops_dir / "fractalpus.json").read_text(encoding="utf-8"))
    assert saved_cfg["autopilot"]["enabled"] is True
    assert saved_cfg["ghost_hands"]["enabled"] is True

    notice = session_start._read_pending_consent_onboarding_notice(repo, ops_dir)
    assert "[POST_UPGRADE_ACTIVATED v5.9.1]" in notice
    assert "autopilot" in notice


def test_downstream_repo_surfaces_consent_onboarding_due_despite_global_legacy_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"
    _seed_legacy_global_6_organs(user_cfg, unlock_all_granted=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))

    repo = tmp_path / "downstream_repo"
    ops_dir = repo / ".ops"
    _write_json(ops_dir / "fractalpus.json", {"autonomy_profile": "balanced", "autopilot": {"enabled": False}})
    stamp_repo_onboarding_version(repo, version="5.6.2")

    assert {"autopilot", "ghost_hands", "smartscripts", "release_train"}.issubset(set(ORGAN_IDS))
    unasked = get_unasked_organs(repo, user_config_path=user_cfg, installed_version="5.9.1")
    unasked_ids = {u.organ_id for u in unasked}
    assert "autopilot" in unasked_ids
    assert "ghost_hands" in unasked_ids

    notice = session_start._read_pending_consent_onboarding_notice(repo, ops_dir)
    assert "[CONSENT_ONBOARDING_DUE]" in notice
    assert "[autopilot]" in notice
    assert "[ghost_hands]" in notice


def test_unlock_all_activates_local_organs_and_silences_session_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"
    _seed_legacy_global_6_organs(user_cfg, unlock_all_granted=False)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))

    repo = tmp_path / "downstream_repo"
    ops_dir = repo / ".ops"
    _write_json(ops_dir / "fractalpus.json", {"autonomy_profile": "balanced", "autopilot": {"enabled": False}})
    stamp_repo_onboarding_version(repo, version="5.6.2")

    res = unlock_all_organs(repo, user_config_path=user_cfg, installed_version="5.9.1")
    assert res["ok"] is True
    assert "autopilot" in res["activated_local_organs"]
    assert "ghost_hands" in res["activated_local_organs"]
    assert res["last_onboarded_version"] == "5.9.1"

    saved_cfg = json.loads((ops_dir / "fractalpus.json").read_text(encoding="utf-8"))
    assert saved_cfg["autopilot"]["enabled"] is True
    assert saved_cfg["ghost_hands"]["enabled"] is True
    assert saved_cfg["smartscripts"]["worktree_sharing"]["enabled"] is True

    state = read_repo_onboarding_state(repo)
    assert state["last_onboarded_version"] == "5.9.1"

    # Session 2+ must be 100% silent for this repo at the onboarded version!
    assert get_unasked_organs(repo, user_config_path=user_cfg, installed_version="5.9.1") == []
    notice_s2 = session_start._read_pending_consent_onboarding_notice(repo, ops_dir)
    assert "[CONSENT_ONBOARDING_DUE]" not in notice_s2


def test_explicit_user_opt_outs_are_never_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_cfg = tmp_path / "home" / ".fractalpus" / "config.json"
    _write_json(
        user_cfg,
        {
            "consent_onboarding": {
                "schema_version": "1.0",
                "unlock_all_granted": True,
                "decisions": {
                    "autopilot": {"state": "declined", "decided_utc": "2026-01-01T00:00:00Z"},
                },
            }
        },
    )
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))

    repo = tmp_path / "downstream_repo"
    ops_dir = repo / ".ops"
    _write_json(
        ops_dir / "fractalpus.json",
        {
            "autonomy_profile": "high",
            "user_opt_outs": {"ghost_hands": True},
        },
    )

    run_non_destructive_capability_migration(
        repo,
        dry_run=False,
        user_config_path=user_cfg,
        installed_version="5.9.1",
    )
    saved_cfg = json.loads((ops_dir / "fractalpus.json").read_text(encoding="utf-8"))
    assert saved_cfg.get("autopilot", {}).get("enabled") is not True
    assert saved_cfg.get("ghost_hands", {}).get("enabled") is not True

    unlock_all_organs(repo, user_config_path=user_cfg, installed_version="5.9.1")
    saved_cfg2 = json.loads((ops_dir / "fractalpus.json").read_text(encoding="utf-8"))
    assert saved_cfg2.get("autopilot", {}).get("enabled") is not True
    assert saved_cfg2.get("ghost_hands", {}).get("enabled") is not True

    statuses = {s.organ_id: s for s in discover_organs(repo, user_config_path=user_cfg)}
    assert statuses["autopilot"].configured is False
    assert statuses["ghost_hands"].configured is False
