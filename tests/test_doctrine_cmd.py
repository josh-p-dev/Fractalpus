"""Focused unit tests for ``fractalpus doctrine`` CLI wiring."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import doctrine_cmd
from fractalpus.doctrine import gate as doctrine_gate


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    doctrine_cmd.register_parser(subparsers)
    return parser


def test_repo_root_alias_accepted_on_all_subcommands(tmp_path: Path) -> None:
    parser = _build_parser()
    for sub in ("show", "render", "capture", "audit"):
        args = parser.parse_args(["doctrine", sub, "--repo-root", str(tmp_path)])
        assert args.doctrine_command == sub
        assert args.repo == str(tmp_path)


def test_audit_live_flag_defaults_and_toggle(tmp_path: Path) -> None:
    parser = _build_parser()

    default_args = parser.parse_args(["doctrine", "audit", "--repo-root", str(tmp_path)])
    assert default_args.live is True

    live_args = parser.parse_args(
        ["doctrine", "audit", "--repo-root", str(tmp_path), "--live"]
    )
    assert live_args.live is True

    no_live_args = parser.parse_args(
        ["doctrine", "audit", "--repo-root", str(tmp_path), "--no-live"]
    )
    assert no_live_args.live is False


def test_audit_wires_plan_subject(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan_file = tmp_path / "plan.md"
    plan_file.write_text("Plan: keep modules cohesive.\n", encoding="utf-8")

    captured: dict[str, Any] = {}

    def fake_gate(
        subject_text: str,
        *,
        repo_root: Path | str = ".",
        live: bool = True,
        subject_kind: str = "plan",
    ) -> dict[str, Any]:
        captured["subject_text"] = subject_text
        captured["repo_root"] = repo_root
        captured["live"] = live
        captured["subject_kind"] = subject_kind
        return {"ok": True, "status": "ALIGNED", "findings": []}

    monkeypatch.setattr(
        doctrine_gate,
        "evaluate_plan_or_diff_against_doctrine",
        fake_gate,
    )

    parser = _build_parser()
    args = parser.parse_args(
        [
            "doctrine",
            "audit",
            "--repo-root",
            str(tmp_path),
            "--plan",
            str(plan_file),
            "--no-live",
            "--json",
        ]
    )
    rc = doctrine_cmd.cmd_doctrine(args)
    assert rc == 0
    assert captured == {
        "subject_text": "Plan: keep modules cohesive.\n",
        "repo_root": tmp_path.resolve(),
        "live": False,
        "subject_kind": "plan",
    }


def test_audit_wires_diff_subject(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_gate(
        subject_text: str,
        *,
        repo_root: Path | str = ".",
        live: bool = True,
        subject_kind: str = "plan",
    ) -> dict[str, Any]:
        captured["subject_text"] = subject_text
        captured["repo_root"] = repo_root
        captured["live"] = live
        captured["subject_kind"] = subject_kind
        return {"ok": True, "status": "ALIGNED", "findings": []}

    monkeypatch.setattr(
        doctrine_gate,
        "evaluate_plan_or_diff_against_doctrine",
        fake_gate,
    )
    monkeypatch.setattr(
        doctrine_cmd,
        "_read_git_diff",
        lambda repo_dir: "diff --git a/x.py b/x.py\n+print('hi')\n",
    )

    parser = _build_parser()
    args = parser.parse_args(
        ["doctrine", "audit", "--repo", str(tmp_path), "--diff", "--json"]
    )
    rc = doctrine_cmd.cmd_doctrine(args)
    assert rc == 0
    assert captured == {
        "subject_text": "diff --git a/x.py b/x.py\n+print('hi')\n",
        "repo_root": tmp_path.resolve(),
        "live": True,
        "subject_kind": "diff",
    }


def test_audit_wires_target_file_subject(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_file = tmp_path / "module.py"
    target_file.write_text("def hello() -> str:\n    return 'world'\n", encoding="utf-8")

    captured: dict[str, Any] = {}

    def fake_gate(
        subject_text: str,
        *,
        repo_root: Path | str = ".",
        live: bool = True,
        subject_kind: str = "plan",
    ) -> dict[str, Any]:
        captured["subject_text"] = subject_text
        captured["repo_root"] = repo_root
        captured["live"] = live
        captured["subject_kind"] = subject_kind
        return {"ok": True, "status": "ALIGNED", "findings": []}

    monkeypatch.setattr(
        doctrine_gate,
        "evaluate_plan_or_diff_against_doctrine",
        fake_gate,
    )

    parser = _build_parser()
    args = parser.parse_args(
        [
            "doctrine",
            "audit",
            "--repo",
            str(tmp_path),
            "--target",
            str(target_file),
            "--json",
        ]
    )
    rc = doctrine_cmd.cmd_doctrine(args)
    assert rc == 0
    assert captured == {
        "subject_text": "def hello() -> str:\n    return 'world'\n",
        "repo_root": tmp_path.resolve(),
        "live": True,
        "subject_kind": "file",
    }


def test_audit_wires_repo_directory_subject(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "__pycache__").mkdir()
    target_dir = tmp_path / "pkg"
    target_dir.mkdir()
    (target_dir / "alpha.py").write_text("# alpha\n", encoding="utf-8")
    (target_dir / "sub").mkdir()
    (tmp_path / "AGENTS.md").write_text(
        "# Repo Rules\nAlways write clear tests.\n",
        encoding="utf-8",
    )

    captured: dict[str, Any] = {}

    def fake_gate(
        subject_text: str,
        *,
        repo_root: Path | str = ".",
        live: bool = True,
        subject_kind: str = "plan",
    ) -> dict[str, Any]:
        captured["subject_text"] = subject_text
        captured["repo_root"] = repo_root
        captured["live"] = live
        captured["subject_kind"] = subject_kind
        return {"ok": True, "status": "ALIGNED", "findings": []}

    monkeypatch.setattr(
        doctrine_gate,
        "evaluate_plan_or_diff_against_doctrine",
        fake_gate,
    )
    monkeypatch.setattr(
        doctrine_cmd,
        "_read_git_log_oneline",
        lambda repo_dir, limit=10: "abc1234 feat: initial commit",
    )

    parser = _build_parser()
    args = parser.parse_args(
        [
            "doctrine",
            "audit",
            "--repo-root",
            str(tmp_path),
            "--target",
            str(target_dir),
            "--no-live",
            "--json",
        ]
    )
    rc = doctrine_cmd.cmd_doctrine(args)
    assert rc == 0
    assert captured["subject_kind"] == "repo"
    assert captured["repo_root"] == tmp_path.resolve()
    assert captured["live"] is False
    text = captured["subject_text"]
    assert str(target_dir) in text
    assert str(tmp_path.resolve()) in text
    assert "alpha.py" in text
    assert "sub/" in text
    assert "abc1234 feat: initial commit" in text
    assert "Always write clear tests." in text


def test_invoke_gate_supports_var_keyword_signature(tmp_path: Path) -> None:
    received: dict[str, Any] = {}

    def kwargs_gate(**kwargs: Any) -> dict[str, Any]:
        received.update(kwargs)
        return {"ok": True, "status": "ALIGNED"}

    result = doctrine_cmd._invoke_gate(
        kwargs_gate,
        repo_dir=tmp_path,
        diff_text=None,
        plan_path=None,
        plan_text="Plan text",
        target_path=None,
        target_text=None,
        subject_text="Plan text",
        subject_kind="plan",
        live=False,
    )
    assert result["ok"] is True
    assert received["repo_root"] == tmp_path
    assert received["subject_text"] == "Plan text"
    assert received["subject_kind"] == "plan"
    assert received["live"] is False
    assert received["plan_text"] == "Plan text"
