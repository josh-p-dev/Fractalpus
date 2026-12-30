"""Behavioral tests for #4506: Auto-Run Consent Onboarding & Playbook Sync across all 4 seams."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.onboarding.consent_discovery import (
    ORGAN_IDS,
    record_consent_decisions,
)
from fractalpus.onboarding_cells.auto_consent_flow import (
    PENDING_MARKER_REL,
    clear_marker_if_all_decided,
    detect_local_organ_signals,
    get_auto_upgrade_status,
    get_unasked_organs,
    read_pending_consent_marker,
    record_auto_upgrade_decision,
    run_auto_consent_seam,
    unlock_all_organs,
    write_pending_consent_marker,
)
from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    run_downstream_auto_upgrade,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_hook_module(name: str, rel_path: str) -> Any:
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "downstream_repo"
    (repo / ".ops").mkdir(parents=True)
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"auto_upgrade": {"enabled": False}}),
        encoding="utf-8",
    )
    user_cfg = tmp_path / "user_home" / ".fractalpus" / "config.json"
    return repo, user_cfg


def test_seam1_init_non_interactive_syncs_playbook_and_writes_marker(tmp_path: Path) -> None:
    repo, user_cfg = _make_repo(tmp_path)
    fake_or_key = "sk-" + "or-test-secret-value-never-leak"
    res = run_auto_consent_seam(
        repo,
        seam="init",
        non_interactive=True,
        installed_version="5.6.2",
        user_config_path=user_cfg,
        env={"OPENROUTER_API_KEY": fake_or_key},
    )
    assert res["mode"] == "deferred_marker"
    assert (repo / ".ops" / "CAPABILITY_PLAYBOOK.md").is_file()

    marker = read_pending_consent_marker(repo)
    assert marker["reason"] == "init_non_interactive"
    assert marker["installed_version"] == "5.6.2"
    assert marker["auto_upgrade_unasked"] is True
    organ_ids = {item["organ_id"] for item in marker["unasked_organs"]}
    assert organ_ids == set(ORGAN_IDS)
    # Never leak secret values into the marker
    raw_marker = (repo / PENDING_MARKER_REL).read_text(encoding="utf-8")
    assert fake_or_key not in raw_marker
    assert "OPENROUTER_API_KEY detected" in raw_marker


def test_seam1_init_interactive_unlocks_all_and_clears_marker(tmp_path: Path) -> None:
    repo, user_cfg = _make_repo(tmp_path)
    # Seed a stale marker first
    write_pending_consent_marker(repo, reason="init_non_interactive", user_config_path=user_cfg)
    assert (repo / PENDING_MARKER_REL).is_file()

    printed: list[str] = []
    answers = iter(["all", "y"])
    res = run_auto_consent_seam(
        repo,
        seam="init",
        interactive_override=True,
        installed_version="5.6.2",
        user_config_path=user_cfg,
        input_fn=lambda _prompt: next(answers),
        print_fn=printed.append,
        env={"JEV_API_KEY": "jev_secret_never_leak"},
    )
    assert res["mode"] == "interactive"
    assert res["consent"]["prompted"] is True
    assert set(ORGAN_IDS).issubset(res["consent"]["decided_organs"])
    assert all(v == "granted" for v in res["consent"]["decided_organs"].values())
    assert res["consent"]["auto_upgrade_set"] is True
    assert not (repo / PENDING_MARKER_REL).exists()
    assert (repo / ".ops" / "CAPABILITY_PLAYBOOK.md").is_file()
    assert get_unasked_organs(repo, user_config_path=user_cfg) == []
    assert get_auto_upgrade_status(repo, user_config_path=user_cfg)["enabled"] is True

    # Never leak raw key value in printed switchboard
    joined = "\n".join(printed)
    assert "jev_secret_never_leak" not in joined
    assert "JEV_API_KEY detected" in joined


def test_seam1_interactive_eof_gracefully_defers_marker(tmp_path: Path) -> None:
    repo, user_cfg = _make_repo(tmp_path)

    def _raise_eof(_prompt: str) -> str:
        raise EOFError

    res = run_auto_consent_seam(
        repo,
        seam="init",
        interactive_override=True,
        user_config_path=user_cfg,
        input_fn=_raise_eof,
        print_fn=lambda _msg: None,
    )
    assert res["consent"]["interrupted"] is True
    assert (repo / PENDING_MARKER_REL).is_file()


def test_seam2_upgrade_incremental_only_asks_unasked_organs(tmp_path: Path) -> None:
    repo, user_cfg = _make_repo(tmp_path)
    decided_ids = list(ORGAN_IDS[:4])
    new_ids = list(ORGAN_IDS[4:])
    record_consent_decisions(
        {oid: ("granted" if idx % 2 == 0 else "declined") for idx, oid in enumerate(decided_ids)},
        user_config_path=user_cfg,
        repo_root=repo,
    )
    record_auto_upgrade_decision(False, repo, user_config_path=user_cfg, apply_to_repo=True)

    # Non-TTY upgrade marker should ONLY include the 2 unasked organs
    res = run_auto_consent_seam(
        repo,
        seam="upgrade",
        non_interactive=True,
        previous_version="5.5.1",
        installed_version="5.6.2",
        user_config_path=user_cfg,
    )
    assert res["mode"] == "deferred_marker"
    marker = read_pending_consent_marker(repo)
    assert marker["previous_version"] == "5.5.1"
    assert marker["installed_version"] == "5.6.2"
    assert marker["auto_upgrade_unasked"] is False
    marker_ids = {item["organ_id"] for item in marker["unasked_organs"]}
    assert marker_ids == set(new_ids)

    # Interactive upgrade should only prompt for the 2 unasked organs (never re-nag decided)
    printed: list[str] = []
    answers = iter(["all"])
    res_int = run_auto_consent_seam(
        repo,
        seam="upgrade",
        interactive_override=True,
        user_config_path=user_cfg,
        input_fn=lambda _prompt: next(answers),
        print_fn=printed.append,
    )
    decided_keys = set(res_int["consent"]["decided_organs"])
    assert set(new_ids).issubset(decided_keys)
    assert decided_keys.isdisjoint(decided_ids)
    assert not (repo / PENDING_MARKER_REL).exists()

    # Running again now must be completely silent (zero nag!)
    res_again = run_auto_consent_seam(
        repo,
        seam="upgrade",
        interactive_override=True,
        user_config_path=user_cfg,
        input_fn=lambda _prompt: pytest.fail("should not prompt when all organs decided"),
        print_fn=lambda _msg: None,
    )
    assert res_again["consent"]["prompted"] is False


def test_seam3_background_auto_upgrade_syncs_playbook_and_marker(tmp_path: Path) -> None:
    repo, user_cfg = _make_repo(tmp_path)
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"auto_upgrade": {"enabled": True, "check_interval_minutes": 15}}),
        encoding="utf-8",
    )
    receipt = run_downstream_auto_upgrade(
        repo_root=repo,
        user_config_path=user_cfg,
        state_dir=repo / ".ops",
        installed_version="5.5.1",
        fetch_fn=lambda **_kw: {
            "ok": True,
            "not_modified": False,
            "tag": "v5.6.2",
            "version": "5.6.2",
            "etag": '"etag-1"',
            "wheel_sha256_verified": True,
        },
        upgrade_runner=lambda _ref, **_kw: {
            "ok": True,
            "changed": True,
            "installed_version": "5.6.2",
            "canary_ok": True,
            "rolled_back": False,
            "wheel_sha256_verified": True,
        },
    )
    assert receipt["status"] == "upgraded"
    assert (repo / ".ops" / "CAPABILITY_PLAYBOOK.md").is_file()
    marker = read_pending_consent_marker(repo)
    assert marker["reason"] == "auto_upgrade"
    assert marker["previous_version"] == "5.5.1"
    assert marker["installed_version"] == "5.6.2"
    unasked_ids = {item["organ_id"] for item in marker["unasked_organs"]}
    assert "autopilot" in unasked_ids
    assert len(marker["unasked_organs"]) >= 6


def test_seam4_session_start_emits_due_notice_and_clears_after_unlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, user_cfg = _make_repo(tmp_path)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))
    fake_or_key = "sk-" + "or-test-secret-do-not-print"
    fake_jev_key = "jev_" + "test_secret_do-not-print"
    monkeypatch.setenv("OPENROUTER_API_KEY", fake_or_key)
    monkeypatch.setenv("JEV_API_KEY", fake_jev_key)

    ss_mod = _load_hook_module("_test_ss_4506", "hooks/session_start.py")
    notice = ss_mod._read_pending_consent_onboarding_notice(repo, repo / ".ops")
    assert "[CONSENT_ONBOARDING_DUE]" in notice
    assert "unlock all" in notice
    assert "OPENROUTER_API_KEY detected" in notice
    assert "JEV_API_KEY detected" in notice
    assert fake_or_key not in notice
    assert fake_jev_key not in notice

    # Write marker and verify session_start_consent_and_memory.py also surfaces it
    write_pending_consent_marker(repo, reason="init_non_interactive", user_config_path=user_cfg)
    cm_mod = _load_hook_module("_test_cm_4506", "hooks/session_start_consent_and_memory.py")
    cm_notice = cm_mod._read_pending_consent_onboarding_notice(repo)
    assert "[CONSENT_ONBOARDING_DUE]" in cm_notice

    # Unlock all organs -> clears marker and silences both hooks
    unlock_res = unlock_all_organs(repo, enable_auto_upgrade=True, user_config_path=user_cfg)
    assert unlock_res["ok"] is True
    assert unlock_res["marker_cleared"] is True
    assert not (repo / PENDING_MARKER_REL).exists()

    assert ss_mod._read_pending_consent_onboarding_notice(repo, repo / ".ops") == ""
    assert cm_mod._read_pending_consent_onboarding_notice(repo) == ""


def test_clear_marker_if_all_decided_partial_keeps_marker(tmp_path: Path) -> None:
    repo, user_cfg = _make_repo(tmp_path)
    write_pending_consent_marker(repo, reason="upgrade_non_interactive", user_config_path=user_cfg)
    record_consent_decisions(
        {ORGAN_IDS[0]: "granted"},
        user_config_path=user_cfg,
        repo_root=repo,
    )
    assert clear_marker_if_all_decided(repo, user_config_path=user_cfg) is False
    assert (repo / PENDING_MARKER_REL).is_file()

    record_consent_decisions(
        {oid: "declined" for oid in ORGAN_IDS[1:]},
        user_config_path=user_cfg,
        repo_root=repo,
    )
    record_auto_upgrade_decision(False, repo, user_config_path=user_cfg, apply_to_repo=True)
    assert clear_marker_if_all_decided(repo, user_config_path=user_cfg) is True
    assert not (repo / PENDING_MARKER_REL).exists()


def test_detect_local_organ_signals_no_secret_leak(tmp_path: Path) -> None:
    repo, _ = _make_repo(tmp_path)
    fake_or_key = "sk-" + "or-super-secret"
    sigs = detect_local_organ_signals(
        repo,
        env={"OPENROUTER_API_KEY": fake_or_key, "JEV_API_KEY": ""},
    )
    assert sigs["openrouter_s2_floor"]["detected"] is True
    assert sigs["hosted_jev_s1"]["detected"] is False
    assert fake_or_key not in json.dumps(sigs)
