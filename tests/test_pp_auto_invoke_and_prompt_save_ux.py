"""UX-5 tests for auto-invoke normalization, prompt save/import CLI, and /pp + /pcp skills."""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

import fractalpus.commands as commands_registry
from fractalpus.cli import main as cli_main
from fractalpus.prompts.auto_invoke import (
    BUILTIN_ANTIGRAVITY_COMMANDS,
    AutoInvokeResult,
    discover_known_commands,
    normalize_prompt_auto_invoke,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_SCRIPT = REPO_ROOT / "scripts" / "slash_command_syntax_gate.py"


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    rc = cli_main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _assert_bomless_lf(path: Path) -> None:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"Unexpected UTF-8 BOM in {path}"
    assert b"\r\n" not in raw, f"Unexpected CRLF line endings in {path}"


def test_full_swarm_mode_regression_and_idempotency() -> None:
    prompt = (
        "# FullSwarmMode\n"
        "\n"
        "Kick off `/upgrade`, `/ambitionmaxx`, `/brainstorm`, `/mega-plan`, and `/megaswarm`.\n"
        "- Finish with bare /ship after checking [status](slashCommand;status).\n"
        "\n"
        "Keep references untouched:\n"
        "- URL: https://example.com/status\n"
        "- Paths: /usr/bin/python, skills/status/SKILL.md, ./plan, a/ship/b\n"
        "- Non-commands: and/or, v1/status, /etc/hosts\n"
        "- Inline shell code: `echo /ship`\n"
        "\n"
        "```bash\n"
        "cat /tmp/plan\n"
        "echo /ship\n"
        "```\n"
        "\n"
        "~~~sh\n"
        "ls /tmp/plan\n"
        "echo /ship\n"
        "~~~\n"
    )

    known = {"upgrade", "ambitionmaxx", "brainstorm", "mega-plan", "megaswarm", "ship", "status", "plan"}
    first = normalize_prompt_auto_invoke(prompt, commands=known)
    assert isinstance(first, AutoInvokeResult)
    assert first.count == 6
    assert first.converted_commands == (
        "upgrade",
        "ambitionmaxx",
        "brainstorm",
        "mega-plan",
        "megaswarm",
        "ship",
    )

    # All prose/header/bullet slash commands converted cleanly.
    for cmd in ("upgrade", "ambitionmaxx", "brainstorm", "mega-plan", "megaswarm", "ship"):
        assert f"[{cmd}](slashCommand;{cmd})" in first.text
    assert "`/upgrade`" not in first.text
    assert "`/ambitionmaxx`" not in first.text
    assert "`/brainstorm`" not in first.text
    assert "`/mega-plan`" not in first.text
    assert "`/megaswarm`" not in first.text

    # Already-canonical link untouched (not double-wrapped).
    assert "[status](slashCommand;status)" in first.text
    assert "[[status](slashCommand;status)]" not in first.text

    # URL, paths, non-command tokens, inline shell code, and fenced blocks untouched.
    assert "https://example.com/status" in first.text
    assert "/usr/bin/python" in first.text
    assert "skills/status/SKILL.md" in first.text
    assert "./plan" in first.text
    assert "a/ship/b" in first.text
    assert "and/or" in first.text
    assert "v1/status" in first.text
    assert "/etc/hosts" in first.text
    assert "`echo /ship`" in first.text
    assert "```bash\ncat /tmp/plan\necho /ship\n```" in first.text
    assert "~~~sh\nls /tmp/plan\necho /ship\n~~~" in first.text

    # Second pass is 100% idempotent.
    second = normalize_prompt_auto_invoke(first.text, commands=known)
    assert second.count == 0
    assert second.converted_commands == ()
    assert second.text == first.text


def test_dynamic_skill_discovery_from_repo_root(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / "custom-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: custom-skill\ndescription: Synthetic test skill.\n---\n# Custom Skill\n",
        encoding="utf-8",
        newline="\n",
    )

    discovered = discover_known_commands(tmp_path)
    assert "custom-skill" in discovered
    assert BUILTIN_ANTIGRAVITY_COMMANDS.issubset(discovered)

    result = normalize_prompt_auto_invoke("Run /custom-skill now", repo_root=tmp_path)
    assert result.text == "Run [custom-skill](slashCommand;custom-skill) now"
    assert result.count == 1
    assert result.converted_commands == ("custom-skill",)


def test_prompt_save_cli_all_input_modes_and_raw(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    global_dir = tmp_path / "global"
    repo.mkdir()
    global_dir.mkdir()
    base = ["--repo-root", str(repo), "--global-dir", str(global_dir)]

    # 1. --file (human output)
    src = tmp_path / "input.md"
    src.write_text("Run `/upgrade` then /ship.\n", encoding="utf-8-sig", newline="\n")
    rc, out, _ = _run_cli(["prompt", "save", "FromFile", "--file", str(src), *base], capsys)
    assert rc == 0
    assert "auto-invoked 2 slash command(s): upgrade, ship" in out
    saved_file = repo / ".ops" / "prompts" / "FromFile.md"
    assert "[upgrade](slashCommand;upgrade)" in saved_file.read_text(encoding="utf-8")
    assert "[ship](slashCommand;ship)" in saved_file.read_text(encoding="utf-8")

    # 2. --stdin (--json output)
    monkeypatch.setattr(sys, "stdin", io.StringIO("\ufeffStart /brainstorm and `/ship`."))
    rc, out, _ = _run_cli(["prompt", "save", "FromStdin", "--stdin", "--json", *base], capsys)
    assert rc == 0
    data = json.loads(out)
    assert data["ok"] is True
    assert data["auto_invoke_normalized_count"] == 2
    assert data["auto_invoke_commands"] == ["brainstorm", "ship"]
    assert data["prompt"]["auto_invoke_normalized_count"] == 2
    assert data["prompt"]["auto_invoke_commands"] == ["brainstorm", "ship"]

    # 3. --file - (reads from stdin)
    monkeypatch.setattr(sys, "stdin", io.StringIO("Check /status now."))
    rc, out, _ = _run_cli(["prompt", "save", "FromDash", "--file", "-", "--json", *base], capsys)
    assert rc == 0
    data_dash = json.loads(out)
    assert data_dash["auto_invoke_normalized_count"] == 1
    assert data_dash["auto_invoke_commands"] == ["status"]

    # 4. --text
    rc, out, _ = _run_cli(
        ["prompt", "save", "FromText", "--text", "Execute `/upgrade`", "--json", *base],
        capsys,
    )
    assert rc == 0
    data_text = json.loads(out)
    assert data_text["auto_invoke_normalized_count"] == 1
    assert data_text["auto_invoke_commands"] == ["upgrade"]

    # 5. Positional text
    rc, out, _ = _run_cli(
        ["prompt", "save", "FromPos", "Invoke /ship immediately", "--json", *base],
        capsys,
    )
    assert rc == 0
    data_pos = json.loads(out)
    assert data_pos["auto_invoke_normalized_count"] == 1
    assert data_pos["auto_invoke_commands"] == ["ship"]

    # 6. --raw opt-out preserves raw text
    rc, out, _ = _run_cli(
        ["prompt", "save", "RawPrompt", "--text", "Keep `/upgrade` and /ship raw", "--raw", "--json", *base],
        capsys,
    )
    assert rc == 0
    data_raw = json.loads(out)
    assert data_raw["auto_invoke_normalized_count"] == 0
    assert data_raw["auto_invoke_commands"] == []
    assert data_raw["prompt"]["auto_invoke_normalized_count"] == 0
    assert data_raw["prompt"]["auto_invoke_commands"] == []
    raw_saved = (repo / ".ops" / "prompts" / "RawPrompt.md").read_text(encoding="utf-8")
    assert "`/upgrade`" in raw_saved
    assert "/ship" in raw_saved
    assert "slashCommand;" not in raw_saved

    # 7. Missing input error (exit != 0)
    rc, out, _ = _run_cli(["prompt", "save", "MissingInput", *base], capsys)
    assert rc != 0
    assert "Error:" in out


def test_prompt_import_cli_auto_invoke_and_raw(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    global_dir = tmp_path / "global"
    imp_dir = tmp_path / "import_src"
    repo.mkdir()
    global_dir.mkdir()
    imp_dir.mkdir()
    (imp_dir / "Alpha.md").write_text("Run `/upgrade` and /ship.\n", encoding="utf-8", newline="\n")
    (imp_dir / "Beta.md").write_text("Check /status.\n", encoding="utf-8", newline="\n")
    base = ["--repo-root", str(repo), "--global-dir", str(global_dir)]

    # Default auto-normalizes (human output)
    rc, out, _ = _run_cli(["prompt", "import", str(imp_dir), *base], capsys)
    assert rc == 0
    assert "Imported 2 prompt(s)" in out
    assert "auto-invoked 3 slash command(s):" in out
    alpha_text = (repo / ".ops" / "prompts" / "Alpha.md").read_text(encoding="utf-8")
    assert "[upgrade](slashCommand;upgrade)" in alpha_text
    assert "[ship](slashCommand;ship)" in alpha_text

    # --json output with --overwrite and --raw
    repo_raw = tmp_path / "repo_raw"
    repo_raw.mkdir()
    base_raw = ["--repo-root", str(repo_raw), "--global-dir", str(global_dir)]
    rc, out, _ = _run_cli(["prompt", "import", str(imp_dir), "--raw", "--json", *base_raw], capsys)
    assert rc == 0
    data = json.loads(out)
    assert data["ok"] is True
    assert data["auto_invoke_normalized_count"] == 0
    assert data["auto_invoke_commands"] == []
    raw_alpha = (repo_raw / ".ops" / "prompts" / "Alpha.md").read_text(encoding="utf-8")
    assert "`/upgrade`" in raw_alpha
    assert "slashCommand;" not in raw_alpha


@pytest.mark.parametrize("skill_name", ["pp", "pcp"])
def test_skills_hygiene_and_slash_command_gate(skill_name: str) -> None:
    skill_path = REPO_ROOT / "skills" / skill_name / "SKILL.md"
    assert skill_path.is_file(), f"Missing {skill_path}"
    _assert_bomless_lf(skill_path)

    text = skill_path.read_text(encoding="utf-8")
    for required in ("--file", "--stdin", "--raw", "[<cmd>](slashCommand;<cmd>)", "@prompt:<Name>"):
        assert required in text, f"{skill_path} missing required documentation token: {required!r}"

    proc = subprocess.run(
        [sys.executable, str(GATE_SCRIPT), "--paths", str(skill_path)],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"slash_command_syntax_gate failed for {skill_path}:\n{proc.stdout}\n{proc.stderr}"


def test_commands_registry_live_entrypoint_auto_invoke_save(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_root = tmp_path / "repo"
    global_dir = tmp_path / "global"
    repo_root.mkdir()
    global_dir.mkdir()

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    commands_registry.register_all_commands(subparsers)

    args_save = parser.parse_args(
        [
            "prompt",
            "save",
            "LiveAutoInvoke",
            "--text",
            "Run `/upgrade` then /ship.",
            "--scope",
            "repo",
            "--repo-root",
            str(repo_root),
            "--global-dir",
            str(global_dir),
            "--json",
        ]
    )
    rc_save = args_save.func(args_save)
    assert rc_save == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["ok"] is True
    assert saved["auto_invoke_normalized_count"] == 2
    assert saved["auto_invoke_commands"] == ["upgrade", "ship"]
    assert "[upgrade](slashCommand;upgrade)" in saved["prompt"]["content"]
    assert "[ship](slashCommand;ship)" in saved["prompt"]["content"]

    args_show = parser.parse_args(
        [
            "prompt",
            "show",
            "LiveAutoInvoke",
            "--repo-root",
            str(repo_root),
            "--global-dir",
            str(global_dir),
            "--json",
        ]
    )
    rc_show = args_show.func(args_show)
    assert rc_show == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["name"] == "LiveAutoInvoke"
    assert "[upgrade](slashCommand;upgrade)" in shown["content"]
    assert "[ship](slashCommand;ship)" in shown["content"]
