"""Tests for CL-3 (#9299): downstream claude -p auto-detection, consent-gated setup & WHAT/HOW/WHY."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from fractalpus.commands.cli_cells import init_cell, jev_ci_peer_cell
from fractalpus.commands.cli_cells._doctor_checks_extra import _check_claude_p_sniper
from fractalpus.onboarding import consent_discovery


def _make_fake_claude(base_dir: Path, rel: str) -> Path:
    exe = base_dir / rel
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text("#!/bin/sh\necho fake\n", encoding="utf-8")
    return exe


def test_discover_local_claude_cli_finds_dot_local_bin_exe(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    exe = _make_fake_claude(fake_home, ".local/bin/claude.exe")
    found = consent_discovery.discover_local_claude_cli(
        env={"PATH": ""},
        home_dir=fake_home,
    )
    assert found == str(exe)


def test_discover_local_claude_cli_quiet_when_absent(tmp_path: Path) -> None:
    fake_home = tmp_path / "empty_home"
    fake_home.mkdir()
    with patch("shutil.which", return_value=None):
        found = consent_discovery.discover_local_claude_cli(
            env={"PATH": ""},
            home_dir=fake_home,
        )
    assert found is None


def test_consent_discovery_emits_recommended_only_when_detected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    user_cfg = tmp_path / "user" / "config.json"

    with patch.object(consent_discovery, "discover_local_claude_cli", return_value="/fake/claude"):
        payload = consent_discovery.evaluate_session_start_consent(
            repo,
            user_config_path=user_cfg,
            env={},
        )
    ids = {o.organ_id: o for o in payload.pending_organs}
    assert "claude_p_sniper" in ids
    desc = ids["claude_p_sniper"]
    assert "(Recommended)" in desc.display_name
    assert "WHAT:" in desc.benefit
    assert "HOW:" in desc.benefit
    assert "WHY:" in desc.benefit

    with patch.object(consent_discovery, "discover_local_claude_cli", return_value=None):
        absent_payload = consent_discovery.evaluate_session_start_consent(
            repo,
            user_config_path=user_cfg,
            env={},
        )
    absent_ids = {o.organ_id for o in absent_payload.pending_organs}
    assert "claude_p_sniper" not in absent_ids


def test_peer_review_explain_and_status_no_api_calls(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    empty_plugin = tmp_path / "empty_plugin"
    (empty_plugin / "scripts").mkdir(parents=True)
    (empty_plugin / "scripts" / "peer_reviewer.py").write_text(
        '"""Minimal plugin stub without peer reviewer hooks."""\n',
        encoding="utf-8",
    )
    with (
        patch.object(subprocess, "run", side_effect=AssertionError("must not invoke subprocess")),
        patch.object(consent_discovery, "discover_local_claude_cli", return_value="/fake/claude"),
        patch.object(jev_ci_peer_cell, "find_plugin_root", return_value=empty_plugin),
    ):
        rc_ex = jev_ci_peer_cell.cmd_peer_review_explain(argparse.Namespace(json=True))
        out_ex = json.loads(capsys.readouterr().out)
        assert rc_ex == 0
        assert out_ex["provider"] == "claude-code"
        assert "claude -p" in out_ex["what"]
        assert "--permission-mode plan" in out_ex["how"]
        assert "TDD_THEATER" in out_ex["why"]

        rc_st = jev_ci_peer_cell.cmd_peer_review_status(
            argparse.Namespace(repo=str(repo), json=True)
        )
        out_st = json.loads(capsys.readouterr().out)
        assert rc_st == 0
        assert "claude-code" not in out_st["providers"]
        cc = out_st["providers"]["claude_code"]
        assert cc["enabled"] is False
        assert cc["available"] is True
        assert cc["binary_path"] == "/fake/claude"
        assert cc["consent_status"] == "unasked"
        assert "fractalpus peer-review enable claude-code" in cc["next_step"]


def test_peer_review_enable_claude_code_persists_consent(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    empty_plugin = tmp_path / "empty_plugin"
    (empty_plugin / "scripts").mkdir(parents=True)
    (empty_plugin / "scripts" / "peer_reviewer.py").write_text(
        '"""Minimal plugin stub without peer reviewer hooks."""\n',
        encoding="utf-8",
    )
    with patch.object(jev_ci_peer_cell, "find_plugin_root", return_value=empty_plugin):
        rc = jev_ci_peer_cell.cmd_peer_review_enable(
            argparse.Namespace(
                provider="claude-code",
                harness=None,
                repo=str(repo),
                model=None,
                effort=None,
                json=True,
            )
        )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    cc = cfg["peer_reviewers"]["claude_code"]
    assert cc["enabled"] is True
    assert cc["consent_granted"] is True


def test_init_never_silently_enables_claude_sniper(tmp_path: Path, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    base_args = {
        "repo_dir": str(repo),
        "project": "demo",
        "mission": "test",
        "preset": None,
        "github_repo": "",
        "worktree_root": "",
        "ops_runtime_dir": "",
        "interactive": False,
        "yes": True,
        "non_interactive": True,
        "no_consent": True,
        "autonomy": "balanced",
        "autopilot": None,
        "auto_upgrade": None,
        "release_train": None,
        "ghost_hands": None,
        "adhoc_mode": None,
        "auto": False,
        "no_profile": True,
        "airgap": False,
        "codex_hooks": False,
        "bootstrap_main": False,
        "force": True,
    }
    with patch.object(consent_discovery, "discover_local_claude_cli", return_value="/fake/claude"):
        rc = init_cell.cmd_init(argparse.Namespace(**base_args, enable_claude_sniper=False))
    out = capsys.readouterr().out
    assert rc == 0
    assert "(Recommended)" in out
    assert "WHAT:" in out
    assert "HOW:" in out
    assert "WHY:" in out
    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert cfg.get("peer_reviewers", {}).get("claude_code", {}).get("enabled") is not True

    with patch.object(consent_discovery, "discover_local_claude_cli", return_value="/fake/claude"):
        rc_en = init_cell.cmd_init(argparse.Namespace(**base_args, enable_claude_sniper=True))
    assert rc_en == 0
    cfg_en = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert cfg_en["peer_reviewers"]["claude_code"]["enabled"] is True
    assert cfg_en["peer_reviewers"]["claude_code"]["consent_granted"] is True


def test_doctor_check_claude_p_sniper_states(tmp_path: Path) -> None:
    rows: list[tuple[str, str, str]] = []

    def add_check(name: str, status: str, detail: str) -> None:
        rows.append((name, status, detail))

    with patch.object(consent_discovery, "discover_local_claude_cli", return_value="/fake/claude"):
        _check_claude_p_sniper(tmp_path, {}, add_check)
    assert rows[-1][0] == "claude_p_sniper"
    assert rows[-1][1] == "PASS"
    assert "(Recommended)" in rows[-1][2]
    assert "WHAT:" in rows[-1][2]

    with patch.object(consent_discovery, "discover_local_claude_cli", return_value=None):
        _check_claude_p_sniper(tmp_path, {}, add_check)
    assert rows[-1][1] == "PASS"
    assert "zero API calls" in rows[-1][2]
