"""Behavioral tests for `/fractalpus` L0 bootstrap slash command and bus ergonomics."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import scripts.org_bus as ob
from fractalpus.bus.fast_spawn import is_fast_spawn_enabled
from fractalpus.bus.launch import cmd_launch_one, register_launch_commands

REPO_ROOT = Path(__file__).resolve().parent.parent


def _build_launch_one_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    register_launch_commands(sub, org_bus_mod=ob)
    return parser


def test_fractalpus_skill_frontmatter_and_bootstrap_protocol() -> None:
    skill_path = REPO_ROOT / "skills" / "fractalpus" / "SKILL.md"
    assert skill_path.is_file()
    text = skill_path.read_text(encoding="utf-8")

    fm_match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", text, re.DOTALL)
    assert fm_match is not None
    fm = fm_match.group(1)
    assert re.search(r"^name\s*:\s*fractalpus\s*$", fm, re.MULTILINE)
    assert "disable-slash-command" not in fm.lower()

    assert "fractalpus init" in text
    assert "fractalpus doctor" in text
    assert "fractalpus bus launch-one --level L0" in text
    assert "conversation://" in text


def test_is_fast_spawn_enabled_always_false_for_l0() -> None:
    l0_args = argparse.Namespace(level="L0", allow_l0_model=False, goal=None, fast_spawn=True, no_fast_spawn=False)
    assert is_fast_spawn_enabled(l0_args, env={"FRACTALPUS_FAST_SPAWN": "1"}) is False

    allow_l0_args = argparse.Namespace(level="L1", allow_l0_model=True, goal=None, fast_spawn=True, no_fast_spawn=False)
    assert is_fast_spawn_enabled(allow_l0_args, env={"FRACTALPUS_FAST_SPAWN": "1"}) is False

    goal_args = argparse.Namespace(level="", allow_l0_model=False, goal="Ship X", fast_spawn=True, no_fast_spawn=False)
    assert is_fast_spawn_enabled(goal_args, env={"FRACTALPUS_FAST_SPAWN": "1"}) is False

    l2_args = argparse.Namespace(level="L2", allow_l0_model=False, goal=None, fast_spawn=None, no_fast_spawn=False)
    assert is_fast_spawn_enabled(l2_args, env={}) is True


def test_launch_one_l0_with_goal_defaults_slot_title_and_bypasses_fast_spawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = _build_launch_one_parser()
    args = parser.parse_args(
        [
            "launch-one",
            "--level",
            "L0",
            "--role",
            "coordinator",
            "--allow-l0-model",
            "--goal",
            "Ship feature X",
            "--repo-root",
            str(tmp_path),
            "--output-dir",
            str(tmp_path / "out"),
            "--no-central-index",
            "--no-jev",
            "--no-auto-overlay",
            "--no-worktree-pool",
        ]
    )

    captured: dict[str, Any] = {}

    def _fake_create_full_conversation(**kwargs: Any) -> tuple[dict[str, Any], str]:
        captured.update(kwargs)
        return {"id": "11111111-1111-4111-8111-111111111111"}, kwargs.get("model", "gemini-4-neon-xhigh")

    monkeypatch.setenv("FRACTALPUS_FAST_SPAWN", "1")
    with (
        mock.patch("fractalpus.bus.daemon.is_daemon_alive", return_value=True),
        mock.patch(
            "fractalpus.bus.fast_spawn.handle_launch_one_fast_spawn",
            side_effect=AssertionError("L0 must never route through fast_spawn"),
        ),
        mock.patch.object(ob, "resolve_project_id", return_value="proj-test"),
        mock.patch.object(ob, "route_model_for_role", return_value="gemini-4-neon-xhigh"),
        mock.patch.object(ob, "create_full_conversation", side_effect=_fake_create_full_conversation),
    ):
        rc = cmd_launch_one(args, org_bus_mod=ob)

    assert rc == 0
    assert args.slot == "l0"
    assert args.title == "[L0] Ship feature X"
    assert captured["allow_l0"] is True
    assert captured["title"] == "[L0] Ship feature X"
    prompt_text = str(captured["prompt_text"])
    assert prompt_text.startswith("[goal](slashCommand;goal) ")
    assert "Ship feature X" in prompt_text


def test_launch_one_bare_l0_synthesizes_default_title_and_bootstrap_brief(
    tmp_path: Path,
) -> None:
    parser = _build_launch_one_parser()
    args = parser.parse_args(
        [
            "launch-one",
            "--level",
            "L0",
            "--repo-root",
            str(tmp_path),
            "--output-dir",
            str(tmp_path / "out"),
            "--no-central-index",
            "--no-jev",
            "--no-auto-overlay",
            "--no-worktree-pool",
        ]
    )

    captured: dict[str, Any] = {}

    def _fake_create_full_conversation(**kwargs: Any) -> tuple[dict[str, Any], str]:
        captured.update(kwargs)
        return {"id": "22222222-2222-4222-8222-222222222222"}, kwargs.get("model", "gemini-4-neon-xhigh")

    with (
        mock.patch.object(ob, "resolve_project_id", return_value="proj-test"),
        mock.patch.object(ob, "route_model_for_role", return_value="gemini-4-neon-xhigh"),
        mock.patch.object(ob, "create_full_conversation", side_effect=_fake_create_full_conversation),
    ):
        rc = cmd_launch_one(args, org_bus_mod=ob)

    assert rc == 0
    assert args.slot == "l0"
    assert args.title == "[L0] Fractalpus Project Lead"
    assert captured["allow_l0"] is True
    prompt_text = str(captured["prompt_text"])
    assert "/recover-intent" in prompt_text
    assert "/grill-me" in prompt_text


@pytest.mark.parametrize("level", ["L1", "L2", "L3"])
def test_launch_one_non_l0_still_fails_closed_without_slot_title_or_brief(
    tmp_path: Path,
    level: str,
) -> None:
    parser = _build_launch_one_parser()

    missing_slot = parser.parse_args(
        ["launch-one", "--level", level, "--title", "Some Title", "--no-fast-spawn", "--repo-root", str(tmp_path)]
    )
    with pytest.raises(ValueError, match="--slot is required"):
        cmd_launch_one(missing_slot, org_bus_mod=ob)

    missing_title = parser.parse_args(
        ["launch-one", "--level", level, "--slot", "lane_1", "--no-fast-spawn", "--repo-root", str(tmp_path)]
    )
    with pytest.raises(ValueError, match="--title is required"):
        cmd_launch_one(missing_title, org_bus_mod=ob)

    missing_brief = parser.parse_args(
        [
            "launch-one",
            "--level",
            level,
            "--slot",
            "lane_1",
            "--title",
            "Some Title",
            "--no-fast-spawn",
            "--no-worktree-pool",
            "--repo-root",
            str(tmp_path),
            "--output-dir",
            str(tmp_path / "out"),
        ]
    )
    with (
        mock.patch.object(ob, "resolve_project_id", return_value="proj-test"),
        pytest.raises(ValueError, match="Either --brief-file or --handoff-from-cid is required"),
    ):
        cmd_launch_one(missing_brief, org_bus_mod=ob)
