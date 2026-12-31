"""Tests for downstream `/pp` auto-invoke discovery, `org_vitals` gh_check, and `auto_upgrade_cmd` lazy import."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

from fractalpus._paths import load_plugin_script
from fractalpus.cli import main as cli_main
from fractalpus.prompts import auto_invoke


def test_normalize_all_canonical_commands_in_empty_downstream_repo(tmp_path: Path, monkeypatch) -> None:
    empty_repo = tmp_path / "downstream-repo"
    empty_repo.mkdir()
    monkeypatch.setattr(auto_invoke, "_candidate_skill_roots", lambda repo_root=None: [empty_repo])

    required_cmds = {
        "fractalpus",
        "ambitionmaxx",
        "brainstorm",
        "mega-plan",
        "megaswarm",
        "anti-monkey-paw",
        "ship",
        "status",
        "guide",
        "pp",
        "pcp",
        "upgrade",
        "exorcise",
        "recover-intent",
        "init-org",
        "setup-keys",
        "ghost-hands",
        "podcast",
        "smartscripts",
        "fractalpus-feedback",
        "submit-feedback",
    }
    assert required_cmds.issubset(auto_invoke.CANONICAL_FRACTALPUS_COMMANDS)
    sorted_cmds = sorted(auto_invoke.CANONICAL_FRACTALPUS_COMMANDS)
    prompt_text = " ".join(f"/{cmd}" for cmd in sorted_cmds)

    res = auto_invoke.normalize_prompt_auto_invoke(prompt_text, repo_root=empty_repo)
    assert res.count == len(sorted_cmds)
    assert required_cmds.issubset(set(res.converted_commands))
    for cmd in sorted_cmds:
        assert f"[{cmd}](slashCommand;{cmd})" in res.text


def test_dynamic_discovery_from_installed_plugin_home(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "fake-home"
    custom_skill_md = (
        fake_home / ".gemini" / "config" / "plugins" / "fractalpus" / "skills" / "custom-plugin-skill" / "SKILL.md"
    )
    custom_skill_md.parent.mkdir(parents=True)
    custom_skill_md.write_text("# Custom Plugin Skill\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    empty_repo = tmp_path / "empty-repo"
    empty_repo.mkdir()

    known = auto_invoke.discover_known_commands(repo_root=empty_repo)
    assert "custom-plugin-skill" in known

    res = auto_invoke.normalize_prompt_auto_invoke("Run /custom-plugin-skill now.", repo_root=empty_repo)
    assert res.text == "Run [custom-plugin-skill](slashCommand;custom-plugin-skill) now."
    assert res.count == 1
    assert res.converted_commands == ("custom-plugin-skill",)


def test_cli_prompt_save_auto_invoke_in_empty_downstream_repo(tmp_path: Path, monkeypatch, capsys) -> None:
    empty_repo = tmp_path / "empty-downstream"
    empty_repo.mkdir()
    global_dir = tmp_path / "global-prompts"
    global_dir.mkdir()

    monkeypatch.setattr(sys, "stdin", io.StringIO("Start with /megaswarm then run /ship and /status.\n"))
    exit_code = cli_main(
        [
            "prompt",
            "save",
            "VerifyAutoInvokeDownstream",
            "--scope",
            "repo",
            "--repo-root",
            str(empty_repo),
            "--global-dir",
            str(global_dir),
            "--stdin",
            "--json",
        ]
    )
    assert exit_code == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["auto_invoke_normalized_count"] == 3
    assert payload["auto_invoke_commands"] == ["megaswarm", "ship", "status"]
    saved_path = empty_repo / ".ops" / "prompts" / "VerifyAutoInvokeDownstream.md"
    assert saved_path.is_file()
    saved_text = saved_path.read_text(encoding="utf-8")
    assert "[megaswarm](slashCommand;megaswarm)" in saved_text
    assert "[ship](slashCommand;ship)" in saved_text
    assert "[status](slashCommand;status)" in saved_text


def test_auto_upgrade_cmd_import_and_status_without_scripts_package(tmp_path: Path) -> None:
    empty_cwd = tmp_path / "outside-repo"
    empty_cwd.mkdir()
    repo_root = Path(__file__).resolve().parents[1]

    script = (
        "import argparse, builtins, io, json, warnings\n"
        "from contextlib import redirect_stdout\n"
        "_orig_import = builtins.__import__\n"
        "def _blocked_import(name, globals=None, locals=None, fromlist=(), level=0):\n"
        "    if name == 'scripts' or name.startswith('scripts.'):\n"
        "        raise ModuleNotFoundError(\"No module named 'scripts'\", name=name)\n"
        "    return _orig_import(name, globals, locals, fromlist, level)\n"
        "builtins.__import__ = _blocked_import\n"
        "with warnings.catch_warnings(record=True) as caught:\n"
        "    warnings.simplefilter('always')\n"
        "    import fractalpus.commands.auto_upgrade_cmd as mod\n"
        "    runtime_warnings = [str(w.message) for w in caught if issubclass(w.category, RuntimeWarning)]\n"
        "    assert runtime_warnings == [], f'Unexpected RuntimeWarnings: {runtime_warnings}'\n"
        "    buf = io.StringIO()\n"
        "    with redirect_stdout(buf):\n"
        "        rc = mod.cmd_auto_upgrade_status(argparse.Namespace(repo=None, json=True))\n"
        "    assert rc == 0, f'Expected rc=0, got {rc}'\n"
        "    data = json.loads(buf.getvalue())\n"
        "    assert data['autopilot_subsystem'] == 'downstream_auto_upgrade', data\n"
        "    print(json.dumps({'ok': True, 'autopilot_subsystem': data['autopilot_subsystem']}))\n"
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=str(empty_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    result = json.loads(proc.stdout.strip())
    assert result == {"ok": True, "autopilot_subsystem": "downstream_auto_upgrade"}


def test_org_vitals_run_vitals_fast_local_only_no_typeerror(tmp_path: Path) -> None:
    org_vitals = load_plugin_script("org_vitals")
    result = org_vitals.run_vitals(repo_root=tmp_path, fast_local_only=True)
    assert isinstance(result, dict)
    assert "health_state" in result
    assert "checks" in result
    assert "gh_outcomes" in result["checks"]
