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


def test_dynamic_discovery_catches_flagship_and_synthetic_skills(tmp_path: Path) -> None:
    synthetic_skill = tmp_path / "skills" / "quantum-leap" / "SKILL.md"
    synthetic_skill.parent.mkdir(parents=True)
    synthetic_skill.write_text(
        "---\nname: quantum-leap\ndescription: Synthetic skill\n---\n"
        "Use [quantum-leap](slashCommand;quantum-leap).\n",
        encoding="utf-8",
    )

    doc = tmp_path / "PROMPT.md"
    doc.write_text(
        "Run /ambitionmaxx then /anti-monkey-paw, /brainstorm, /mega-plan, "
        "/megaswarm, /ship, and /quantum-leap.\n",
        encoding="utf-8",
    )

    proc = _run_gate("--root", str(tmp_path), "--paths", "PROMPT.md", "--json")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    found_cmds = {v["command"] for v in payload["violations"]}
    for expected in (
        "/ambitionmaxx",
        "/anti-monkey-paw",
        "/brainstorm",
        "/mega-plan",
        "/megaswarm",
        "/ship",
        "/quantum-leap",
    ):
        assert expected in found_cmds, f"Expected dynamic discovery to catch {expected}, got {found_cmds}"


def test_prompt_blocks_catch_bare_and_backticked_commands(tmp_path: Path) -> None:
    doc = tmp_path / "GUIDE.md"
    doc.write_text(
        "Outside prose /ambitionmaxx reference.\n\n"
        "```text\n"
        "Run /brainstorm and `/mega-plan` before `/ship`.\n"
        "```\n\n"
        "```text\n"
        "L0 (coordinator)\n"
        "└── -> L1 (domain) -> L2 (feature) /megaswarm\n"
        "```\n",
        encoding="utf-8",
    )

    proc_all = _run_gate("--root", str(tmp_path), "--paths", "GUIDE.md", "--json")
    assert proc_all.returncode == 1
    payload_all = json.loads(proc_all.stdout)
    by_cmd = {v["command"]: v for v in payload_all["violations"]}
    assert by_cmd["/ambitionmaxx"]["in_prompt_block"] is False
    assert by_cmd["/brainstorm"]["in_prompt_block"] is True
    assert by_cmd["/mega-plan"]["in_prompt_block"] is True
    assert by_cmd["/ship"]["in_prompt_block"] is True
    assert by_cmd["/megaswarm"]["in_prompt_block"] is False

    proc_prompts = _run_gate(
        "--root", str(tmp_path), "--paths", "GUIDE.md", "--prompt-blocks-only", "--json"
    )
    assert proc_prompts.returncode == 1
    payload_prompts = json.loads(proc_prompts.stdout)
    prompt_cmds = {v["command"] for v in payload_prompts["violations"]}
    assert prompt_cmds == {"/brainstorm", "/mega-plan", "/ship"}
    assert all(v["in_prompt_block"] is True for v in payload_prompts["violations"])


def test_readme_prompt_blocks_pass_gate_clean() -> None:
    proc = _run_gate(
        "--root", str(REPO_ROOT), "--paths", "README.md", "--prompt-blocks-only", "--json"
    )
    payload = json.loads(proc.stdout)
    assert proc.returncode == 0, (
        f"README.md copy-paste prompt blocks failed slash-command syntax gate:\n{proc.stdout}"
    )
    assert payload["ok"] is True
    assert payload["violations"] == []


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
