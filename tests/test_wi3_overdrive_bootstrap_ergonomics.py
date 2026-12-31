"""Behavioral tests for WI3 overdrive bootstrap ergonomics."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.consent_onboarding_cmd import cmd_consent_onboarding
from fractalpus.commands.gear_cmd import cmd_gear_apply_spec, cmd_gear_set
from fractalpus.commands.smartscripts_cmd import cmd_smartscripts


def _make_gear_set_args(
    repo: Path,
    *,
    gear: str | None = None,
    min_gear: str | None = None,
    max_gear: str | None = None,
    scope: str = "org",
    override: bool = False,
    emit_json: bool = True,
) -> argparse.Namespace:
    return argparse.Namespace(
        repo=str(repo),
        config=None,
        gear=gear,
        min_gear=min_gear,
        max_gear=max_gear,
        scope=scope,
        override=override,
        json=emit_json,
    )


def _make_apply_spec_args(
    repo: Path,
    spec: dict[str, Any],
    *,
    scope: str = "repo",
    dry_run: bool = False,
    emit_json: bool = True,
) -> argparse.Namespace:
    return argparse.Namespace(
        repo=str(repo),
        config=None,
        spec=json.dumps(spec),
        spec_json=None,
        spec_file=None,
        answers=None,
        answers_file=None,
        scope=scope,
        dry_run=dry_run,
        refresh_agents_md=False,
        hub_dir=None,
        target_repo=None,
        json=emit_json,
    )


def _make_unlock_all_args(
    repo: Path,
    user_config: Path,
    *,
    emit_json: bool = True,
) -> argparse.Namespace:
    return argparse.Namespace(
        consent_onboarding_cmd="unlock-all",
        repo_root=str(repo),
        harness="antigravity",
        user_config=str(user_config),
        no_auto_upgrade=False,
        enable_auto_upgrade=False,
        json=emit_json,
    )


class TestGearCmdErgonomics:
    """Behavioral tests for gear_cmd overdrive & validation ergonomics."""

    def test_gear_set_overdrive_with_valid_envelope_writes_config(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "fresh_repo"
        repo.mkdir()
        rc = cmd_gear_set(
            _make_gear_set_args(
                repo,
                gear="overdrive",
                min_gear="eco",
                max_gear="overdrive",
                emit_json=True,
            )
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["to_gear"] == "overdrive"
        assert payload["min_gear"] == "eco"
        assert payload["max_gear"] == "overdrive"

        cfg_path = repo / ".ops" / "fractalpus.json"
        assert cfg_path.is_file()
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert cfg["gear_state"]["active_gear"] == "overdrive"
        assert cfg["gear_state"]["min_gear"] == "eco"
        assert cfg["gear_state"]["max_gear"] == "overdrive"

    def test_gear_apply_spec_overdrive_auto_transmission_true(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "spec_repo"
        repo.mkdir()
        spec = {
            "scope": "repo",
            "gear_state": {
                "auto_transmission": True,
                "active_gear": "overdrive",
                "min_gear": "eco",
                "max_gear": "overdrive",
            },
        }
        rc = cmd_gear_apply_spec(_make_apply_spec_args(repo, spec, emit_json=True))
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out.get("ok") is True

        cfg_path = repo / ".ops" / "fractalpus.json"
        assert cfg_path.is_file()
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        gs = cfg["gear_state"]
        assert gs["auto_transmission"] is True
        assert gs["active_gear"] == "overdrive"
        assert gs["min_gear"] == "eco"
        assert gs["max_gear"] == "overdrive"

    def test_gear_set_invalid_envelope_rejected_with_json_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "invalid_env_repo"
        repo.mkdir()
        rc = cmd_gear_set(
            _make_gear_set_args(
                repo,
                gear="eco",
                min_gear="overdrive",
                max_gear="eco",
                emit_json=True,
            )
        )
        assert rc != 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert payload["applied"] is False
        assert isinstance(payload["error"], str) and payload["error"]

    def test_gear_apply_spec_invalid_auto_transmission_string_returns_2(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "invalid_at_repo"
        repo.mkdir()
        spec = {
            "scope": "repo",
            "gear_state": {
                "auto_transmission": "maybe",
                "active_gear": "overdrive",
                "min_gear": "eco",
                "max_gear": "overdrive",
            },
        }
        rc = cmd_gear_apply_spec(_make_apply_spec_args(repo, spec, emit_json=True))
        assert rc == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert payload["applied"] is False


class TestConsentOnboardingErgonomics:
    """Behavioral tests for consent_onboarding_cmd unlock-all on fresh repos."""

    def test_unlock_all_fresh_repo_creates_ops_and_is_idempotent(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "fresh_consent_repo"
        repo.mkdir()
        user_cfg = tmp_path / "user_config.json"

        assert not (repo / ".ops").exists()

        rc1 = cmd_consent_onboarding(_make_unlock_all_args(repo, user_cfg, emit_json=True))
        assert rc1 == 0
        res1 = json.loads(capsys.readouterr().out)
        assert res1["ok"] is True
        assert (repo / ".ops").is_dir()

        rc2 = cmd_consent_onboarding(_make_unlock_all_args(repo, user_cfg, emit_json=True))
        assert rc2 == 0
        res2 = json.loads(capsys.readouterr().out)
        assert res2["ok"] is True
        assert res2.get("status") == "already_unlocked" or res2.get("granted") == []


class TestSmartscriptsErgonomics:
    """Behavioral tests for smartscripts_cmd on fresh repos with no store."""

    def test_smartscripts_gc_fresh_repo_completes_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "fresh_ss_gc"
        repo.mkdir()
        args = argparse.Namespace(smartscripts_args=["gc", "--sandbox", str(repo), "--json"])
        rc = cmd_smartscripts(args)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out.get("ok") is True

    def test_smartscripts_inspect_nonexistent_returns_gracefully(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = tmp_path / "fresh_ss_inspect"
        repo.mkdir()
        args = argparse.Namespace(
            smartscripts_args=[
                "inspect",
                "nonexistent-skill-id",
                "--sandbox",
                str(repo),
                "--json",
            ]
        )
        rc = cmd_smartscripts(args)
        assert isinstance(rc, int)
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert "Traceback (most recent call last):" not in combined
