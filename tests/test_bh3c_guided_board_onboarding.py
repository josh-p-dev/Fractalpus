"""Tests for BH-3C (#9482): Guided GitHub living-roadmap onboarding in board_cmd.py."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from fractalpus.commands import board_cmd


def _completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _fake_cli(called: list[tuple[str, list[str], str, bool]]):
    def _dispatch_script_main(script_name: str, argv: list[str], prog_label: str = "", pass_argv: bool = False) -> int:
        called.append((script_name, list(argv), prog_label, pass_argv))
        return 0

    return SimpleNamespace(_dispatch_script_main=_dispatch_script_main)


def test_missing_origin_plain_and_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    called: list[tuple[str, list[str], str, bool]] = []
    monkeypatch.setattr(board_cmd, "get_cli_module", lambda: _fake_cli(called))
    monkeypatch.setattr(board_cmd.shutil, "which", lambda _name: "gh")
    monkeypatch.setattr(
        board_cmd.subprocess,
        "run",
        lambda cmd, **_kw: _completed(2, stderr="error: No such remote 'origin'"),
    )

    rc = board_cmd._dispatch_board(["status"])
    captured = capsys.readouterr()
    assert rc == 1
    assert called == []
    assert "git remote add origin https://github.com/<owner>/<repo>.git" in captured.err
    assert captured.out == ""

    rc_json = board_cmd._dispatch_board(["status", "--json"])
    captured_json = capsys.readouterr()
    assert rc_json == 1
    assert called == []
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["reason"] == "missing_origin"
    assert payload["origin_url"] is None
    assert payload["is_github_origin"] is False
    assert payload["gh_installed"] is True
    assert payload["gh_authenticated"] is None
    assert payload["remediation_command"] == "git remote add origin https://github.com/<owner>/<repo>.git"


def test_non_github_origin_plain_and_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    called: list[tuple[str, list[str], str, bool]] = []
    monkeypatch.setattr(board_cmd, "get_cli_module", lambda: _fake_cli(called))
    monkeypatch.setattr(board_cmd.shutil, "which", lambda _name: "gh")
    monkeypatch.setattr(
        board_cmd.subprocess,
        "run",
        lambda cmd, **_kw: _completed(0, stdout="https://gitlab.com/acme/project.git\n"),
    )

    rc = board_cmd._dispatch_board(["status"])
    captured = capsys.readouterr()
    assert rc == 1
    assert called == []
    assert "git remote set-url origin https://github.com/<owner>/<repo>.git" in captured.err

    rc_json = board_cmd._dispatch_board(["status", "--json"])
    captured_json = capsys.readouterr()
    assert rc_json == 1
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["reason"] == "non_github_origin"
    assert payload["origin_url"] == "https://gitlab.com/acme/project.git"
    assert payload["is_github_origin"] is False
    assert payload["remediation_command"] == "git remote set-url origin https://github.com/<owner>/<repo>.git"


def test_spoofed_github_host_rejected() -> None:
    assert board_cmd._is_github_remote("https://github.com/org/repo.git") is True
    assert board_cmd._is_github_remote("git@github.com:org/repo.git") is True
    assert board_cmd._is_github_remote("ssh://git@github.com/org/repo.git") is True
    assert board_cmd._is_github_remote("https://github.com.evil.example/org/repo.git") is False
    assert board_cmd._is_github_remote("https://notgithub.com/org/repo.git") is False
    assert board_cmd._is_github_remote("git@gitlab.com:org/repo.git") is False


def test_missing_gh_binary_plain_and_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    called: list[tuple[str, list[str], str, bool]] = []
    monkeypatch.setattr(board_cmd, "get_cli_module", lambda: _fake_cli(called))
    monkeypatch.setattr(board_cmd.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        board_cmd.subprocess,
        "run",
        lambda cmd, **_kw: _completed(0, stdout="https://github.com/acme/project.git\n"),
    )

    rc = board_cmd._dispatch_board(["status"])
    captured = capsys.readouterr()
    assert rc == 1
    assert called == []
    assert any(
        hint in captured.err
        for hint in ("winget install --id GitHub.cli", "brew install gh", "https://cli.github.com/")
    )

    rc_json = board_cmd._dispatch_board(["status", "--json"])
    captured_json = capsys.readouterr()
    assert rc_json == 1
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["reason"] == "missing_gh"
    assert payload["is_github_origin"] is True
    assert payload["gh_installed"] is False
    assert payload["gh_authenticated"] is False
    assert payload["remediation_command"] in {
        "winget install --id GitHub.cli",
        "brew install gh",
        "https://cli.github.com/",
    }


def test_unauthenticated_gh_plain_and_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    called: list[tuple[str, list[str], str, bool]] = []
    monkeypatch.setattr(board_cmd, "get_cli_module", lambda: _fake_cli(called))
    monkeypatch.setattr(board_cmd.shutil, "which", lambda _name: "gh")

    def _fake_run(cmd: list[str], **_kw):
        if cmd[:2] == ["git", "remote"]:
            return _completed(0, stdout="git@github.com:acme/project.git\n")
        return _completed(1, stderr="You are not logged into any GitHub hosts. To log in, run: gh auth login")

    monkeypatch.setattr(board_cmd.subprocess, "run", _fake_run)

    rc = board_cmd._dispatch_board(["list"])
    captured = capsys.readouterr()
    assert rc == 1
    assert called == []
    assert "gh auth login" in captured.err

    rc_json = board_cmd._dispatch_board(["list", "--json"])
    captured_json = capsys.readouterr()
    assert rc_json == 1
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["reason"] == "unauthenticated_gh"
    assert payload["is_github_origin"] is True
    assert payload["gh_installed"] is True
    assert payload["gh_authenticated"] is False
    assert payload["remediation_command"] == "gh auth login"


def test_authenticated_github_origin_passes_through_quietly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    called: list[tuple[str, list[str], str, bool]] = []
    monkeypatch.setattr(board_cmd, "get_cli_module", lambda: _fake_cli(called))
    monkeypatch.setattr(board_cmd.shutil, "which", lambda _name: "gh")

    def _fake_run(cmd: list[str], **_kw):
        if cmd[:2] == ["git", "remote"]:
            return _completed(0, stdout="https://github.com/acme/project.git\n")
        return _completed(0, stdout="Logged in to github.com\n")

    monkeypatch.setattr(board_cmd.subprocess, "run", _fake_run)

    rc = board_cmd._dispatch_board(["transition", "--issue", "9482", "--status", "in-review"])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == ""
    assert captured.err == ""
    assert called == [("gh_board", ["transition", "--issue", "9482", "--status", "in-review"], "fractalpus board", True)]


def test_help_bypasses_preflight(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    called: list[tuple[str, list[str], str, bool]] = []
    monkeypatch.setattr(board_cmd, "get_cli_module", lambda: _fake_cli(called))
    monkeypatch.setattr(board_cmd, "detect_github_board_readiness", lambda **_kw: (_ for _ in ()).throw(AssertionError("should skip")))

    rc = board_cmd._dispatch_board(["--help"])
    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == ""
    assert captured.err == ""
    assert called == [("gh_board", ["--help"], "fractalpus board", True)]


@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired(cmd=["gh", "auth", "status"], timeout=5),
        OSError("network down"),
        FileNotFoundError("gh not found"),
        subprocess.SubprocessError("subprocess boom"),
    ],
)
def test_offline_auth_failure_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: BaseException,
) -> None:
    called: list[tuple[str, list[str], str, bool]] = []
    monkeypatch.setattr(board_cmd, "get_cli_module", lambda: _fake_cli(called))
    monkeypatch.setattr(board_cmd.shutil, "which", lambda _name: "gh")

    def _fake_run(cmd: list[str], **_kw):
        if cmd[:2] == ["git", "remote"]:
            return _completed(0, stdout="https://github.com/acme/project.git\n")
        raise exc

    monkeypatch.setattr(board_cmd.subprocess, "run", _fake_run)

    rc = board_cmd._dispatch_board(["status"])
    captured = capsys.readouterr()
    assert rc == 1
    assert called == []
    assert "offline" in captured.err.lower()

    rc_json = board_cmd._dispatch_board(["status", "--json"])
    captured_json = capsys.readouterr()
    assert rc_json == 1
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["reason"] == "offline"
    assert payload["is_github_origin"] is True
    assert payload["gh_installed"] is True
    assert payload["gh_authenticated"] is None


def test_offline_git_timeout_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    called: list[tuple[str, list[str], str, bool]] = []
    monkeypatch.setattr(board_cmd, "get_cli_module", lambda: _fake_cli(called))
    monkeypatch.setattr(board_cmd.shutil, "which", lambda _name: "gh")

    def _fake_run(_cmd: list[str], **_kw):
        raise subprocess.TimeoutExpired(cmd=["git", "remote", "get-url", "origin"], timeout=5)

    monkeypatch.setattr(board_cmd.subprocess, "run", _fake_run)

    rc_json = board_cmd._dispatch_board(["status", "--json"])
    captured_json = capsys.readouterr()
    assert rc_json == 1
    assert called == []
    payload = json.loads(captured_json.out)
    assert payload["ok"] is False
    assert payload["reason"] == "offline"
    assert payload["is_github_origin"] is False
