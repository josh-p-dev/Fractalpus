"""Real-behavior regression tests for UD-1: CI triage v2 L3 sniper routing."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.autopilot.ci_triage_v2 import (
    CITriageSniperV2,
    build_ci_triage_sniper_cmd,
)
from fractalpus.bus.launch_cells.cli import register_launch_commands


class _MinimalOrgBus:
    COMPOSABLE_ROLES = ("builder", "coordinator", "verifier")


def _parse_launch_argv(cmd: list[str]) -> argparse.Namespace:
    assert cmd[:2] == ["fractalpus", "bus"], f"Unexpected prefix: {cmd[:2]}"
    parser = argparse.ArgumentParser(prog="fractalpus bus")
    subparsers = parser.add_subparsers(dest="cmd", required=True)
    register_launch_commands(subparsers, org_bus_mod=_MinimalOrgBus())
    return parser.parse_args(cmd[2:])


def test_build_ci_triage_sniper_cmd_routes_to_l3_sniper(tmp_path: Path) -> None:
    brief = tmp_path / "brief.md"
    brief.write_text("# CI Triage Brief\n", encoding="utf-8")

    cmd = build_ci_triage_sniper_cmd(
        pr_number=6764,
        head_sha="abcdef1234567890",
        check_name="pytest",
        brief_md_path=brief,
        repo_root=tmp_path,
        worktree=str(tmp_path),
        suspect_files=["fractalpus/autopilot/ci_triage_v2.py", "../escape.py"],
        parent_cid="1d7d7efe-d54f-4d49-a278-110b9c8f29f5",
    )

    ns = _parse_launch_argv(cmd)
    assert ns.cmd == "launch-sniper"
    assert ns.sniper is True
    assert ns.level == "L3"
    assert ns.tags == "l3,sniper"
    assert ns.slot == "ci-triage-pr-6764-abcdef123456"
    assert ns.brief_file == str(brief)
    assert ns.repo_root == str(tmp_path)
    assert ns.sniper_file == ["fractalpus/autopilot/ci_triage_v2.py"]
    assert ns.no_gh_issue is True
    assert ns.parent_cid == "1d7d7efe-d54f-4d49-a278-110b9c8f29f5"


def test_build_ci_triage_sniper_cmd_omits_parent_cid_when_blank(tmp_path: Path) -> None:
    brief = tmp_path / "brief.md"
    brief.write_text("# brief\n", encoding="utf-8")

    cmd = build_ci_triage_sniper_cmd(
        pr_number=101,
        head_sha="1234567890ab",
        check_name="ruff",
        brief_md_path=brief,
        repo_root=tmp_path,
        suspect_files=["src/mod.py"],
        parent_cid="   ",
    )

    ns = _parse_launch_argv(cmd)
    assert ns.level == "L3"
    assert ns.sniper is True
    assert ns.parent_cid == ""
    assert "--parent-cid" not in cmd


def test_daemon_run_once_dispatches_l3_sniper_argv(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    target = tmp_path / "fractalpus" / "sample.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")

    captured_cmds: list[list[str]] = []
    pr_payload: list[dict[str, Any]] = [
        {
            "number": 6764,
            "headRefOid": "deadbeef12345678",
            "headRefName": "fix/example",
            "files": [{"path": "fractalpus/sample.py"}],
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/example/repo/actions/runs/123456/job/789",
                }
            ],
        }
    ]

    def _runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(pr_payload), stderr="")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="AssertionError in fractalpus/sample.py:1\n",
                stderr="",
            )
        if cmd[:3] == ["fractalpus", "bus", "launch-sniper"]:
            captured_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    daemon = CITriageSniperV2(
        repo_root=tmp_path,
        dry_run=False,
        use_jev=False,
        subprocess_runner=_runner,
    )
    daemon.run_once()

    assert len(captured_cmds) == 1
    ns = _parse_launch_argv(captured_cmds[0])
    assert ns.cmd == "launch-sniper"
    assert ns.level == "L3"
    assert ns.sniper is True
    assert ns.tags == "l3,sniper"
    assert ns.sniper_file == ["fractalpus/sample.py"]
    assert ns.no_gh_issue is True
