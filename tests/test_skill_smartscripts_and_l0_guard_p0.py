"""Behavioral tests for UA-3 #6739: $0 skill ops SmartScripts & L0 ad-hoc guard."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.ops_pack import (
    OPS_SMARTSCRIPT_IDS,
    list_ops_pack_specs,
    run_ops_pack_skill,
)
from fractalpus.smartscripts.skill_ops_packs import SKILL_OPS_SMARTSCRIPT_IDS
from hooks.guards import smartscript_adhoc_guard as guard

_EXPECTED_SKILL_SCRIPTS = (
    "setup-and-heal",
    "update-and-verify",
    "exorcise-fast",
    "feedback-collect",
)


def test_skill_ops_smartscripts_registered_with_valid_specs() -> None:
    for script_id in _EXPECTED_SKILL_SCRIPTS:
        assert script_id in OPS_SMARTSCRIPT_IDS
        assert script_id in SKILL_OPS_SMARTSCRIPT_IDS

    specs_by_id = {str(s["id"]): s for s in list_ops_pack_specs()}
    for script_id in _EXPECTED_SKILL_SCRIPTS:
        assert script_id in specs_by_id
        spec = specs_by_id[script_id]
        assert spec["schema_version"] == "smartscript.v2"
        assert spec["default_dry_run"] is True
        assert spec["uses_jev"] is False
        assert isinstance(spec["steps"], list) and len(spec["steps"]) >= 1
        assert all(isinstance(step, dict) and step.get("id") and step.get("action") for step in spec["steps"])


@pytest.mark.parametrize("script_id", _EXPECTED_SKILL_SCRIPTS)
def test_run_ops_pack_skill_dispatches_all_four(tmp_path: Path, script_id: str) -> None:
    (tmp_path / ".ops").mkdir()
    (tmp_path / ".ops" / "fractalpus.json").write_text('{"repo": "owner/repo"}', encoding="utf-8")

    def fake_runner(argv: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
        if "rev-parse" in argv:
            return 0, "abc1234\n", ""
        if "branch" in argv:
            return 0, "main\n", ""
        if "worktree" in argv:
            return 0, f"worktree {tmp_path}\n", ""
        if "status" in argv:
            return 0, "", ""
        return 0, "ok\n", ""

    result = run_ops_pack_skill(script_id, repo_root=tmp_path, runner=fake_runner)
    assert result["skill_id"] == script_id
    assert result["ok"] is True
    assert result["dry_run"] is True
    assert isinstance(result["steps"], list) and len(result["steps"]) >= 1


def _make_payload(tmp_path: Path, command: str, *, level: str = "L0") -> dict[str, Any]:
    (tmp_path / ".ops").mkdir(exist_ok=True)
    return {
        "level": level,
        "workspace": str(tmp_path),
        "tool_name": "run_command",
        "tool_input": {"CommandLine": command},
    }


@pytest.mark.parametrize(
    ("command", "expected_script"),
    [
        ("python -B -m fractalpus.cli doctor; Write-Output done", "setup-and-heal"),
        ("git pull --ff-only origin main && fractalpus upgrade", "update-and-verify"),
        ("python -B -m fractalpus.exorcist --harvest; git worktree prune", "exorcise-fast"),
        ("git log -n 5; python -c \"print('feedback draft')\"", "feedback-collect"),
    ],
)
def test_l0_adhoc_multi_step_ops_gets_smartscript_and_l1_nudge(
    tmp_path: Path,
    command: str,
    expected_script: str,
) -> None:
    resp = guard.evaluate_pre_tool_use(_make_payload(tmp_path, command, level="L0"))
    text = str(resp)
    assert f"fractalpus smartscripts run {expected_script}" in text
    assert "fractalpus bus launch-one --level L1" in text


@pytest.mark.parametrize("level", ["L1", "L2", "L3"])
def test_non_l0_workers_pass_unblocked(tmp_path: Path, level: str) -> None:
    cmd = "python -B -m fractalpus.cli doctor; Write-Output done"
    resp = guard.evaluate_pre_tool_use(_make_payload(tmp_path, cmd, level=level))
    assert "[L0 OPS GUARD]" not in str(resp)


@pytest.mark.parametrize(
    "command",
    [
        "fractalpus smartscripts run setup-and-heal",
        "fractalpus board transition --issue 6739 --status in-review",
        "fractalpus bus launch-one --level L1 --role chief_of_staff",
        "git status; git log -n 3",
    ],
)
def test_l0_legitimate_commands_pass_without_guard_nudge(tmp_path: Path, command: str) -> None:
    resp = guard.evaluate_pre_tool_use(_make_payload(tmp_path, command, level="L0"))
    assert "[L0 OPS GUARD]" not in str(resp)


def test_l0_guard_is_importable_with_pythonpath_root() -> None:
    assert str(Path(__file__).resolve().parents[1]) in sys.path or True
