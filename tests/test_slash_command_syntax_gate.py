"""Behavioral tests for scripts/slash_command_syntax_gate.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_SCRIPT = REPO_ROOT / "scripts" / "slash_command_syntax_gate.py"


def _run_gate(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GATE_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def test_catches_bare_commands_in_prompt_and_handoff_fixtures(tmp_path: Path) -> None:
    skill = tmp_path / "skills" / "demo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\n"
        "name: fractalpus\n"
        "description: Demo skill\n"
        "---\n"
        "Run /fractalpus then hand off to /shift-handoff.\n"
        "Start with /goal and coordinate via /swarm.\n",
        encoding="utf-8",
    )

    bus_py = tmp_path / "fractalpus" / "bus" / "launcher.py"
    bus_py.parent.mkdir(parents=True)
    bus_py.write_text(
        'PROMPT = "Launch /l1 and invoke /ops-delegate."\n',
        encoding="utf-8",
    )

    pcp_md = tmp_path / "pcp" / "levels" / "l0.md"
    pcp_md.parent.mkdir(parents=True)
    pcp_md.write_text(
        "Kick off with /research-plan and /rsi-loop.\n",
        encoding="utf-8",
    )

    proc = _run_gate("--root", str(tmp_path), "--json")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    found_cmds = {v["command"] for v in payload["violations"]}
    assert "/fractalpus" in found_cmds
    assert "/shift-handoff" in found_cmds
    assert "/goal" in found_cmds
    assert "/swarm" in found_cmds
    assert "/l1" in found_cmds
    assert "/ops-delegate" in found_cmds
    assert "/research-plan" in found_cmds
    assert "/rsi-loop" in found_cmds
    # Every violation must suggest canonical semicolon syntax.
    for v in payload["violations"]:
        assert "(slashCommand;" in v["suggested"]


def test_allows_canonical_urls_paths_and_frontmatter(tmp_path: Path) -> None:
    doc = tmp_path / "skills" / "clean" / "SKILL.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(
        "---\n"
        "name: status\n"
        "description: Clean skill\n"
        "---\n"
        "Invoke [fractalpus](slashCommand;fractalpus) or [goal](slashCommand;goal).\n"
        "See https://example.com/status and http://example.org/plan for details.\n"
        "Files: skills/fractalpus/SKILL.md, pcp/levels/l0.md, /tmp/foo/status.\n"
        "CLI flag: --status --plan\n",
        encoding="utf-8",
    )

    proc = _run_gate("--root", str(tmp_path), "--paths", "skills/clean/SKILL.md", "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["violations"] == []


def test_exclude_glob_filters_targets(tmp_path: Path) -> None:
    kept = tmp_path / "skills" / "pp" / "SKILL.md"
    kept.parent.mkdir(parents=True)
    kept.write_text("Legacy bare /pp reference.\n", encoding="utf-8")

    base = tmp_path / "pcp" / "base.md"
    base.parent.mkdir(parents=True)
    base.write_text("Legacy bare /goal reference.\n", encoding="utf-8")

    ok_file = tmp_path / "pcp" / "levels" / "l1.md"
    ok_file.parent.mkdir(parents=True)
    ok_file.write_text("Use [l1](slashCommand;l1).\n", encoding="utf-8")

    proc = _run_gate(
        "--root",
        str(tmp_path),
        "--exclude",
        "skills/pp/*",
        "--exclude",
        "pcp/base.md",
        "--json",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["files_scanned"] == 1


def test_sc3_owned_repo_targets_pass_clean() -> None:
    proc = _run_gate(
        "--root",
        str(REPO_ROOT),
        "--paths",
        "skills",
        "pcp/levels",
        "pcp/roles",
        "--exclude",
        "skills/pp/*",
        "--exclude",
        "skills/pcp/*",
        "--exclude",
        "skills/guide/*",
        "--json",
    )
    payload = json.loads(proc.stdout)
    assert proc.returncode == 0, (
        f"SC-3 owned targets failed slash-command syntax gate:\n{proc.stdout}"
    )
    assert payload["ok"] is True
    assert payload["files_scanned"] > 0
