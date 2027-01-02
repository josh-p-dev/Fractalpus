"""Tests for BH-17B (#9574) plain-English CLI error recovery hints."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import urllib.error

import pytest

from fractalpus import cli as fp_cli
from fractalpus import cli_fastpath
from fractalpus.commands.cli_error_hints import (
    ErrorHint,
    format_error_hint,
    is_verbose_error_mode,
    match_error_hint,
    resolve_nonzero_exit_code,
)


def test_match_gh_auth_missing_and_401() -> None:
    exc1 = subprocess.CalledProcessError(
        returncode=4,
        cmd=["gh", "issue", "list"],
        stderr="To get started with GitHub CLI, please run:  gh auth login",
    )
    hint1 = match_error_hint(exc1)
    assert isinstance(hint1, ErrorHint)
    assert hint1.code == "gh_auth_missing"
    assert "gh auth login" in hint1.fix

    exc2 = RuntimeError("HTTP 401: Bad credentials (check GH_TOKEN)")
    hint2 = match_error_hint(exc2)
    assert hint2 is not None
    assert hint2.code == "gh_auth_missing"
    assert "gh auth login" in hint2.fix


def test_match_claude_and_codex_auth_missing() -> None:
    claude_exc = RuntimeError("claude CLI error: not logged in. Run claude auth login or set ANTHROPIC_API_KEY.")
    claude_hint = match_error_hint(claude_exc)
    assert claude_hint is not None
    assert claude_hint.code == "claude_auth_missing"
    assert "claude auth login" in claude_hint.fix

    codex_exc = RuntimeError("codex unauthorized (401): please run codex login or set OPENAI_API_KEY")
    codex_hint = match_error_hint(codex_exc)
    assert codex_hint is not None
    assert codex_hint.code == "codex_auth_missing"
    assert "codex login" in codex_hint.fix


def test_match_stale_git_index_lock_and_generic_lockfile() -> None:
    git_exc = RuntimeError(
        "fatal: Unable to create '.git/index.lock': File exists."
    )
    git_hint = match_error_hint(git_exc)
    assert git_hint is not None
    assert git_hint.code == "stale_git_index_lock"
    assert "rm -f .git/index.lock" in git_hint.fix

    generic_exc = FileExistsError(17, "File exists", ".ops/state.lock")
    generic_hint = match_error_hint(generic_exc)
    assert generic_hint is not None
    assert generic_hint.code == "stale_lockfile"
    assert "rm -f .ops/state.lock" in generic_hint.fix


def test_match_bom_corrupted_json() -> None:
    exc = json.JSONDecodeError(
        "Unexpected UTF-8 BOM (decode using utf-8-sig): line 1 column 1 (char 0)",
        "\ufeff{}",
        0,
    )
    hint = match_error_hint(exc)
    assert hint is not None
    assert hint.code == "json_utf8_bom"
    assert "utf-8-sig" in hint.fix


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError("Temporary failure in name resolution"),
        socket.gaierror(8, "Name or service not known"),
        ConnectionError("Network is unreachable"),
        RuntimeError("getaddrinfo failed while connecting to host"),
    ],
)
def test_match_network_errors(exc: BaseException) -> None:
    hint = match_error_hint(exc)
    assert hint is not None
    assert hint.code == "network_error"


@pytest.mark.parametrize(
    ("exc", "expected_fix"),
    [
        (RuntimeError("You are not logged into any GitHub hosts. Run gh auth login."), "gh auth login"),
        (RuntimeError("claude auth login required"), "claude auth login"),
        (RuntimeError("codex login required"), "codex login"),
        (RuntimeError("fatal: Unable to create '.git/index.lock': File exists."), "rm -f .git/index.lock"),
        (json.JSONDecodeError("Unexpected UTF-8 BOM (decode using utf-8-sig)", "\ufeff{}", 0), "utf-8-sig"),
        (ConnectionError("Network is unreachable"), "internet connection"),
    ],
)
def test_cli_main_prints_concise_hint_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: BaseException,
    expected_fix: str,
) -> None:
    def _boom(*args: object, **kwargs: object) -> int:
        raise exc

    monkeypatch.setattr(cli_fastpath, "dispatch_lazy_cli", _boom)
    monkeypatch.delenv("FRACTALPUS_DEBUG", raising=False)

    rc = fp_cli.main(["status"])
    captured = capsys.readouterr()

    assert rc != 0
    assert expected_fix in captured.err
    assert "Traceback (most recent call last):" not in captured.err


def test_cli_main_verbose_flag_preserves_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _boom(*args: object, **kwargs: object) -> int:
        raise RuntimeError("not logged into any GitHub hosts")

    monkeypatch.setattr(cli_fastpath, "dispatch_lazy_cli", _boom)
    monkeypatch.delenv("FRACTALPUS_DEBUG", raising=False)

    rc = fp_cli.main(["status", "--verbose"])
    captured = capsys.readouterr()

    assert rc != 0
    assert "gh auth login" in captured.err
    assert "Traceback (most recent call last):" in captured.err


def test_cli_main_debug_env_preserves_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _boom(*args: object, **kwargs: object) -> int:
        raise ConnectionError("Network is unreachable")

    monkeypatch.setattr(cli_fastpath, "dispatch_lazy_cli", _boom)
    monkeypatch.setenv("FRACTALPUS_DEBUG", "1")

    rc = fp_cli.main(["status"])
    captured = capsys.readouterr()

    assert rc != 0
    assert "internet connection" in captured.err
    assert "Traceback (most recent call last):" in captured.err


def test_cli_main_reraises_unmatched_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    class _WeirdBug(Exception):
        pass

    def _boom(*args: object, **kwargs: object) -> int:
        raise _WeirdBug("totally unrelated internal bug")

    monkeypatch.setattr(cli_fastpath, "dispatch_lazy_cli", _boom)

    with pytest.raises(_WeirdBug, match="totally unrelated internal bug"):
        fp_cli.main(["status"])


def test_cli_main_happy_path_does_not_eagerly_import_hints(monkeypatch: pytest.MonkeyPatch) -> None:
    sys.modules.pop("fractalpus.commands.cli_error_hints", None)
    monkeypatch.setattr(cli_fastpath, "dispatch_lazy_cli", lambda *a, **kw: 0)

    rc = fp_cli.main(["status"])
    assert rc == 0
    assert "fractalpus.commands.cli_error_hints" not in sys.modules


def test_is_verbose_error_mode_and_exit_code_helpers() -> None:
    assert is_verbose_error_mode(["--verbose"], {}) is True
    assert is_verbose_error_mode(["status"], {"FRACTALPUS_DEBUG": "1"}) is True
    assert is_verbose_error_mode(["status"], {"FRACTALPUS_DEBUG": "true"}) is True
    assert is_verbose_error_mode(["status"], {"FRACTALPUS_DEBUG": "yes"}) is True
    assert is_verbose_error_mode(["status"], {"FRACTALPUS_DEBUG": "0"}) is False

    err = subprocess.CalledProcessError(returncode=4, cmd=["gh"])
    assert resolve_nonzero_exit_code(err) == 4
    assert resolve_nonzero_exit_code(RuntimeError("boom")) == 1

    hint = ErrorHint(code="test", summary="Test summary.", fix="echo fix")
    out = format_error_hint(hint, RuntimeError("boom"), verbose=False)
    assert "Test summary." in out
    assert "echo fix" in out
    assert "Traceback" not in out
