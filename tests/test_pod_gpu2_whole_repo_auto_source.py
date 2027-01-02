"""Tests for POD-GPU-2 (#9785): whole_repo auto-source gathering and probe-tts --fast."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.podcast_cmd import cmd_podcast, register_parser
from fractalpus.podcast.smartscript_runner import run_podcast_studio


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)
    return parser


def _populate_repo_files(repo_dir: Path) -> None:
    (repo_dir / "README.md").write_text(
        "# Sample Repo\n\nGrounded architectural overview for testing.\n",
        encoding="utf-8",
    )
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "sample-repo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (repo_dir / "src").mkdir()
    (repo_dir / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (repo_dir / ".hidden").mkdir()
    (repo_dir / "__pycache__").mkdir()
    (repo_dir / "node_modules").mkdir()


def _fake_produce_factory(captured: dict[str, Any], out_dir: Path):
    def _fake_produce(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        script_path = out_dir / "script.md"
        script_path.write_text("# Test Script\n\nHost A: Hello.\nHost B: Hi.\n", encoding="utf-8")
        return {
            "ok": True,
            "script_path": str(script_path),
        }

    return _fake_produce


def test_probe_tts_cli_default_deep_import_true(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []

    def _fake_probe(**kwargs: Any) -> dict[str, Any]:
        seen.append(dict(kwargs))
        return {"available": True, "providers": {}}

    monkeypatch.setattr(
        "fractalpus.podcast.tts_providers.router.probe_all_providers",
        _fake_probe,
    )
    parser = _build_parser()
    args = parser.parse_args(["podcast", "probe-tts"])
    rc = cmd_podcast(args)
    assert rc == 0
    assert seen == [{"deep_import": True}]


def test_probe_tts_cli_fast_sets_deep_import_false(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []

    def _fake_probe(**kwargs: Any) -> dict[str, Any]:
        seen.append(dict(kwargs))
        return {"available": False, "providers": {}}

    monkeypatch.setattr(
        "fractalpus.podcast.tts_providers.router.probe_all_providers",
        _fake_probe,
    )
    parser = _build_parser()
    args = parser.parse_args(["podcast", "probe-tts", "--fast"])
    rc = cmd_podcast(args)
    assert rc == 1
    assert seen == [{"deep_import": False}]


def test_whole_repo_auto_gathers_grounded_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _populate_repo_files(repo)
    out = tmp_path / "out"
    captured: dict[str, Any] = {}
    git_calls: list[tuple[list[str], bool]] = []

    def _fake_git_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        git_calls.append((list(cmd), bool(kwargs.get("shell"))))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout="abc1234 feat: initial grounded repo commit\n",
            stderr="",
        )

    monkeypatch.setattr(
        "fractalpus.podcast.smartscript_runner.subprocess.run",
        _fake_git_run,
    )
    monkeypatch.setattr(
        "fractalpus.humanizer.longform_podcast_portal.produce_longform_podcast",
        _fake_produce_factory(captured, out),
    )

    receipt = run_podcast_studio(
        topic="Whole Repo Briefing",
        out_dir=out,
        source_text="",
        repo_root=repo,
        scope="whole_repo",
        tts_provider="script_only",
        global_prefs_path=tmp_path / "no_prefs.json",
        render=False,
    )

    assert receipt["ok"] is True
    assert receipt["source_origin"] == "auto_whole_repo"
    assert receipt["effective_config"]["source_origin"] == "auto_whole_repo"
    assert git_calls == [(["git", "-C", str(repo), "log", "-n", "15", "--oneline"], False)]
    src = str(captured["source_text"])
    assert "Grounded architectural overview" in src
    assert 'name = "sample-repo"' in src
    assert "README.md" in src
    assert "src/" in src
    assert ".hidden" not in src
    assert "__pycache__" not in src
    assert "node_modules" not in src
    assert "initial grounded repo commit" in src


def test_recent_changes_records_auto_origin_and_passes_dossier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    out = tmp_path / "out"
    captured: dict[str, Any] = {}

    monkeypatch.setattr(
        "fractalpus.humanizer.longform_podcast_portal.produce_longform_podcast",
        _fake_produce_factory(captured, out),
    )
    monkeypatch.setattr(
        "fractalpus.humanizer.longform_podcast_portal.build_recent_changes_dossier",
        lambda _root: "## Recent Changes\n- abc1234 feat: real recent change\n",
    )

    receipt = run_podcast_studio(
        topic="Recent Changes Briefing",
        out_dir=out,
        source_text="",
        repo_root=repo,
        scope="recent_changes",
        tts_provider="script_only",
        global_prefs_path=tmp_path / "no_prefs.json",
        render=False,
    )

    assert receipt["ok"] is True
    assert receipt["source_origin"] == "auto_recent_changes"
    assert receipt["effective_config"]["source_origin"] == "auto_recent_changes"
    assert "real recent change" in str(captured["source_text"])


def test_whole_repo_empty_dir_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    out = tmp_path / "out"

    monkeypatch.setattr(
        "fractalpus.podcast.smartscript_runner.subprocess.run",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(
            args=cmd,
            returncode=128,
            stdout="",
            stderr="fatal: not a git repository",
        ),
    )

    with pytest.raises(ValueError, match="Empty source_text"):
        run_podcast_studio(
            topic="Empty Repo",
            out_dir=out,
            source_text="",
            repo_root=empty_dir,
            scope="whole_repo",
            tts_provider="script_only",
            global_prefs_path=tmp_path / "no_prefs.json",
            render=False,
        )


def test_explicit_source_preserves_explicit_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = tmp_path / "out"
    captured: dict[str, Any] = {}

    monkeypatch.setattr(
        "fractalpus.humanizer.longform_podcast_portal.produce_longform_podcast",
        _fake_produce_factory(captured, out),
    )

    receipt = run_podcast_studio(
        topic="Deep Dive",
        out_dir=out,
        source_text="explicit notes about subsystem invariants",
        repo_root=tmp_path,
        scope="deep_dive",
        tts_provider="script_only",
        global_prefs_path=tmp_path / "no_prefs.json",
        render=False,
    )

    assert receipt["ok"] is True
    assert receipt["source_origin"] == "explicit"
    assert receipt["effective_config"]["source_origin"] == "explicit"
    assert captured["source_text"] == "explicit notes about subsystem invariants"


def test_non_auto_scope_empty_source_records_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = tmp_path / "out"
    captured: dict[str, Any] = {}

    monkeypatch.setattr(
        "fractalpus.humanizer.longform_podcast_portal.produce_longform_podcast",
        _fake_produce_factory(captured, out),
    )

    receipt = run_podcast_studio(
        topic="Dry Run Deep Dive",
        out_dir=out,
        source_text="",
        repo_root=tmp_path,
        scope="deep_dive",
        tts_provider="script_only",
        global_prefs_path=tmp_path / "no_prefs.json",
        render=False,
        dry_run=True,
    )

    assert receipt["ok"] is True
    assert receipt["source_origin"] == "none"
    assert receipt["effective_config"]["source_origin"] == "none"
    assert captured == {}
