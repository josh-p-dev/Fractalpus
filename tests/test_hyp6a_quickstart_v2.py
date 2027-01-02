"""Tests for HYP-6A (#9634): guided zero-config ``fractalpus quickstart`` 2.0 CLI."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from fractalpus.commands import discover_commands
from fractalpus.onboarding.quickstart_v2 import run_quickstart


def _run_cli_quickstart(repo: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "quickstart",
            "--repo",
            str(repo),
            *extra_args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_quickstart_cli_non_interactive_json_creates_valid_files(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    proc = _run_cli_quickstart(tmp_path, "--non-interactive", "--json")
    assert proc.returncode == 0, proc.stderr

    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert ".ops/fractalpus.json" in payload["created"]
    assert ".ops/pcp/project.md" in payload["created"]
    assert "python" in payload["stacks"]

    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    pcp_path = tmp_path / ".ops" / "pcp" / "project.md"
    assert cfg_path.is_file()
    assert pcp_path.is_file()

    cfg_text = cfg_path.read_text(encoding="utf-8")
    pcp_text = pcp_path.read_text(encoding="utf-8")
    cfg = json.loads(cfg_text)
    assert cfg["project"]["stacks"] == ["python"]

    # Zero machine-local host paths or secrets leaked into generated files.
    host_path_pattern = re.compile(r"(?i)([a-z]:\\\\|/[u]sers/|/[h]ome/)")
    for text in (cfg_text, pcp_text):
        assert not host_path_pattern.search(text)
        assert "api_key" not in text.lower()
        assert "token" not in text.lower()
        assert "secret" not in text.lower()
        assert "INVENTED_CAP" not in text
        assert "#8277" not in text


def test_quickstart_dry_run_leaves_repo_untouched(tmp_path: Path) -> None:
    proc = _run_cli_quickstart(tmp_path, "--non-interactive", "--dry-run", "--json")
    assert proc.returncode == 0, proc.stderr

    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert ".ops/fractalpus.json" in payload["planned"]
    assert ".ops/pcp/project.md" in payload["planned"]
    assert list(tmp_path.iterdir()) == []


def test_quickstart_idempotent_without_force_and_overwrites_with_force(tmp_path: Path) -> None:
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    pcp_path = tmp_path / ".ops" / "pcp" / "project.md"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    pcp_path.parent.mkdir(parents=True, exist_ok=True)
    custom_cfg = {"custom_user_setting": True}
    custom_pcp = "# Custom PCP\n"
    cfg_path.write_text(json.dumps(custom_cfg), encoding="utf-8")
    pcp_path.write_text(custom_pcp, encoding="utf-8")

    # Without --force: must preserve user files.
    res_preserve = run_quickstart(tmp_path, non_interactive=True, force=False)
    assert res_preserve["ok"] is True
    assert ".ops/fractalpus.json" in res_preserve["preserved"]
    assert ".ops/pcp/project.md" in res_preserve["preserved"]
    assert json.loads(cfg_path.read_text(encoding="utf-8")) == custom_cfg
    assert pcp_path.read_text(encoding="utf-8") == custom_pcp

    # With --force: must overwrite managed files.
    res_force = run_quickstart(tmp_path, non_interactive=True, force=True)
    assert res_force["ok"] is True
    assert ".ops/fractalpus.json" in res_force["overwritten"]
    assert ".ops/pcp/project.md" in res_force["overwritten"]
    refreshed = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "custom_user_setting" not in refreshed
    assert refreshed["onboarding"]["managed_by"] == "fractalpus-quickstart-v2"


def test_quickstart_dispatched_through_commands_registry(tmp_path: Path, capsys) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    registry = discover_commands()
    assert "quickstart" in registry
    spec = registry["quickstart"]
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)

    args = parser.parse_args(["quickstart", "--repo", str(tmp_path), "--non-interactive", "--json"])
    rc = args.func(args)
    assert rc == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert ".ops/fractalpus.json" in payload["created"]
    assert ".ops/pcp/project.md" in payload["created"]
    assert "python" in payload["stacks"]

    cfg = json.loads((tmp_path / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert cfg["project"]["stacks"] == ["python"]
    assert cfg["onboarding"]["managed_by"] == "fractalpus-quickstart-v2"


def test_quickstart_interactive_uses_prompted_name(tmp_path: Path) -> None:
    answers = iter(["my-cool-app", "y"])
    res = run_quickstart(
        tmp_path,
        non_interactive=False,
        input_fn=lambda _prompt: next(answers),
        output_fn=lambda _msg: None,
    )
    assert res["ok"] is True
    assert res["repo_name"] == "my-cool-app"
    cfg = json.loads((tmp_path / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert cfg["project"]["name"] == "my-cool-app"
